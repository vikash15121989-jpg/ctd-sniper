from datetime import datetime
import json
import os
import gspread
import numpy as np
import pandas as pd
import pytz
import yfinance as yf

IST = pytz.timezone("Asia/Kolkata")
LOOKBACK_20D = 20
RETEST_ZONE_LOW = 0.015     # Retest wick/dip up to 1.5% below CHoCH level
RETEST_ZONE_HIGH = 0.015    # Retest up to 1.5% above CHoCH level
RETEST_SEARCH_DAYS = 20
ENTRY_WAIT_DAYS = 5
WK_SWING_LEFT = 3
WK_SWING_RIGHT = 3
MIN_TURNOVER = 40_000_000  # ₹4 Cr minimum 20D avg turnover
RR_RATIO = 2.0

TAB_NAME = "WK_CHOCH3_BREAK_RETEST_CLOSE_ABOVE_RHIGH_BT"

print(
    "=== CTD_SNIPER BACKTEST: WK CHoCH -> DAILY CLOSE ABOVE LH -> RETEST &"
    " CLOSE > CHoCH -> ENTRY ON RETEST HIGH CROSS ==="
)

# -------------------------------------------------------------
# 1. GOOGLE SHEETS CONNECTION & STOCK-ONLY WATCHLIST LOAD
# -------------------------------------------------------------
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


try:
  gc = gspread.service_account_from_dict(json.loads(os.environ["GSHEET_KEY"]))
  sh = gc.open("CTD_Sniper")
  raw = sh.worksheet("Watchlist").col_values(1)
  STOCKS = list(
      dict.fromkeys([s.strip().upper() for s in raw if is_equity_stock(s)])
  )
  print(f"✅ Loaded {len(STOCKS)} equity stocks.")
except Exception as e:
  print(f"❌ Google Sheet Connection Error: {e}")
  STOCKS = []


def get_weekly_choch_level(
    df_w, target_dt, left=WK_SWING_LEFT, right=WK_SWING_RIGHT
):
  if df_w is None or df_w.empty:
    return None, None

  past_w = df_w[df_w.index <= target_dt]
  min_w_bars = left + right + 3
  if len(past_w) < min_w_bars:
    return None, None

  w_highs = past_w["High"].values.astype(float)
  w_dates = past_w.index

  pivot_highs = []
  end_idx = len(past_w) - right
  for idx in range(left, end_idx):
    h_val = w_highs[idx]
    left_ok = all(h_val > w_highs[idx - l] for l in range(1, left + 1))
    right_ok = all(h_val >= w_highs[idx + r] for r in range(1, right + 1))
    if left_ok and right_ok:
      pivot_highs.append((idx, float(h_val), w_dates[idx]))

  if len(pivot_highs) < 2:
    return None, None

  prev_h = pivot_highs[-2][1]
  last_h = pivot_highs[-1][1]
  last_dt = pivot_highs[-1][2]

  if last_h > prev_h * 1.02:
    return None, None

  return round(last_h, 2), last_dt


def simulate_rhigh_entry_and_exit(
    highs,
    lows,
    dates,
    r_idx,
    r_high,
    sl_price,
    tp_price,
    wait_days=ENTRY_WAIT_DAYS,
):
  """
    Waits up to `wait_days` after retest candle `r_idx` for price to cross `r_high`.
    If `low <= sl_price` before `r_high` is crossed, setup is invalidated.
    Once `high >= r_high`, enters at `r_high` and simulates 1:2 RR exit.
    """
  n = len(highs)
  max_wait = min(n, r_idx + 1 + wait_days)
  entry_k = None

  for m in range(r_idx + 1, max_wait):
    if float(lows[m]) <= sl_price:
      return None, None, None, None, -1
    if float(highs[m]) >= r_high:
      entry_k = m
      break

  if entry_k is None:
    return None, None, None, None, -1

  entry_dt = dates[entry_k].strftime("%Y-%m-%d")

  for e in range(entry_k + 1, n):
    if float(lows[e]) <= sl_price:
      pnl = round(((sl_price - r_high) / r_high) * 100.0, 2)
      return entry_dt, dates[e].strftime("%Y-%m-%d"), "LOSS", pnl, e
    if float(highs[e]) >= tp_price:
      pnl = round(((tp_price - r_high) / r_high) * 100.0, 2)
      return entry_dt, dates[e].strftime("%Y-%m-%d"), "WIN", pnl, e

  return None, None, None, None, -1


