from __future__ import annotations

import json
import os
import time
import gspread
import numpy as np
import pandas as pd
import yfinance as yf

# ---------------- SETTINGS ----------------
SHEET_NAME = "CTD_Sniper"
WATCHLIST_TAB = "Watchlist"
OUTPUT_TAB = "Backtest_EMA_Breakdown"

PERIOD = "3y"
LOOKBACK_20D = 20
MIN_TURNOVER = 40_000_000          # ₹4 Cr minimum 20D avg turnover

# Setup 1: CHoCH
PIVOT_LR_WEEKLY = 3                # 3L + 3R weekly swing high
MAX_PP_WAIT_DAYS = 20              # CHoCH ke baad Pocket Pivot window

# Setup 2: 52W High + RS
WINDOW_52W = 252
MAX_BELOW_52W_PCT = 0.15           # 52W high se 15% ke andar
RS_MIN = 60.0                      # Universe percentile rank >= 60

# Price Consolidation near 10 / 20 / 50 EMA
EMA_WINDOWS = (10, 20, 50)
CONSOL_LOOKBACK = 5                # PP se pehle ke 5 din
EMA_DIST_PCT = 0.03                # Average close EMA ke ±3% ke andar
CONSOL_MAX_RANGE_PCT = 0.06        # 5-day (High - Low) / Low <= 6%
EMA_MAX_SLOPE_PCT = 0.03           # EMA ka 5-day slope <= 3%

# Pocket Pivot & Risk
DOWN_DAYS_LOOKBACK = 10
MAX_ENTRY_WAIT_DAYS = 5
SL_BUFFER_PCT = 0.01               # PP Low se 1% neeche SL
MAX_HOLD_DAYS = 15

CAPITAL_PER_TRADE = 100_000.0
RISK_BUDGET_PCT = 0.01             # ₹1,000 max risk per trade
SLIPPAGE_PCT = 0.001
TARGET_PCT_LADDER = [5.0, 8.0, 10.0]

PROGRESS_EVERY = 50
SLEEP_BETWEEN_STOCKS = 0.08

NON_STOCK_KEYWORDS = (
    "BEES", "ETF", "GOLD", "SILVER", "NIFTY", "LIQUID",
    "SENSEX", "FINNIFTY", "MIDCPNIFTY", "NEXT50", "MON100", "MAFANG",
)


def clean_symbol(symbol: str) -> str:
  return (
      symbol.strip()
      .upper()
      .replace(".NS", "")
      .replace(".BO", "")
      .replace("&", "_")
      .replace("-", "_")
  )


def is_equity_stock(symbol: str) -> bool:
  s = symbol.strip().upper()
  if not s or len(s) <= 2 or s in {"STOCK", "SYMBOL"}:
    return False
  if s.startswith(("^", "$")):
    return False
  c = clean_symbol(s)
  return not any(kw in c for kw in NON_STOCK_KEYWORDS)


def normalize_ohlcv(df: pd.DataFrame) -> pd.DataFrame:
  if df is None or df.empty:
    return pd.DataFrame()
  if isinstance(df.columns, pd.MultiIndex):
    df.columns = df.columns.get_level_values(0)
  df = df.dropna(subset=["Open", "High", "Low", "Close", "Volume"]).copy()
  if df.index.tz is not None:
    df.index = df.index.tz_localize(None)
  return df


def compute_rs_series(closes: pd.Series) -> pd.Series:
  r3 = closes / closes.shift(63) - 1.0
  r6 = closes / closes.shift(126) - 1.0
  r9 = closes / closes.shift(189) - 1.0
  r12 = closes / closes.shift(252) - 1.0
  return 0.40 * r3 + 0.20 * r6 + 0.20 * r9 + 0.20 * r12


def find_weekly_swings(df_w: pd.DataFrame, lr: int = PIVOT_LR_WEEKLY) -> tuple[list[dict], list[dict]]:
  highs = df_w["High"].to_numpy(dtype=float)
  lows = df_w["Low"].to_numpy(dtype=float)
  dates = df_w.index
  n = len(df_w)

  sh_list, sl_list = [], []
  for i in range(lr, n - lr):
    if highs[i] > float(np.max(highs[i - lr : i])) and highs[i] >= float(np.max(highs[i + 1 : i + lr + 1])):
      sh_list.append({"idx": i, "price": float(highs[i]), "date": dates[i]})
    if lows[i] < float(np.min(lows[i - lr : i])) and lows[i] <= float(np.min(lows[i + 1 : i + lr + 1])):
      sl_list.append({"idx": i, "price": float(lows[i]), "date": dates[i]})
  return sh_list, sl_list


