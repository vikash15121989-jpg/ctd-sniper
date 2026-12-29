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
OUTPUT_TAB = "Backtest_W3L3R_LV_Darvas"

PERIOD = "5y"
LOOKBACK_20D = 20
MIN_DAILY_TO = 60_000_000          # ₹6 Cr/day turnover floor

WEEKLY_PIVOT_N = 3                 # Weekly 3L + 3R
MAX_CROSS_WAIT_DAYS = 60           # Weekly confirm ke baad max 60 trading days

# Low-volume Darvas Box parameters
BOX_MIN_DAYS = 5                   # Kam se kam 5 din ka box
BOX_MAX_DAYS = 15                  # Max 15 din ka box wait
MAX_BOX_HEIGHT_PCT = 0.08          # Tightness: (box_high - box_low)/box_low <= 8%
MAX_BOX_VOL_MULT = 0.85            # Box avg vol <= 0.85x 20D avg (low volume)
BRK_VOL_MULT = 1.2                 # Box breakout din vol >= 1.2x box avg vol

MAX_GAP_UP_PCT = 0.05              # T+1 Open box_high se >5% upar ho to skip
SLIPPAGE_PCT = 0.005               # 0.5% round-trip slippage/friction
MAX_SL_PCT = 0.06                  # Max 6% SL cap
SL_BUFFER_PCT = 0.01

TRAIL_AFTER_R = 1.5
TRAIL_FROM_PEAK_PCT = 0.08
MAX_HOLD_DAYS = 45

CAPITAL_PER_TRADE = 100_000.0
RISK_BUDGET_PCT = 0.01             # ₹1,000 max risk per trade

PROGRESS_EVERY = 50
SLEEP_BETWEEN_STOCKS = 0.06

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


def build_weekly(df_d: pd.DataFrame) -> pd.DataFrame:
  agg = {
      "Open": "first",
      "High": "max",
      "Low": "min",
      "Close": "last",
      "Volume": "sum",
  }
  df_w = df_d.resample("W-FRI").agg(agg).dropna(subset=["Open", "High", "Low", "Close", "Volume"])
  df_w = df_w[df_w["Volume"] > 0].copy()
  df_w["EMA20_W"] = df_w["Close"].ewm(span=20, adjust=False).mean()
  return df_w


def find_pivots(highs: np.ndarray, lows: np.ndarray, n: int = 3) -> tuple[list[int], list[int]]:
  sl, sh = [], []
  for i in range(n, len(lows) - n):
    if lows[i] < np.min(lows[i - n : i]) and lows[i] <= np.min(lows[i + 1 : i + n + 1]):
      sl.append(i)
    if highs[i] > np.max(highs[i - n : i]) and highs[i] >= np.max(highs[i + 1 : i + n + 1]):
      sh.append(i)
  return sl, sh


