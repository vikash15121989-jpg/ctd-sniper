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

PERIOD = "3y"
LOOKBACK_20D = 20
MIN_TURNOVER = 40_000_000      # ₹4 Cr minimum 20D avg turnover
PIVOT_LR_WEEKLY = 3            # 3L + 3R weekly swing high
PREV_VOL_WEEKS = 5             # Swing week vol > previous 5 weeks
POST_VOL_MIN_WEEKS = 3         # Post minimum 3 weeks (and higher if available)
MAX_HOLD_DAYS = 15             # Forward trading days after entry
MAX_RISK_PCT = 0.12            # Max 12% risk cap from entry to SL
PROGRESS_EVERY = 50
SLEEP_BETWEEN_STOCKS = 0.10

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


def find_weekly_3l3r_vol_pivots(df_w: pd.DataFrame) -> list[dict]:
  highs = df_w["High"].values.astype(float)
  lows = df_w["Low"].values.astype(float)
  vols = df_w["Volume"].values.astype(float)
  dates = df_w.index

  lr = PIVOT_LR_WEEKLY
  start_i = max(lr, PREV_VOL_WEEKS)
  end_i = len(df_w) - max(lr, POST_VOL_MIN_WEEKS)
  pivots = []

  for i in range(start_i, end_i):
    # 1) 3L + 3R weekly swing high
    if not (
        highs[i] > float(np.max(highs[i - lr : i]))
        and highs[i] >= float(np.max(highs[i + 1 : i + lr + 1]))
    ):
      continue

    # 2) Swing week volume > previous 5 weeks
    prev_5w_max_vol = float(np.max(vols[i - PREV_VOL_WEEKS : i]))
    if vols[i] <= 0 or vols[i] <= prev_5w_max_vol:
      continue

    # 3) Post minimum 3 weeks (i+1 to i+3) volume must be lower than swing week volume
    post_3w_max_vol = float(np.max(vols[i + 1 : i + POST_VOL_MIN_WEEKS + 1]))
    if vols[i] <= post_3w_max_vol:
      continue

    # Check how many consecutive post weeks stayed below swing week volume
    # (just for reference/stats; entry starts after conf_date = i + 3 weeks)
    post_vol_hold_weeks = 0
    for k in range(i + 1, len(df_w)):
      if vols[k] < vols[i]:
        post_vol_hold_weeks += 1
      else:
        break

    pivots.append({
        "sh_price": float(highs[i]),
        "sh_low": float(lows[i]),
        "sh_date": dates[i],
        "conf_date": dates[i + max(lr, POST_VOL_MIN_WEEKS)],
        "post_vol_hold_weeks": post_vol_hold_weeks,
    })

  return pivots


def backtest_symbol(df_d: pd.DataFrame, df_w: pd.DataFrame) -> list[dict]:
  pivots = find_weekly_3l3r_vol_pivots(df_w)
  if not pivots:
    return []

  d_highs = df_d["High"].values.astype(float)
  d_lows = df_d["Low"].values.astype(float)
  d_avg_to = df_d["AvgTO_20D"].values.astype(float)
  d_dates = df_d.index

  trades = []
  for p in pivots:
    sh_price = p["sh_price"]
    start_idx = int(np.searchsorted(d_dates, p["conf_date"], side="right"))
    if start_idx >= len(df_d) - 2:
      continue

    # Entry at exact swing high price (sh_price)
    entry_idx = None
    for d_i in range(start_idx, len(df_d) - 1):
      if d_highs[d_i] >= sh_price:
        if not np.isnan(d_avg_to[d_i]) and d_avg_to[d_i] >= MIN_TURNOVER:
          entry_idx = d_i
        break

    if entry_idx is None:
      continue

    sl_price = round(p["sh_low"] * 0.995, 2)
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


def main():
  stocks = load_watchlist()
  print(f"Loaded {len(stocks)} equity stocks from {SHEET_NAME} -> {WATCHLIST_TAB}", flush=True)

  all_trades = []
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
          require_volume=True,
      )
      if not df_d.empty and not df_w.empty and len(df_d) >= LOOKBACK_20D + 5:
        df_d["Turnover"] = df_d["Close"] * df_d["Volume"]
        df_d["AvgTO_20D"] = df_d["Turnover"].rolling(LOOKBACK_20D).mean()
        all_trades.extend(backtest_symbol(df_d, df_w))
    except Exception:
      pass

    if i % PROGRESS_EVERY == 0 or i == len(stocks):
      print(
          f"Progress: {i}/{len(stocks)} | Trades: {len(all_trades)}"
          f" | Elapsed: {round(time.time() - t0, 1)}s",
          flush=True,
      )
    time.sleep(SLEEP_BETWEEN_STOCKS)

  if not all_trades:
    print("No trades matched this 3L+3R + 5W pre / 3W+ post volume rule.")
    return

  total = len(all_trades)
  print(f"\nTotal Backtest Trades: {total} | Hold Window: {MAX_HOLD_DAYS} TD\n")

  rows = []
  for tgt_pct in TARGET_PCT_LADDER:
    raw_hits = 0
    before_sl_hits = 0
    days_list = []

    for t in all_trades:
      tp = t["entry"] * (1.0 + tgt_pct / 100.0)
      sl = t["sl"]

      for d_off, h_val in enumerate(t["fwd_highs"], start=1):
        if h_val >= tp:
          raw_hits += 1
          days_list.append(d_off)
          break

      for h_val, l_val in zip(t["fwd_highs"], t["fwd_lows"]):
        if l_val <= sl:
          break
        if h_val >= tp:
          before_sl_hits += 1
          break

    rows.append({
        "Target_%": f"{tgt_pct:.1f}%",
        "Trades": total,
        "Hits": raw_hits,
        "Raw_WinRate_%": f"{(raw_hits / total) * 100:.1f}%",
        "Win_Before_SL_%": f"{(before_sl_hits / total) * 100:.1f}%",
        "Avg_Days": round(float(np.mean(days_list)), 1) if days_list else 0.0,
    })

  print(pd.DataFrame(rows).to_string(index=False), flush=True)


if __name__ == "__main__":
  main()