def is_pocket_pivot(closes: np.ndarray, vols: np.ndarray, idx: int, lookback: int = DOWN_DAYS_LOOKBACK) -> bool:
  if idx <= 0 or closes[idx] <= closes[idx - 1]:
    return False
  down_vols: list[float] = []
  for j in range(idx - 1, -1, -1):
    if j > 0 and closes[j] < closes[j - 1]:
      down_vols.append(float(vols[j]))
      if len(down_vols) >= lookback:
        break
  if not down_vols:
    return False
  return float(vols[idx]) > max(down_vols)


def matched_ema_bucket(
    closes: np.ndarray,
    highs: np.ndarray,
    lows: np.ndarray,
    ema_dict: dict[int, np.ndarray],
    pp_idx: int,
) -> str | None:
  """Returns 'EMA_10', 'EMA_20', or 'EMA_50' (closest matching EMA), else None."""
  start = pp_idx - CONSOL_LOOKBACK
  if start < CONSOL_LOOKBACK:
    return None

  win_closes = closes[start:pp_idx]
  win_high = float(np.max(highs[start:pp_idx]))
  win_low = float(np.min(lows[start:pp_idx]))
  if win_low <= 0:
    return None

  if (win_high - win_low) / win_low > CONSOL_MAX_RANGE_PCT:
    return None

  avg_c = float(np.mean(win_closes))
  best_w: int | None = None
  best_dist = float("inf")

  for w in EMA_WINDOWS:
    ema_now = ema_dict[w][pp_idx - 1]
    ema_prev = ema_dict[w][start - 1]
    if np.isnan(ema_now) or np.isnan(ema_prev) or ema_now <= 0 or ema_prev <= 0:
      continue
    dist = abs(avg_c - ema_now) / ema_now
    slope = abs(ema_now - ema_prev) / ema_prev
    if dist <= EMA_DIST_PCT and slope <= EMA_MAX_SLOPE_PCT and dist < best_dist:
      best_dist = dist
      best_w = w

  return f"EMA_{best_w}" if best_w is not None else None


def build_trade(
    sym: str,
    setup: str,
    ema_bucket: str,
    pp_i: int,
    dates: pd.DatetimeIndex,
    highs: np.ndarray,
    lows: np.ndarray,
    closes: np.ndarray,
    rs_raw: np.ndarray,
) -> dict | None:
  n_d = len(closes)
  pp_high = float(highs[pp_i])
  pp_low = float(lows[pp_i])
  sl_px = round(pp_low * (1.0 - SL_BUFFER_PCT), 2)
  if sl_px >= pp_high:
    return None

  entry_i = None
  trig_end = min(n_d - 2, pp_i + MAX_ENTRY_WAIT_DAYS)
  for j in range(pp_i + 1, trig_end + 1):
    if highs[j] >= pp_high:
      entry_i = j
      break
  if entry_i is None:
    return None

  end_i = min(n_d - 1, entry_i + MAX_HOLD_DAYS)
  if end_i <= entry_i:
    return None

  return {
      "setup": setup,
      "ema_bucket": ema_bucket,
      "sym": sym,
      "date": dates[pp_i],
      "rs_raw": float(rs_raw[pp_i]) if not np.isnan(rs_raw[pp_i]) else np.nan,
      "entry": pp_high,
      "sl": sl_px,
      "sl_pct": round(((pp_high - sl_px) / pp_high) * 100.0, 2),
      "fwd_highs": highs[entry_i + 1 : end_i + 1],
      "fwd_lows": lows[entry_i + 1 : end_i + 1],
      "fwd_closes": closes[entry_i + 1 : end_i + 1],
      "end_i": end_i,
  }


