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
VOL_LOOKBACK = 10              # Volume > last 10 trading days max volume
PIVOT_LR_WEEKLY = 3            # 3L + 3R weekly swing high
PAUSE_DAYS_MAX = 2             # 1-2 days after BO where BO high is not broken
MAX_FILL_WAIT_DAYS = 5         # Days after pause window to wait for entry at BO high
MAX_HOLD_DAYS = 15             # Forward trading days after entry
PROGRESS_EVERY = 50
SLEEP_BETWEEN_STOCKS = 0.10    # Helps avoid Yahoo Finance rate limits on large lists

# Kis % profit pe kitna win rate aaya
TARGET_PCT_LADDER = [2.0, 3.0, 4.0, 5.0, 6.0, 8.0, 10.0]

NON_STOCK_KEYWORDS = (
    "BEES",
    "ETF",
    "GOLD",
    "SILVER",
    "NIFTY",
    "LIQUID",
    "SENSEX",
    "FINNIFTY",
    "MIDCPNIFTY",
    "NEXT50",
    "MON100",
    "MAFANG",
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
  if any(kw in c for kw in NON_STOCK_KEYWORDS):
    return False
  return True


def load_watchlist_from_ctd_sniper() -> list[str]:
  gc = gspread.service_account_from_dict(json.loads(os.environ["GSHEET_KEY"]))
  sh = gc.open(SHEET_NAME)
  raw = sh.worksheet(WATCHLIST_TAB).col_values(1)
  stocks = []
  seen = set()
  for s in raw:
    if not is_equity_stock(s):
      continue
    sym_clean = clean_symbol(s)
    if sym_clean not in seen:
      seen.add(sym_clean)
      stocks.append(sym_clean)
  return stocks


def normalize_ohlcv(df: pd.DataFrame) -> pd.DataFrame:
  if df is None or df.empty:
    return pd.DataFrame()
  if isinstance(df.columns, pd.MultiIndex):
    df.columns = df.columns.get_level_values(0)
  df = df.dropna(subset=["Open", "High", "Low", "Close", "Volume"]).copy()
  if df.index.tz is not None:
    df.index = df.index.tz_localize(None)
  return df


def find_weekly_3l3r_swing_highs(df_w: pd.DataFrame) -> list[dict]:
  highs = df_w["High"].values.astype(float)
  dates = df_w.index
  lr = PIVOT_LR_WEEKLY
  pivots = []

  for i in range(lr, len(df_w) - lr):
    if highs[i] > float(np.max(highs[i - lr : i])) and highs[i] >= float(
        np.max(highs[i + 1 : i + lr + 1])
    ):
      pivots.append({
          "sh_price": float(highs[i]),
          "conf_date": dates[i + lr],
      })
  return pivots


def extract_entries_for_symbol(sym_clean: str) -> list[dict]:
  ticker = f"{sym_clean}.NS"
  df_d = normalize_ohlcv(
      yf.download(
          ticker,
          period=PERIOD,
          interval="1d",
          auto_adjust=False,
          progress=False,
          threads=False,
          timeout=15,
      )
  )
  df_w = normalize_ohlcv(
      yf.download(
          ticker,
          period=PERIOD,
          interval="1wk",
          auto_adjust=False,
          progress=False,
          threads=False,
          timeout=15,
      )
  )

  if len(df_d) < 60 or len(df_w) < (PIVOT_LR_WEEKLY * 2 + 3):
    return []

  df_d["Turnover"] = df_d["Close"] * df_d["Volume"]
  df_d["AvgTO_20D"] = df_d["Turnover"].rolling(LOOKBACK_20D).mean()

  pivots = find_weekly_3l3r_swing_highs(df_w)
  if not pivots:
    return []

  highs = df_d["High"].values.astype(float)
  vols = df_d["Volume"].values.astype(float)
  avg_tos = df_d["AvgTO_20D"].values.astype(float)
  dates = df_d.index

  setups = []
  seen = set()

  for p in pivots:
    sh_price = p["sh_price"]
    start_idx = max(
        int(np.searchsorted(dates, p["conf_date"], side="right")),
        VOL_LOOKBACK,
    )

    for bo_idx in range(start_idx, len(df_d) - PAUSE_DAYS_MAX - 2):
      if np.isnan(avg_tos[bo_idx]) or avg_tos[bo_idx] < MIN_TURNOVER:
        continue

      prev_10d_max_vol = float(np.max(vols[bo_idx - VOL_LOOKBACK : bo_idx]))
      if prev_10d_max_vol <= 0:
        continue

      # Break weekly 3L+3R swing high with >10D max volume
      if not (highs[bo_idx] > sh_price and vols[bo_idx] > prev_10d_max_vol):
        continue

      bo_high = float(highs[bo_idx])

      # 1-2 days after BO: bo_high must NOT be broken
      if any(highs[bo_idx + k] > bo_high for k in range(1, PAUSE_DAYS_MAX + 1)):
        continue

      pause_end_idx = bo_idx + PAUSE_DAYS_MAX
      fill_idx = None
      for f_i in range(
          pause_end_idx + 1,
          min(len(df_d), pause_end_idx + 1 + MAX_FILL_WAIT_DAYS),
      ):
        if highs[f_i] >= bo_high:
          fill_idx = f_i
          break

      if fill_idx is None:
        continue

      key = (round(sh_price, 2), bo_idx, fill_idx)
      if key in seen:
        continue
      seen.add(key)

      exit_bound = min(len(df_d) - 1, fill_idx + MAX_HOLD_DAYS)
      fwd_highs = highs[fill_idx + 1 : exit_bound + 1]
      if len(fwd_highs) == 0:
        continue

      setups.append({
          "entry_price": bo_high,
          "fwd_highs": fwd_highs,
      })
      break

  return setups


def main():
  stocks = load_watchlist_from_ctd_sniper()
  total = len(stocks)
  print(f"Loaded {total} equity stocks from {SHEET_NAME} -> {WATCHLIST_TAB}", flush=True)
  if total == 0:
    return

  all_setups = []
  t0 = time.time()

  for i, sym_clean in enumerate(stocks, start=1):
    try:
      all_setups.extend(extract_entries_for_symbol(sym_clean))
    except Exception:
      pass

    if i % PROGRESS_EVERY == 0 or i == total:
      elapsed = round(time.time() - t0, 1)
      print(
          f"Backtest Progress: {i}/{total} | Entries: {len(all_setups)}"
          f" | Elapsed: {elapsed}s",
          flush=True,
      )

    if SLEEP_BETWEEN_STOCKS > 0:
      time.sleep(SLEEP_BETWEEN_STOCKS)

  if not all_setups:
    print("\nNo valid backtest entries found.")
    return

  total_entries = len(all_setups)
  print(f"\nTotal Valid Entries: {total_entries} | Hold Window: {MAX_HOLD_DAYS} TD\n", flush=True)

  rows = []
  for tgt_pct in TARGET_PCT_LADDER:
    hits = 0
    days_list = []

    for s in all_setups:
      target_price = s["entry_price"] * (1.0 + tgt_pct / 100.0)
      for d_off, h_val in enumerate(s["fwd_highs"], start=1):
        if h_val >= target_price:
          hits += 1
          days_list.append(d_off)
          break

    win_rate = (hits / total_entries) * 100.0
    avg_days = round(float(np.mean(days_list)), 1) if days_list else 0.0
    rows.append({
        "Profit_Target_%": f"{tgt_pct:.1f}%",
        "Trades": total_entries,
        "Hits": hits,
        "Win_Rate_%": f"{win_rate:.1f}%",
        "Avg_Days_To_Hit": avg_days,
    })

  print(pd.DataFrame(rows).to_string(index=False), flush=True)


if __name__ == "__main__":
  main()
    
