from __future__ import annotations

import json
import os
import time
import gspread
import numpy as np
import pandas as pd
import yfinance as yf

# ---------------- SETTINGS (SAME AS YOUR SCRIPT) ----------------
SHEET_NAME = "CTD_Sniper"
WATCHLIST_TAB = "Watchlist"

PERIOD = "3y"
LOOKBACK_20D = 20
MIN_TURNOVER = 40_000_000        # ₹4 Cr minimum 20D avg turnover
MAX_RISK_PCT = 0.12              # Max 12% risk cap from entry to SL
VOL_LOOKBACK = 10                # Volume > last 10 trading days max volume
PIVOT_LR_WEEKLY = 3              # 3L + 3R on direct 1wk candles
MAX_HOLD_DAYS = 15               # Forward trading days to check target hit
PROGRESS_EVERY = 50
SLEEP_BETWEEN_STOCKS = 0.10

# Kis % profit pe win rate sabse zyada hai
TARGET_PCT_LADDER = [2.0, 3.0, 4.0, 5.0, 6.0, 8.0, 10.0]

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


def load_watchlist() -> list[str]:
  gc = gspread.service_account_from_dict(json.loads(os.environ["GSHEET_KEY"]))
  sh = gc.open(SHEET_NAME)
  raw = sh.worksheet(WATCHLIST_TAB).col_values(1)
  return list(dict.fromkeys([clean_symbol(s) for s in raw if is_equity_stock(s)]))


def normalize_ohlcv(df: pd.DataFrame, require_volume: bool = True) -> pd.DataFrame:
  if df is None or df.empty:
    return pd.DataFrame()
  if isinstance(df.columns, pd.MultiIndex):
    df.columns = df.columns.get_level_values(0)
  req = ["Open", "High", "Low", "Close"] + (["Volume"] if require_volume else [])
  df = df.dropna(subset=req).copy()
  if df.index.tz is not None:
    df.index = df.index.tz_localize(None)
  return df


# -------------------------------------------------------------
# LOGIC 1 BACKTEST: WEEKLY LL/LH -> CONFIRMED SWING HIGH BREAKOUT
# -------------------------------------------------------------
def backtest_logic_1_ready(df_d: pd.DataFrame, df_w: pd.DataFrame) -> list[dict]:
  if len(df_w) < 8 or len(df_d) < 40:
    return []

  opens = df_w["Open"].values.astype(float)
  highs = df_w["High"].values.astype(float)
  lows = df_w["Low"].values.astype(float)
  closes = df_w["Close"].values.astype(float)
  w_dates = df_w.index

  d_highs = df_d["High"].values.astype(float)
  d_lows = df_d["Low"].values.astype(float)
  d_avg_to = df_d["AvgTO_20D"].values.astype(float)
  d_dates = df_d.index

  local_highs, local_lows = [], []
  for j in range(1, len(df_w) - 1):
    if highs[j] > highs[j - 1] and highs[j] >= highs[j + 1]:
      local_highs.append((j, float(highs[j])))
    if lows[j] < lows[j - 1] and lows[j] <= lows[j + 1]:
      local_lows.append((j, float(lows[j])))

  trades = []
  for h_idx in range(2, len(df_w) - 2):
    sh_price = float(highs[h_idx])
    if not (sh_price > highs[h_idx - 1] and sh_price >= highs[h_idx + 1]):
      continue

    prior_hs = [val for (idx_h, val) in local_highs if idx_h < h_idx]
    prior_ls = [val for (idx_l, val) in local_lows if idx_l < h_idx]
    if len(prior_hs) < 2 or len(prior_ls) < 2:
      continue
    if not (prior_hs[-1] < prior_hs[-2] and prior_ls[-1] < prior_ls[-2]):
      continue

    last_sell_idx = None
    for s in range(h_idx, max(-1, h_idx - 5), -1):
      if closes[s] < opens[s]:
        last_sell_idx = s
        break
    if last_sell_idx is None:
      continue

    sell_low = float(lows[last_sell_idx])
    conf_idx = None
    for p in range(h_idx + 1, len(df_w) - 1):
      if float(closes[p]) < sell_low:
        conf_idx = p
        break
    if conf_idx is None:
      continue

    conf_dt = w_dates[conf_idx]
    d_start = int(np.searchsorted(d_dates, conf_dt, side="right"))
    if d_start >= len(df_d) - 2:
      continue

    entry_idx = None
    for d_i in range(d_start, len(df_d) - 1):
      if d_lows[d_i] < sell_low * 0.95:
        break
      if d_highs[d_i] >= sh_price:
        if not np.isnan(d_avg_to[d_i]) and d_avg_to[d_i] >= MIN_TURNOVER:
          entry_idx = d_i
        break

    if entry_idx is None:
      continue

    sl_ref_low = float(np.min(lows[conf_idx : h_idx + 5])) if h_idx + 5 <= len(lows) else float(lows[conf_idx])
    sl_price = round(sl_ref_low * 0.995, 2)
    risk_pct = (sh_price - sl_price) / sh_price
    if risk_pct <= 0 or risk_pct > MAX_RISK_PCT:
      continue

    exit_bound = min(len(df_d) - 1, entry_idx + MAX_HOLD_DAYS)
    fwd_highs = d_highs[entry_idx + 1 : exit_bound + 1]
    fwd_lows = d_lows[entry_idx + 1 : exit_bound + 1]
    if len(fwd_highs) > 0:
      trades.append({
          "entry": sh_price,
          "sl": sl_price,
          "fwd_highs": fwd_highs,
          "fwd_lows": fwd_lows,
      })

  return trades


