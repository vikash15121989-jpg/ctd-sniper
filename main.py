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
MAX_RISK_PCT = 0.08
MIN_TURNOVER = 40_000_000  # ₹4 Cr minimum 20D avg turnover
RR_RATIO = 2.0

TAB_NAME = "HHHL_BUY_LOW_PULLBACK_BT"

print(
    "=== CTD_SNIPER BACKTEST: LOW -> LAST BUY LOW BREAK (VALID PULLBACK) ->"
    " BREAK H1 (HH/HL CONFIRMED) -> NO BUY LOW BREAK = UP MOVE ==="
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


def find_last_buying_candle(opens, closes, start_i, end_i):
  """Returns index of the last bullish candle (Close > Open) in [start_i : end_i + 1]."""
  for j in range(end_i, max(-1, start_i - 1), -1):
    if float(closes[j]) > float(opens[j]):
      return j
  return None


def backtest_hhhl_buy_low_pullback(symbol):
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
    if df_d is None or df_d.empty:
      return rows

    if isinstance(df_d.columns, pd.MultiIndex):
      df_d.columns = df_d.columns.get_level_values(0)

    df_d.dropna(subset=["Open", "High", "Low", "Close", "Volume"], inplace=True)
    if df_d.index.tz is not None:
      df_d.index = df_d.index.tz_localize(None)

    if len(df_d) < LOOKBACK_20D + 12:
      return rows

    df_d["Turnover"] = df_d["Close"] * df_d["Volume"]
    df_d["Avg_Turnover_20D"] = df_d["Turnover"].rolling(window=LOOKBACK_20D).mean()

    opens = df_d["Open"].values.astype(float)
    highs = df_d["High"].values.astype(float)
    lows = df_d["Low"].values.astype(float)
    closes = df_d["Close"].values.astype(float)
    avg_to = df_d["Avg_Turnover_20D"].values.astype(float)
    dates = df_d.index

    n = len(df_d)
    last_exit_idx = -1
    i = LOOKBACK_20D

    while i < n - 6:
      if i <= last_exit_idx:
        i += 1
        continue

      # Step 1: Pick a base/reference low L1 at index `i`
      l1_val = float(lows[i])
      if np.isnan(float(avg_to[i])) or float(avg_to[i]) < MIN_TURNOVER:
        i += 1
        continue

      # Step 2: Move up to local high H1 within next 12 bars
      h1_idx = None
      h1_val = -1.0
      for j in range(i + 1, min(n - 5, i + 13)):
        if float(highs[j]) > h1_val:
          h1_val = float(highs[j])
          h1_idx = j

      if h1_idx is None or h1_val <= l1_val:
        i += 1
        continue

      # Find last buying candle (Close > Open) leading into H1
      b1_idx = find_last_buying_candle(opens, closes, i, h1_idx)
      if b1_idx is None:
        i += 1
        continue

      b1_low = float(lows[b1_idx])

      # Step 3: Valid pullback requires breaking `b1_low` (last buying candle low)
      valid_pullback_idx = None
      for p in range(h1_idx + 1, min(n - 4, h1_idx + 11)):
        if float(lows[p]) < b1_low:
          valid_pullback_idx = p
          break

      if valid_pullback_idx is None:
        i += 1
        continue

      # Pullback low L2 (must stay higher than L1 to form an HL)
      l2_slice = lows[valid_pullback_idx : min(n - 3, valid_pullback_idx + 6)]
      if len(l2_slice) == 0:
        i += 1
        continue
      l2_offset = int(np.argmin(l2_slice))
      l2_idx = valid_pullback_idx + l2_offset
      l2_val = float(lows[l2_idx])

      if l2_val <= l1_val:
        i += 1
        continue

      # Step 4: Break above H1 to confirm HH and HL structure
      hh_conf_idx = None
      for c in range(l2_idx + 1, min(n - 3, l2_idx + 15)):
        if float(highs[c]) > h1_val:
          hh_conf_idx = c
          break

      if hh_conf_idx is None:
        i += 1
        continue

      # Step 5: After HH/HL is confirmed, find buying candle `b2` where NO pullback breaks `b2_low`
      # (i.e., last buying candle low is NOT broken -> should move upward)
      trade_found = False
      for b2 in range(hh_conf_idx, min(n - 3, hh_conf_idx + 6)):
        if b2 <= last_exit_idx:
          continue
        if np.isnan(float(avg_to[b2])) or float(avg_to[b2]) < MIN_TURNOVER:
          continue
        if not (float(closes[b2]) > float(opens[b2])):
          continue

        b2_low = float(lows[b2])
        b2_high = float(highs[b2])

        # Check subsequent bars: if `b2_low` is NOT broken before moving above `b2_high`, enter on `b2_high`
        no_pullback_break = True
        entry_k = None

        for m in range(b2 + 1, min(n - 1, b2 + 7)):
          if float(lows[m]) < b2_low:
            no_pullback_break = False
            break
          if float(highs[m]) >= b2_high:
            entry_k = m
            break

        if not no_pullback_break or entry_k is None:
          continue

        entry_price = round(b2_high, 2)
        sl_price = round(max(l2_val, b2_low) * 0.997, 2)
        if sl_price >= entry_price:
          sl_price = round(b2_low * 0.995, 2)
        if sl_price >= entry_price:
          sl_price = round(entry_price * 0.98, 2)

        risk_pts = entry_price - sl_price
        if risk_pts <= 0 or (risk_pts / entry_price) > MAX_RISK_PCT:
          continue

        tp_price = round(entry_price + (RR_RATIO * risk_pts), 2)
        entry_dt = dates[entry_k].strftime("%Y-%m-%d")

        exit_found = False
        for e in range(entry_k + 1, n):
          if float(lows[e]) <= sl_price:
            pnl = round(((sl_price - entry_price) / entry_price) * 100.0, 2)
            rows.append([
                sym_clean,
                entry_dt[:4],
                round(l1_val, 2),
                round(h1_val, 2),
                round(l2_val, 2),
                dates[b2].strftime("%Y-%m-%d"),
                entry_price,
                entry_dt,
                dates[e].strftime("%Y-%m-%d"),
                sl_price,
                tp_price,
                "LOSS",
                pnl,
            ])
            last_exit_idx = e
            i = e + 1
            trade_found = True
            exit_found = True
            break

          if float(highs[e]) >= tp_price:
            pnl = round(((tp_price - entry_price) / entry_price) * 100.0, 2)
            rows.append([
                sym_clean,
                entry_dt[:4],
                round(l1_val, 2),
                round(h1_val, 2),
                round(l2_val, 2),
                dates[b2].strftime("%Y-%m-%d"),
                entry_price,
                entry_dt,
                dates[e].strftime("%Y-%m-%d"),
                sl_price,
                tp_price,
                "WIN",
                pnl,
            ])
            last_exit_idx = e
            i = e + 1
            trade_found = True
            exit_found = True
            break

        if exit_found:
          break

      if not trade_found:
        i += 1

    return rows
  except Exception:
    return []


# -------------------------------------------------------------
# 2. RUN BACKTEST, PRINT SUMMARY & SAVE TO GOOGLE SHEET
# -------------------------------------------------------------
all_rows = []
for sym in STOCKS:
  all_rows.extend(backtest_hhhl_buy_low_pullback(sym))

if all_rows:
  cols = [
      "Symbol",
      "Year",
      "Base_L1",
      "Swing_H1",
      "HL_L2",
      "Buy2_Date",
      "Entry_Buy2_High",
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
      " HH/HL CONFIRMED (BUY LOW BREAK PULLBACK -> H1 BREAK) -> NO BUY LOW"
      " BREAK = UP MOVE"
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
        "HH/HL CONFIRMED (BUY LOW BREAK PULLBACK -> H1 BREAK) -> NO BUY LOW"
        f" BREAK = UP MOVE | {datetime.now(IST).strftime('%d-%b-%Y')}"
    ])
    ws.append_row(cols)
    ws.append_rows(all_rows, value_input_option="USER_ENTERED")
    print(f"✅ Saved backtest log to '{TAB_NAME}'!")
  except Exception as e:
    print(f"❌ Sheet update error: {e}")
else:
  print("⚠️ Koi trade nahi mili.")
    