def extract_trades(df_d: pd.DataFrame, df_w: pd.DataFrame, sym: str) -> tuple[list[dict], int]:
  wh = df_w["High"].to_numpy(dtype=float)
  wl = df_w["Low"].to_numpy(dtype=float)
  wc = df_w["Close"].to_numpy(dtype=float)
  w_ema20 = df_w["EMA20_W"].to_numpy(dtype=float)
  w_dates = df_w.index

  o = df_d["Open"].to_numpy(dtype=float)
  h = df_d["High"].to_numpy(dtype=float)
  l = df_d["Low"].to_numpy(dtype=float)
  c = df_d["Close"].to_numpy(dtype=float)
  v = df_d["Volume"].to_numpy(dtype=float)
  to_d = df_d["TO_D"].to_numpy(dtype=float)
  avg_to_d = df_d["TO_20D"].to_numpy(dtype=float)
  avg_vol_d = df_d["Vol_20D"].to_numpy(dtype=float)
  d_dates = df_d.index

  sl_w, sh_w = find_pivots(wh, wl, WEEKLY_PIVOT_N)
  trades: list[dict] = []
  skipped_gaps = 0
  cooldown_until = -1
  n_d = len(df_d)

  for p_idx in sh_w:
    if p_idx < 10 or p_idx + WEEKLY_PIVOT_N >= len(df_w):
      continue

    # 1) Prior weekly downtrend context (LH & LL)
    prev_sh = [x for x in sh_w if x < p_idx]
    prev_sl = [x for x in sl_w if x < p_idx]
    if len(prev_sh) < 2 or len(prev_sl) < 2:
      continue
    if not (wh[prev_sh[-1]] < wh[prev_sh[-2]] and wl[prev_sl[-1]] < wl[prev_sl[-2]]):
      continue
    if not (wc[p_idx] < w_ema20[p_idx] * 1.05):
      continue

    ref_high = float(wh[p_idx])

    # Zero-lookahead: 3R weekly confirm ke baad hi scan start
    confirm_date = w_dates[p_idx + WEEKLY_PIVOT_N]
    start_d = int(np.searchsorted(d_dates, confirm_date, side="right"))
    if start_d <= cooldown_until or start_d >= n_d - (BOX_MIN_DAYS + 5):
      continue

    # 2) Daily cross above ref_high
    cross_idx = None
    for d in range(start_d, min(n_d - BOX_MIN_DAYS - 3, start_d + MAX_CROSS_WAIT_DAYS)):
      if np.isnan(avg_to_d[d]) or avg_to_d[d] < MIN_DAILY_TO or to_d[d] < MIN_DAILY_TO:
        continue
      if c[d] > ref_high:
        cross_idx = d
        break
    if cross_idx is None:
      continue

    # 3) Low-volume Darvas Box formation after cross_idx -> Box High breakout
    box_start = cross_idx + 1
    found_trade = False

    for b_end in range(box_start + BOX_MIN_DAYS - 1, min(n_d - 3, box_start + BOX_MAX_DAYS)):
      box_h = float(np.max(h[box_start : b_end + 1]))
      box_l = float(np.min(l[box_start : b_end + 1]))
      if box_l <= 0:
        continue

      # Box must hold near/above ref_high and be tight
      if box_l < ref_high * 0.94:
        break
      if (box_h - box_l) / box_l > MAX_BOX_HEIGHT_PCT:
        continue

      box_avg_vol = float(np.mean(v[box_start : b_end + 1]))
      ref_avg_vol = float(avg_vol_d[b_end])
      if np.isnan(ref_avg_vol) or ref_avg_vol <= 0:
        continue
      if box_avg_vol > MAX_BOX_VOL_MULT * ref_avg_vol:
        continue

      # 4) Breakout candle on next day(s) immediately after box
      brk_i = b_end + 1
      if brk_i >= n_d - 2:
        break
      if c[brk_i] > box_h and v[brk_i] >= BRK_VOL_MULT * box_avg_vol and to_d[brk_i] >= MIN_DAILY_TO:
        entry_i = brk_i + 1
        entry_px = float(o[entry_i])
        if entry_px > box_h * (1.0 + MAX_GAP_UP_PCT):
          skipped_gaps += 1
          found_trade = True
          break

        raw_sl = box_l * (1.0 - SL_BUFFER_PCT)
        sl_px = max(raw_sl, entry_px * (1.0 - MAX_SL_PCT))
        risk = entry_px - sl_px
        if risk <= 0:
          found_trade = True
          break

        qty = (CAPITAL_PER_TRADE * RISK_BUDGET_PCT) / risk
        peak = entry_px
        active_sl = sl_px
        end_j = min(n_d - 1, entry_i + MAX_HOLD_DAYS)
        exit_px = float(c[end_j])

        for j in range(entry_i, end_j + 1):
          peak = max(peak, float(h[j]))
          if peak >= entry_px + TRAIL_AFTER_R * risk:
            active_sl = max(active_sl, peak * (1.0 - TRAIL_FROM_PEAK_PCT))
          if l[j] <= active_sl:
            exit_px = active_sl
            break
          exit_px = float(c[j])

        gross = (exit_px - entry_px) * qty
        fee = (entry_px + exit_px) * qty * (SLIPPAGE_PCT / 2.0)
        trades.append({
            "sym": sym,
            "sl_pct": round((risk / entry_px) * 100.0, 2),
            "gross": gross,
            "net": gross - fee,
        })
        cooldown_until = end_j
        found_trade = True
        break

    if found_trade:
      continue

  return trades, skipped_gaps