# -------------------------------------------------------------
# LOGIC 2 BACKTEST: WEEKLY 3L+3R DOWNTREND CHoCH + >10D MAX VOL
# -------------------------------------------------------------
def backtest_logic_2_choch_vol(df_d: pd.DataFrame, df_w: pd.DataFrame) -> list[dict]:
  n_d, n_w = len(df_d), len(df_w)
  lr = PIVOT_LR_WEEKLY
  if n_d < 60 or n_w < (lr * 2 + 4):
    return []

  w_highs = df_w["High"].values.astype(float)
  w_lows = df_w["Low"].values.astype(float)
  w_dates = df_w.index

  d_highs = df_d["High"].values.astype(float)
  d_lows = df_d["Low"].values.astype(float)
  d_vols = df_d["Volume"].values.astype(float)
  d_avg_to = df_d["AvgTO_20D"].values.astype(float)
  d_dates = df_d.index

  wk_sh_list, wk_sl_list = [], []
  for i in range(lr, n_w - lr):
    if w_highs[i] > np.max(w_highs[i - lr : i]) and w_highs[i] >= np.max(w_highs[i + 1 : i + lr + 1]):
      wk_sh_list.append((i, i + lr, float(w_highs[i])))
    if w_lows[i] < np.min(w_lows[i - lr : i]) and w_lows[i] <= np.min(w_lows[i + 1 : i + lr + 1]):
      wk_sl_list.append((i, i + lr, float(w_lows[i])))

  trades = []
  for h_idx, h_conf_idx, sh_price in wk_sh_list:
    prior_hs = [val for (idx_h, _, val) in wk_sh_list if idx_h < h_idx]
    prior_ls = [val for (idx_l, _, val) in wk_sl_list if idx_l < h_idx]
    if len(prior_hs) < 2 or len(prior_ls) < 2:
      continue
    if not (prior_hs[-1] < prior_hs[-2] and prior_ls[-1] < prior_ls[-2]):
      continue

    subsequent_ls = [(idx_l, val) for (idx_l, _, val) in wk_sl_list if idx_l > h_idx]
    if not subsequent_ls or subsequent_ls[-1][1] >= prior_ls[-1]:
      continue

    conf_w_dt = w_dates[h_conf_idx]
    d_start = int(np.searchsorted(d_dates, conf_w_dt, side="right"))
    if d_start < 0 or d_start >= n_d - 2:
      continue

    choch_d_idx = None
    for d_i in range(d_start, n_d - 1):
      if d_highs[d_i] >= sh_price:
        choch_d_idx = d_i
        break
    if choch_d_idx is None:
      continue

    # First >10D max volume candle within 21 TD after CHoCH
    vol_bo_idx = None
    search_end = min(n_d - 2, choch_d_idx + 21)
    for b in range(max(choch_d_idx, VOL_LOOKBACK), search_end + 1):
      max_10d_vol = float(np.max(d_vols[b - VOL_LOOKBACK : b]))
      if max_10d_vol > 0 and d_vols[b] > max_10d_vol:
        if not np.isnan(d_avg_to[b]) and d_avg_to[b] >= MIN_TURNOVER:
          vol_bo_idx = b
          break

    if vol_bo_idx is None:
      continue

    # Entry at vol BO candle high on next 1-3 days
    entry_price = float(d_highs[vol_bo_idx])
    fill_idx = None
    for f_i in range(vol_bo_idx + 1, min(n_d - 1, vol_bo_idx + 4)):
      if d_highs[f_i] >= entry_price:
        fill_idx = f_i
        break
    if fill_idx is None:
      continue

    sl_price = round(float(d_lows[vol_bo_idx]) * 0.995, 2)
    exit_bound = min(n_d - 1, fill_idx + MAX_HOLD_DAYS)
    fwd_highs = d_highs[fill_idx + 1 : exit_bound + 1]
    fwd_lows = d_lows[fill_idx + 1 : exit_bound + 1]
    if len(fwd_highs) > 0:
      trades.append({
          "entry": entry_price,
          "sl": sl_price,
          "fwd_highs": fwd_highs,
          "fwd_lows": fwd_lows,
      })

  return trades