def extract_choch_trades(
    df_d: pd.DataFrame,
    df_w: pd.DataFrame,
    sym: str,
    ema_dict: dict[int, np.ndarray],
) -> list[dict]:
  sh_list, sl_list = find_weekly_swings(df_w, PIVOT_LR_WEEKLY)
  if len(sh_list) < 2:
    return []

  closes = df_d["Close"].to_numpy(dtype=float)
  highs = df_d["High"].to_numpy(dtype=float)
  lows = df_d["Low"].to_numpy(dtype=float)
  vols = df_d["Volume"].to_numpy(dtype=float)
  avg_to = df_d["AvgTO_20D"].to_numpy(dtype=float)
  rs_raw = df_d["RS_Raw"].to_numpy(dtype=float)
  dates = df_d.index
  n_d = len(df_d)

  trades: list[dict] = []
  used_sh_dates: set[str] = set()

  for pos in range(1, len(sh_list)):
    sh = sh_list[pos]
    prev_sh = sh_list[pos - 1]
    sh_key = sh["date"].strftime("%Y-%m-%d")
    if sh_key in used_sh_dates:
      continue
    if not (sh["price"] < prev_sh["price"]):
      continue
    prior_lows = [sl for sl in sl_list if sl["idx"] < sh["idx"]]
    if len(prior_lows) < 2 or not (prior_lows[-1]["price"] < prior_lows[-2]["price"]):
      continue

    conf_idx = min(len(df_w) - 1, sh["idx"] + PIVOT_LR_WEEKLY)
    conf_date = df_w.index[conf_idx]
    start_i = int(np.searchsorted(dates, conf_date, side="right"))
    if start_i >= n_d - 3:
      continue

    choch_i = None
    for i in range(start_i, n_d - 2):
      if closes[i] > sh["price"]:
        choch_i = i
        break
    if choch_i is None:
      continue

    pp_end = min(n_d - 2, choch_i + MAX_PP_WAIT_DAYS)
    for i in range(max(CONSOL_LOOKBACK * 2, choch_i + 1), pp_end + 1):
      if np.isnan(avg_to[i]) or avg_to[i] < MIN_TURNOVER:
        continue
      if not is_pocket_pivot(closes, vols, i, DOWN_DAYS_LOOKBACK):
        continue
      ema_bucket = matched_ema_bucket(closes, highs, lows, ema_dict, i)
      if not ema_bucket:
        continue

      t = build_trade(sym, "CHoCH_PP", ema_bucket, i, dates, highs, lows, closes, rs_raw)
      if t:
        used_sh_dates.add(sh_key)
        trades.append(t)
        break

  return trades


def extract_52w_candidates(
    df_d: pd.DataFrame,
    sym: str,
    ema_dict: dict[int, np.ndarray],
) -> list[dict]:
  closes = df_d["Close"].to_numpy(dtype=float)
  highs = df_d["High"].to_numpy(dtype=float)
  lows = df_d["Low"].to_numpy(dtype=float)
  vols = df_d["Volume"].to_numpy(dtype=float)
  avg_to = df_d["AvgTO_20D"].to_numpy(dtype=float)
  rs_raw = df_d["RS_Raw"].to_numpy(dtype=float)
  high_52w = df_d["High_52W"].to_numpy(dtype=float)
  dates = df_d.index
  n_d = len(df_d)

  candidates: list[dict] = []
  cooldown_until = -1

  for i in range(max(WINDOW_52W, CONSOL_LOOKBACK * 2), n_d - 2):
    if i <= cooldown_until:
      continue
    if np.isnan(avg_to[i]) or avg_to[i] < MIN_TURNOVER:
      continue
    if np.isnan(high_52w[i]) or high_52w[i] <= 0 or np.isnan(rs_raw[i]):
      continue
    if closes[i] < high_52w[i] * (1.0 - MAX_BELOW_52W_PCT):
      continue
    if not is_pocket_pivot(closes, vols, i, DOWN_DAYS_LOOKBACK):
      continue
    ema_bucket = matched_ema_bucket(closes, highs, lows, ema_dict, i)
    if not ema_bucket:
      continue

    t = build_trade(sym, "52W_RS_PP", ema_bucket, i, dates, highs, lows, closes, rs_raw)
    if t:
      candidates.append(t)
      cooldown_until = t["end_i"]

  return candidates


def apply_universe_rs_filter(candidates: list[dict], rs_min: float = RS_MIN) -> list[dict]:
  if not candidates:
    return []
  df_c = pd.DataFrame(candidates)
  df_c["date_key"] = pd.to_datetime(df_c["date"]).dt.strftime("%Y-%m-%d")
  df_c["rs_rank"] = df_c.groupby("date_key")["rs_raw"].rank(pct=True) * 100.0
  filtered = df_c[df_c["rs_rank"] >= rs_min]
  return filtered.drop(columns=["date_key", "rs_rank"]).to_dict("records")