def backtest_retest_close_above_rhigh(symbol):
  rows = []
  try:
    sym_clean = clean_symbol(symbol)
    ticker = f"{sym_clean}.NS"

    df_d = yf.download(
        ticker,
        start="2015-01-01",
        interval="1d",
        auto_adjust=False,
        progress=False,
        threads=False,
    )
    df_w = yf.download(
        ticker,
        start="2015-01-01",
        interval="1wk",
        auto_adjust=False,
        progress=False,
        threads=False,
    )

    if df_d is None or df_d.empty or df_w is None or df_w.empty:
      return rows

    if isinstance(df_d.columns, pd.MultiIndex):
      df_d.columns = df_d.columns.get_level_values(0)
    if isinstance(df_w.columns, pd.MultiIndex):
      df_w.columns = df_w.columns.get_level_values(0)

    df_d.dropna(subset=["Open", "High", "Low", "Close", "Volume"], inplace=True)
    df_w.dropna(subset=["Open", "High", "Low", "Close"], inplace=True)

    if df_d.index.tz is not None:
      df_d.index = df_d.index.tz_localize(None)
    if df_w.index.tz is not None:
      df_w.index = df_w.index.tz_localize(None)

    min_bars = LOOKBACK_20D + RETEST_SEARCH_DAYS + 6
    if len(df_d) < min_bars or len(df_w) < (WK_SWING_LEFT + WK_SWING_RIGHT + 3):
      return rows

    df_d["Turnover"] = df_d["Close"] * df_d["Volume"]
    df_d["Avg_Turnover_20D"] = df_d["Turnover"].rolling(window=LOOKBACK_20D).mean()

    highs = df_d["High"].values.astype(float)
    lows = df_d["Low"].values.astype(float)
    closes = df_d["Close"].values.astype(float)
    avg_to = df_d["Avg_Turnover_20D"].values.astype(float)
    dates = df_d.index

    last_exit_idx = -1
    k = LOOKBACK_20D

    while k < len(df_d) - 3:
      if k <= last_exit_idx:
        k += 1
        continue

      d_avg_to = float(avg_to[k])
      if np.isnan(d_avg_to) or d_avg_to < MIN_TURNOVER:
        k += 1
        continue

      choch_lvl, choch_wk_dt = get_weekly_choch_level(df_w, dates[k])
      if choch_lvl is None or dates[k] < choch_wk_dt:
        k += 1
        continue

      # 1. Daily close above CHoCH / LH level
      if not (closes[k - 1] <= choch_lvl and closes[k] > choch_lvl):
        k += 1
        continue

      break_dt_str = dates[k].strftime("%Y-%m-%d")
      trade_found = False
      retest_limit = min(len(df_d) - 2, k + 1 + RETEST_SEARCH_DAYS)

      # 2. Price retests near CHoCH level and closes back above CHoCH price
      for r in range(k + 1, retest_limit):
        if r <= last_exit_idx:
          continue
        r_avg_to = float(avg_to[r])
        if np.isnan(r_avg_to) or r_avg_to < MIN_TURNOVER:
          continue

        r_low = float(lows[r])
        r_high = float(highs[r])
        r_close = float(closes[r])

        retest_touched = (r_low <= choch_lvl * (1.0 + RETEST_ZONE_HIGH)) and (
            r_high >= choch_lvl * (1.0 - RETEST_ZONE_LOW)
        )
        closed_above_choch = r_close > choch_lvl

        if not (retest_touched and closed_above_choch):
          continue

        entry_price = round(r_high, 2)
        retest_low = float(np.min(lows[k : r + 1]))
        sl_price = round(min(r_low, retest_low), 2)
        if sl_price >= entry_price:
          sl_price = round(entry_price * 0.98, 2)

        risk_pts = entry_price - sl_price
        if risk_pts <= 0 or (risk_pts / entry_price) > 0.08:
          continue

        tp_price = round(entry_price + (RR_RATIO * risk_pts), 2)

        entry_dt, exit_dt, res, pnl, ex_idx = simulate_rhigh_entry_and_exit(
            highs, lows, dates, r, entry_price, sl_price, tp_price
        )
        if res is not None:
          last_exit_idx = ex_idx
          rows.append([
              sym_clean,
              entry_dt[:4],
              choch_lvl,
              break_dt_str,
              dates[r].strftime("%Y-%m-%d"),
              round(r_close, 2),
              entry_price,
              entry_dt,
              exit_dt,
              sl_price,
              tp_price,
              res,
              pnl,
          ])
          k = ex_idx + 1
          trade_found = True
          break

      if not trade_found:
        k += 1

    return rows
  except Exception:
    return []