def main():
  gc = gspread.service_account_from_dict(json.loads(os.environ["GSHEET_KEY"]))
  sh = gc.open(SHEET_NAME)
  raw = sh.worksheet(WATCHLIST_TAB).col_values(1)
  stocks = list(dict.fromkeys([clean_symbol(s) for s in raw if is_equity_stock(s)]))
  print(f"Loaded {len(stocks)} stocks", flush=True)

  all_trades: list[dict] = []
  total_skipped_gaps = 0
  t0 = time.time()

  for i, sym in enumerate(stocks, start=1):
    try:
      df_d = normalize_ohlcv(
          yf.download(
              f"{sym}.NS", period=PERIOD, interval="1d",
              auto_adjust=False, progress=False, threads=False, timeout=15,
          )
      )
      if not df_d.empty and len(df_d) >= 260:
        df_d["TO_D"] = df_d["Close"] * df_d["Volume"]
        df_d["Vol_20D"] = df_d["Volume"].rolling(LOOKBACK_20D).mean()
        df_d["TO_20D"] = df_d["TO_D"].rolling(LOOKBACK_20D).mean()
        df_w = build_weekly(df_d)
        if len(df_w) >= 35:
          t_list, sk = extract_trades(df_d, df_w, sym)
          all_trades.extend(t_list)
          total_skipped_gaps += sk
    except Exception:
      pass

    if i % PROGRESS_EVERY == 0 or i == len(stocks):
      print(
          f"Progress: {i}/{len(stocks)} | Trades: {len(all_trades)} | Skipped_Gaps: {total_skipped_gaps}"
          f" | {round(time.time() - t0, 1)}s",
          flush=True,
      )
    time.sleep(SLEEP_BETWEEN_STOCKS)

  if not all_trades:
    print("No trades matched.")
    return

  n_arr = np.array([t["net"] for t in all_trades], dtype=float)
  g_arr = np.array([t["gross"] for t in all_trades], dtype=float)
  sl_avg = round(float(np.mean([t["sl_pct"] for t in all_trades])), 2)
  wins = int(np.sum(n_arr > 0))
  gp = float(np.sum(n_arr[n_arr > 0])) if np.any(n_arr > 0) else 0.0
  gl = abs(float(np.sum(n_arr[n_arr < 0]))) if np.any(n_arr < 0) else 0.0
  pf = round(gp / gl, 2) if gl > 0 else np.inf
  cum = np.cumsum(n_arr)
  max_dd = float(np.min(cum - np.maximum.accumulate(cum)))

  summary = pd.DataFrame([{
      "Trades": len(all_trades),
      "Skipped_Gaps": total_skipped_gaps,
      "Avg_SL_%": sl_avg,
      "Win_%": round((wins / len(all_trades)) * 100.0, 1),
      "Gross_PnL_Rs": round(float(np.sum(g_arr)), 0),
      "Net_PnL_Rs": round(float(np.sum(n_arr)), 0),
      "Expectancy_Rs": round(float(np.mean(n_arr)), 0),
      "PF": pf,
      "Max_DD_Rs": round(max_dd, 0),
  }])

  print("\n" + summary.to_string(index=False), flush=True)

  titles = [w.title for w in sh.worksheets()]
  ws = sh.worksheet(OUTPUT_TAB) if OUTPUT_TAB in titles else sh.add_worksheet(OUTPUT_TAB, 20, 12)
  ws.clear()
  ws.update(
      range_name="A1",
      values=[summary.columns.tolist()] + summary.astype(str).values.tolist(),
      value_input_option="USER_ENTERED",
  )
  print(f"Updated tab: {OUTPUT_TAB}", flush=True)


if __name__ == "__main__":
  main()