def evaluate_bucket(trades: list[dict], setup_name: str, ema_bucket: str) -> pd.DataFrame:
  total = len(trades)
  avg_sl_pct = round(float(np.mean([t["sl_pct"] for t in trades])), 2) if trades else 0.0
  rows = []

  for tgt in TARGET_PCT_LADDER:
    tp_mult = 1.0 + tgt / 100.0
    hits_before_sl = 0
    gross_list, net_list = [], []

    for t in trades:
      entry, sl = t["entry"], t["sl"]
      tp = entry * tp_mult
      qty = (CAPITAL_PER_TRADE * RISK_BUDGET_PCT) / max(entry - sl, 1e-4)

      exit_px = t["fwd_closes"][-1]
      hit_tp = False
      for h_val, l_val in zip(t["fwd_highs"], t["fwd_lows"]):
        if l_val <= sl:
          exit_px = sl
          break
        if h_val >= tp:
          exit_px = tp
          hit_tp = True
          break

      if hit_tp:
        hits_before_sl += 1

      gross = (exit_px - entry) * qty
      fee = (entry + exit_px) * qty * (SLIPPAGE_PCT / 2.0)
      gross_list.append(gross)
      net_list.append(gross - fee)

    g_arr = np.array(gross_list, dtype=float)
    n_arr = np.array(net_list, dtype=float)
    cum = np.cumsum(n_arr)
    max_dd = float(np.min(cum - np.maximum.accumulate(cum))) if len(cum) else 0.0
    gp = float(np.sum(n_arr[n_arr > 0])) if np.any(n_arr > 0) else 0.0
    gl = abs(float(np.sum(n_arr[n_arr < 0]))) if np.any(n_arr < 0) else 0.0
    pf = round(gp / gl, 2) if gl > 0 else np.inf

    rows.append({
        "Setup": setup_name,
        "EMA_Bucket": ema_bucket,
        "Target_%": f"{tgt:.1f}%",
        "Trades": total,
        "Avg_SL_%": avg_sl_pct,
        "Win_Before_SL_%": round((hits_before_sl / max(total, 1)) * 100, 1),
        "Net_PnL_Rs": round(float(np.sum(n_arr)), 0),
        "Expectancy_Rs": round(float(np.mean(n_arr)), 0),
        "PF": pf,
        "Max_DD_Rs": round(max_dd, 0),
    })
  return pd.DataFrame(rows)


def main():
  gc = gspread.service_account_from_dict(json.loads(os.environ["GSHEET_KEY"]))
  sh = gc.open(SHEET_NAME)
  raw = sh.worksheet(WATCHLIST_TAB).col_values(1)
  stocks = list(dict.fromkeys([clean_symbol(s) for s in raw if is_equity_stock(s)]))
  print(f"Loaded {len(stocks)} stocks", flush=True)

  choch_trades: list[dict] = []
  raw_52w_candidates: list[dict] = []
  t0 = time.time()

  for i, sym in enumerate(stocks, start=1):
    try:
      df_d = normalize_ohlcv(
          yf.download(f"{sym}.NS", period=PERIOD, interval="1d", auto_adjust=False, progress=False, threads=False, timeout=15)
      )
      df_w = normalize_ohlcv(
          yf.download(f"{sym}.NS", period=PERIOD, interval="1wk", auto_adjust=False, progress=False, threads=False, timeout=15)
      )
      if not df_d.empty and len(df_d) >= WINDOW_52W + 10:
        df_d["AvgTO_20D"] = (df_d["Close"] * df_d["Volume"]).rolling(LOOKBACK_20D).mean()
        df_d["High_52W"] = df_d["High"].rolling(WINDOW_52W).max()
        df_d["RS_Raw"] = compute_rs_series(df_d["Close"])
        ema_dict = {
            w: df_d["Close"].ewm(span=w, adjust=False).mean().to_numpy(dtype=float)
            for w in EMA_WINDOWS
        }
        if not df_w.empty:
          choch_trades.extend(extract_choch_trades(df_d, df_w, sym, ema_dict))
        raw_52w_candidates.extend(extract_52w_candidates(df_d, sym, ema_dict))
    except Exception:
      pass

    if i % PROGRESS_EVERY == 0 or i == len(stocks):
      print(
          f"Progress: {i}/{len(stocks)} | CHoCH_EMA: {len(choch_trades)}"
          f" | Raw_52W_EMA: {len(raw_52w_candidates)} | {round(time.time() - t0, 1)}s",
          flush=True,
      )
    time.sleep(SLEEP_BETWEEN_STOCKS)

  trades_52w = apply_universe_rs_filter(raw_52w_candidates, RS_MIN)

  frames: list[pd.DataFrame] = []
  for setup_name, trade_list in [("CHoCH_PP", choch_trades), ("52W_RS_PP", trades_52w)]:
    if not trade_list:
      continue
    frames.append(evaluate_bucket(trade_list, setup_name, "ALL_EMA"))
    for w in EMA_WINDOWS:
      bucket = f"EMA_{w}"
      sub = [t for t in trade_list if t["ema_bucket"] == bucket]
      if sub:
        frames.append(evaluate_bucket(sub, setup_name, bucket))

  if not frames:
    print("No trades matched.")
    return

  df_res = pd.concat(frames, ignore_index=True)
  print("\n" + df_res.to_string(index=False), flush=True)

  titles = [w.title for w in sh.worksheets()]
  ws = sh.worksheet(OUTPUT_TAB) if OUTPUT_TAB in titles else sh.add_worksheet(OUTPUT_TAB, 80, 14)
  ws.clear()
  ws.update(
      range_name="A1",
      values=[df_res.columns.tolist()] + df_res.astype(str).values.tolist(),
      value_input_option="USER_ENTERED",
  )
  print(f"Updated tab: {OUTPUT_TAB}", flush=True)


if __name__ == "__main__":
  main()