# -------------------------------------------------------------
# 2. RUN BACKTEST, PRINT SUMMARY & SAVE TO GOOGLE SHEET
# -------------------------------------------------------------
all_rows = []
for sym in STOCKS:
  all_rows.extend(backtest_retest_close_above_rhigh(sym))

if all_rows:
  cols = [
      "Symbol",
      "Year",
      "Wk_CHoCH_Lvl",
      "Daily_Break_Date",
      "Retest_Date",
      "Retest_Close",
      "Entry_Retest_High",
      "Entry_Date",
      "Exit_Date",
      "SL_Price",
      "TP_Price",
      "Result",
      "PnL_%",
  ]
  df_all = pd.DataFrame(all_rows, columns=cols)
  tot = len(df_all)
  w = len(df_all[df_all["Result"] == "WIN"])
  l = len(df_all[df_all["Result"] == "LOSS"])
  wr = round((w / tot) * 100, 2)
  pnl = round(df_all["PnL_%"].sum(), 2)
  num_years = max(1, df_all["Year"].nunique())
  avg_yr = round(tot / num_years, 1)

  print("\n===========================================================")
  print(
      " WK CHoCH -> DAILY CLOSE > LH -> RETEST & CLOSE > CHoCH -> ENTRY @"
      " RETEST HIGH"
  )
  print("===========================================================")
  for yr, grp in df_all.groupby("Year", sort=True):
    y_tot = len(grp)
    y_w = len(grp[grp["Result"] == "WIN"])
    y_l = len(grp[grp["Result"] == "LOSS"])
    y_wr = round((y_w / y_tot) * 100, 2) if y_tot else 0.0
    y_pnl = round(grp["PnL_%"].sum(), 2)
    print(
        f" YEAR {yr} | Trades: {y_tot:<4} | Wins: {y_w:<4} | Losses:"
        f" {y_l:<4} | Win Rate: {y_wr:>6}% | PnL: {y_pnl:>8}%"
    )
  print("-----------------------------------------------------------")
  print(
      f" OVERALL | Trades: {tot:<4} (~{avg_yr}/yr) | Wins: {w:<4} | Losses:"
      f" {l:<4} | Win Rate: {wr:>6}% | PnL: {pnl:>8}%"
  )
  print("===========================================================")

  try:
    titles = [x.title for x in sh.worksheets()]
    ws = (
        sh.worksheet(TAB_NAME)
        if TAB_NAME in titles
        else sh.add_worksheet(TAB_NAME, max(3000, tot + 20), 14)
    )
    ws.clear()
    ws.append_row([
        "WK CHoCH -> DAILY CLOSE > LH -> RETEST & CLOSE > CHoCH -> ENTRY @"
        f" RETEST HIGH | {datetime.now(IST).strftime('%d-%b-%Y')}"
    ])
    ws.append_row(cols)
    ws.append_rows(all_rows, value_input_option="USER_ENTERED")
    print(f"✅ Saved backtest log to '{TAB_NAME}'!")
  except Exception as e:
    print(f"❌ Sheet update error: {e}")
else:
  print("⚠️ Koi trade nahi mili.")
    
