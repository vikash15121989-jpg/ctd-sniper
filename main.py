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
SWING_LEFT = 2
SWING_RIGHT = 2
MAX_HIGH_CLOSE_TOL = 0.01    # Allow up to +1.0% close above last buying candle's high
WAIT_AFTER_BUY_BARS = 8      # Max bars to wait for breakout above last buying candle's high
MAX_RISK_PCT = 0.08          # Max 8% risk cap from entry to SL
MIN_TURNOVER = 40_000_000    # ₹4 Cr minimum 20D avg turnover
RR_RATIO = 2.0

TAB_NAME = "BULLRUN_HHHL_LASTBUY_HIGH_BT"

print(
    "=== CTD_SNIPER BACKTEST: BULL RUN (HH + HL) -> LAST BUYING CANDLE"
    " (NO LOW CLOSE BREAK, <=1% HIGH CLOSE TOL) -> ENTRY @ BUY HIGH ==="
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


def is_bull_run_hh_hl(
    highs, lows, idx, left=SWING_LEFT, right=SWING_RIGHT, lookback=60
):
  """
    Checks if up to index `idx` (with confirmed pivots using `right` bars),
    the stock is in a bull run making Higher Highs (HH) and Higher Lows (HL).
    """
  start_i = max(left, idx - lookback)
  end_i = idx - right
  if end_i <= start_i:
    return False

  swing_highs = []
  swing_lows = []

  for p in range(start_i, end_i):
    h_val = float(highs[p])
    l_val = float(lows[p])

    if all(h_val > highs[p - l] for l in range(1, left + 1)) and all(
        h_val >= highs[p + r] for r in range(1, right + 1)
    ):
      swing_highs.append(h_val)

    if all(l_val < lows[p - l] for l in range(1, left + 1)) and all(
        l_val <= lows[p + r] for r in range(1, right + 1)
    ):
      swing_lows.append(l_val)

  if len(swing_highs) < 2 or len(swing_lows) < 2:
    return False

  has_hh = swing_highs[-1] > swing_highs[-2]
  has_hl = swing_lows[-1] > swing_lows[-2]
  return bool(has_hh and has_hl)


def simulate_buy_high_breakout(
    highs, lows, closes, dates, b_idx, entry_price, wait_bars=WAIT_AFTER_BUY_BARS
):
  """
    Starting after last buying candle `b_idx`:
    - Ensures no bar before entry closes below `lows[b_idx]` or closes > `entry_price * (1 + MAX_HIGH_CLOSE_TOL)`.
    - Enters at `entry_price` (`highs[b_idx]`) when `highs[m] >= entry_price`.
    - Simulates 1:2 RR SL/TP exit on subsequent bars.
    """
  n = len(highs)
  buy_low = float(lows[b_idx])
  max_close_allowed = entry_price * (1.0 + MAX_HIGH_CLOSE_TOL)
  limit_m = min(n - 1, b_idx + 1 + wait_bars)

  entry_k = None
  for m in range(b_idx + 1, limit_m):
    # Check bars strictly prior to entry candle `m` for structural hold
    prior_closes = closes[b_idx + 1 : m]
    if len(prior_closes) > 0:
      if np.any(prior_closes < buy_low) or np.any(
          prior_closes > max_close_allowed
      ):
        return None

    # Also ensure candle `m` itself hasn't already closed above tolerance before hitting entry_price
    if float(highs[m]) >= entry_price:
      if float(closes[m]) > max_close_allowed:
        return None
      entry_k = m
      break

  if entry_k is None:
    return None

  sl_price = round(float(np.min(lows[b_idx : entry_k + 1])) * 0.997, 2)
  if sl_price >= entry_price:
    sl_price = round(entry_price * 0.98, 2)

  risk_pts = entry_price - sl_price
  if risk_pts <= 0 or (risk_pts / entry_price) > MAX_RISK_PCT:
    return None

  tp_price = round(entry_price + (RR_RATIO * risk_pts), 2)
  entry_dt = dates[entry_k].strftime("%Y-%m-%d")

  for e in range(entry_k + 1, n):
    if float(lows[e]) <= sl_price:
      pnl = round(((sl_price - entry_price) / entry_price) * 100.0, 2)
      return entry_dt, dates[e].strftime("%Y-%m-%d"), sl_price, tp_price, "LOSS", pnl, e
    if float(highs[e]) >= tp_price:
      pnl = round(((tp_price - entry_price) / entry_price) * 100.0, 2)
      return entry_dt, dates[e].strftime("%Y-%m-%d"), sl_price, tp_price, "WIN", pnl, e

  return None


def backtest_bullrun_hhhl_lastbuy_high(symbol):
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

    min_bars = LOOKBACK_20D + SWING_LEFT + SWING_RIGHT + WAIT_AFTER_BUY_BARS + 8
    if len(df_d) < min_bars:
      return rows

    df_d["Turnover"] = df_d["Close"] * df_d["Volume"]
    df_d["Avg_Turnover_20D"] = df_d["Turnover"].rolling(window=LOOKBACK_20D).mean()

    opens = df_d["Open"].values.astype(float)
    highs = df_d["High"].values.astype(float)
    lows = df_d["Low"].values.astype(float)
    closes = df_d["Close"].values.astype(float)
    avg_to = df_d["Avg_Turnover_20D"].values.astype(float)
    dates = df_d.index

    last_exit_idx = -1
    b = LOOKBACK_20D + SWING_LEFT + SWING_RIGHT

    while b < len(df_d) - 4:
      if b <= last_exit_idx:
        b += 1
        continue

      d_avg_to = float(avg_to[b])
      if np.isnan(d_avg_to) or d_avg_to < MIN_TURNOVER:
        b += 1
        continue

      # 1. Bull run with HH and HL
      if not is_bull_run_hh_hl(highs, lows, b):
        b += 1
        continue

      # 2. Last buying candle (Close > Open) in impulse
      if not (float(closes[b]) > float(opens[b])):
        b += 1
        continue

      entry_price = round(float(highs[b]), 2)
      if entry_price <= 0:
        b += 1
        continue

      outcome = simulate_buy_high_breakout(
          highs, lows, closes, dates, b, entry_price
      )
      if outcome is not None:
        entry_dt, exit_dt, sl_px, tp_px, res, pnl, ex_idx = outcome
        last_exit_idx = ex_idx
        rows.append([
            sym_clean,
            entry_dt[:4],
            dates[b].strftime("%Y-%m-%d"),
            round(float(opens[b]), 2),
            round(float(lows[b]), 2),
            round(float(closes[b]), 2),
            entry_price,
            entry_dt,
            exit_dt,
            sl_px,
            tp_px,
            res,
            pnl,
        ])
        b = ex_idx + 1
      else:
        b += 1

    return rows
  except Exception:
    return []


# -------------------------------------------------------------
# 2. RUN BACKTEST, PRINT SUMMARY & SAVE TO GOOGLE SHEET
# -------------------------------------------------------------
all_rows = []
for sym in STOCKS:
  all_rows.extend(backtest_bullrun_hhhl_lastbuy_high(sym))

if all_rows:
  cols = [
      "Symbol",
      "Year",
      "Buy_Candle_Date",
      "Buy_Open",
      "Buy_Low",
      "Buy_Close",
      "Entry_Buy_High",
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
  print(" BULL RUN (HH + HL) -> LAST BUYING CANDLE HIGH ENTRY")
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
        "BULL RUN (HH + HL) -> LAST BUYING CANDLE HIGH ENTRY |"
        f" {datetime.now(IST).strftime('%d-%b-%Y')}"
    ])
    ws.append_row(cols)
    ws.append_rows(all_rows, value_input_option="USER_ENTERED")
    print(f"✅ Saved backtest log to '{TAB_NAME}'!")
  except Exception as e:
    print(f"❌ Sheet update error: {e}")
else:
  print("⚠️ Koi trade nahi mili.")
    