def summarize_win_rates(label: str, trades: list[dict]):
  print(f"\n================ {label} ================")
  if not trades:
    print("No trades found.")
    return

  total = len(trades)
  print(f"Total Backtest Trades: {total} | Hold Window: {MAX_HOLD_DAYS} TD\n")
  rows = []

  for tgt_pct in TARGET_PCT_LADDER:
    raw_hits = 0
    net_wins_before_sl = 0
    days_to_hit = []

    for t in trades:
      entry = t["entry"]
      sl = t["sl"]
      tp = entry * (1.0 + tgt_pct / 100.0)

      # Raw target hit (without SL check)
      for d_off, h_val in enumerate(t["fwd_highs"], start=1):
        if h_val >= tp:
          raw_hits += 1
          days_to_hit.append(d_off)
          break

      # Target hit BEFORE SL hit
      for h_val, l_val in zip(t["fwd_highs"], t["fwd_lows"]):
        if l_val <= sl:
          break
        if h_val >= tp:
          net_wins_before_sl += 1
          break

    rows.append({
        "Target_%": f"{tgt_pct:.1f}%",
        "Trades": total,
        "Target_Hits": raw_hits,
        "Raw_WinRate_%": f"{(raw_hits / total) * 100:.1f}%",
        "Win_Before_SL_%": f"{(net_wins_before_sl / total) * 100:.1f}%",
        "Avg_Days": round(float(np.mean(days_to_hit)), 1) if days_to_hit else 0.0,
    })

  df_res = pd.DataFrame(rows)
  print(df_res.to_string(index=False))


def main():
  stocks = load_watchlist()
  print(f"Loaded {len(stocks)} equity stocks from {SHEET_NAME} -> {WATCHLIST_TAB}", flush=True)

  all_t1, all_t2 = [], []
  t0 = time.time()

  for i, sym_clean in enumerate(stocks, start=1):
    try:
      ticker = f"{sym_clean}.NS"
      df_d = normalize_ohlcv(
          yf.download(ticker, period=PERIOD, interval="1d", auto_adjust=False, progress=False, threads=False, timeout=15),
          require_volume=True,
      )
      df_w = normalize_ohlcv(
          yf.download(ticker, period=PERIOD, interval="1wk", auto_adjust=False, progress=False, threads=False, timeout=15),
          require_volume=False,
      )
      if not df_d.empty and not df_w.empty and len(df_d) >= LOOKBACK_20D + 5:
        df_d["Turnover"] = df_d["Close"] * df_d["Volume"]
        df_d["AvgTO_20D"] = df_d["Turnover"].rolling(LOOKBACK_20D).mean()
        all_t1.extend(backtest_logic_1_ready(df_d, df_w))
        all_t2.extend(backtest_logic_2_choch_vol(df_d, df_w))
    except Exception:
      pass

    if i % PROGRESS_EVERY == 0 or i == len(stocks):
      print(
          f"Progress: {i}/{len(stocks)} | Logic1 Trades: {len(all_t1)}"
          f" | Logic2 Trades: {len(all_t2)} | Elapsed: {round(time.time() - t0, 1)}s",
          flush=True,
      )
    time.sleep(SLEEP_BETWEEN_STOCKS)

  summarize_win_rates("LOGIC 1: READY FOR TOMORROW (WEEKLY LL/LH -> SH)", all_t1)
  summarize_win_rates("LOGIC 2: WEEKLY 3L+3R CHoCH + >10D MAX VOL", all_t2)


if __name__ == "__main__":
  main()
