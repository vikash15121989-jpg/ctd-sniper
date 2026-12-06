from datetime import datetime
import json
import os
import gspread
import numpy as np
import pandas as pd
import pytz
import yfinance as yf

IST = pytz.timezone("Asia/Kolkata")
print(
    "=== CTD_SNIPER BACKTEST: FRESH ATH MONTHLY SWING (3M/3M) BREAKOUT"
    " ENTRY ==="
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
  print(
      f"✅ Loaded {len(STOCKS)} equity stocks (filtered out"
      " ETFs/indices/invalid)."
  )
except Exception as e:
  print(f"❌ Google Sheet Connection Error: {e}")
  STOCKS = []


def get_bullish_signal(
    prev_o, prev_h, prev_l, prev_c, curr_o, curr_h, curr_l, curr_c
):
  """Returns bullish reversal/breakout candle signal."""
  total_range = curr_h - curr_l
  if total_range <= 1e-9 or curr_c <= 0:
    return ""

  body = abs(curr_c - curr_o)
  lower_wick = min(curr_o, curr_c) - curr_l
  upper_wick = curr_h - max(curr_o, curr_c)
  is_green = curr_c > curr_o

  if (
      prev_c < prev_o
      and is_green
      and min(curr_o, curr_c) <= min(prev_o, prev_c)
      and max(curr_o, curr_c) >= max(prev_o, prev_c)
  ):
    return "BULLISH_ENGULFING"

  if (
      curr_c >= curr_o
      and (body / curr_c) >= 0.003
      and lower_wick >= 1.8 * body
      and upper_wick <= 0.4 * body
  ):
    return "HAMMER"

  if (
      is_green
      and (body / total_range) >= 0.45
      and ((curr_c - curr_l) / total_range) >= 0.65
  ):
    return "BULLISH_GREEN"

  return ""


def get_ath_monthly_swing_breakout(df_m, lookback=3):
  """
    1. Scans monthly bars (excluding currently forming last bar) right-to-left.
    2. Finds swing high `j` greater than `lookback` bars before and `lookback` bars after.
    3. Verifies `j` is an All-Time High up to index `j`.
    4. Finds first subsequent month (`k > j`) that crosses above `val`.
    """
  highs = df_m["High"].values
  closes = df_m["Close"].values
  dates = df_m.index
  n = len(df_m)

  start_idx = n - 2 - lookback
  if start_idx < lookback:
    return None

  for j in range(start_idx, lookback - 1, -1):
    val = float(highs[j])
    left_ok = all(val > float(highs[k]) for k in range(j - lookback, j))
    right_ok = all(
        val > float(highs[k]) for k in range(j + 1, j + lookback + 1)
    )
    if not (left_ok and right_ok):
      continue

    ath_so_far = max(float(highs[k]) for k in range(0, j + 1))
    if val < ath_so_far:
      continue

    break_idx = None
    for k in range(j + 1, n):
      if float(highs[k]) > val or float(closes[k]) > val:
        break_idx = k
        break

    if break_idx is None:
      continue

    return {
        "swing_date": dates[j],
        "level": val,
        "break_date": dates[break_idx],
    }

  return None


def simulate_exit(sub, start_k, entry_price, sl_price, tp_price):
  highs = sub["High"].values
  lows = sub["Low"].values
  dates = sub.index

  for k in range(start_k + 1, len(sub)):
    d_low = float(lows[k])
    d_high = float(highs[k])
    curr_dt = dates[k]

    if d_low <= sl_price:
      pnl = ((sl_price - entry_price) / entry_price) * 100.0
      return "LOSS", curr_dt.strftime("%Y-%m-%d"), round(pnl, 2)

    if d_high >= tp_price:
      pnl = ((tp_price - entry_price) / entry_price) * 100.0
      return "WIN", curr_dt.strftime("%Y-%m-%d"), round(pnl, 2)

  return None, None, None


def backtest_fresh_ath_breakout(
    symbol,
    lookback=3,
    rr_ratio=2.0,
    min_turnover=20_000_000,
    max_bars_after_break=15,
    max_above_pct=3.0,
):
  rows = []
  try:
    sym_clean = clean_symbol(symbol)
    ticker = f"{sym_clean}.NS"
    df_m = yf.download(
        ticker,
        start="2015-01-01",
        interval="1mo",
        auto_adjust=False,
        progress=False,
        threads=False,
    )
    df_d = yf.download(
        ticker,
        start="2015-01-01",
        interval="1d",
        auto_adjust=False,
        progress=False,
        threads=False,
    )

    if df_m is None or df_d is None or df_m.empty or df_d.empty:
      return rows
    if isinstance(df_m.columns, pd.MultiIndex):
      df_m.columns = df_m.columns.get_level_values(0)
    if isinstance(df_d.columns, pd.MultiIndex):
      df_d.columns = df_d.columns.get_level_values(0)

    df_m.dropna(subset=["Open", "High", "Low", "Close"], inplace=True)
    df_d.dropna(subset=["Open", "High", "Low", "Close", "Volume"], inplace=True)
    if len(df_d) < 205 or len(df_m) < (lookback * 2 + 2):
      return rows

    sw = get_ath_monthly_swing_breakout(df_m, lookback=lookback)
    if sw is None:
      return rows

    df_d["EMA200"] = df_d["Close"].ewm(span=200, adjust=False).mean()
    df_d["Turnover"] = df_d["Close"] * df_d["Volume"]
    df_d["Avg_Turnover_20D"] = df_d["Turnover"].rolling(window=20).mean()

    sw_lvl = sw["level"]
    max_entry_lvl = sw_lvl * (1.0 + max_above_pct / 100.0)

    sub = df_d[df_d.index >= sw["break_date"]]
    if len(sub) < 2:
      return rows

    opens = sub["Open"].values
    highs = sub["High"].values
    lows = sub["Low"].values
    closes = sub["Close"].values
    ema200 = sub["EMA200"].values
    avg_to = sub["Avg_Turnover_20D"].values
    dates = sub.index

    # Look only in the initial fresh breakout window (`k` from 0 up to max_bars_after_break)
    search_limit = min(len(sub), max_bars_after_break)
    for k in range(0, search_limit):
      if k == 0:
        # Use previous day from full df_d if available for engulfing check
        prev_slice = df_d[df_d.index < sub.index[0]]
        if prev_slice.empty:
          continue
        prev_row = prev_slice.iloc[-1]
        prev_o, prev_h, prev_l, prev_c = (
            float(prev_row["Open"]),
            float(prev_row["High"]),
            float(prev_row["Low"]),
            float(prev_row["Close"]),
        )
      else:
        prev_o, prev_h, prev_l, prev_c = (
            float(opens[k - 1]),
            float(highs[k - 1]),
            float(lows[k - 1]),
            float(closes[k - 1]),
        )

      d_open = float(opens[k])
      d_high = float(highs[k])
      d_low = float(lows[k])
      d_close = float(closes[k])
      d_ema200 = float(ema200[k])
      d_avg_to = float(avg_to[k])
      curr_dt = dates[k]

      if np.isnan(d_avg_to) or d_avg_to < min_turnover or d_close <= d_ema200:
        continue

      # Fresh cross/breakout near/above ATH swing level (not already run far away)
      is_fresh_break = (d_high > sw_lvl) and (d_close <= max_entry_lvl)
      if not is_fresh_break:
        continue

      bull_sig = get_bullish_signal(
          prev_o, prev_h, prev_l, prev_c, d_open, d_high, d_low, d_close
      )
      if bull_sig:
        entry_price = round(max(d_close, sw_lvl), 2)
        sl_price = round(min(d_low, sw_lvl) * 0.99, 2)
        risk_pts = entry_price - sl_price
        if risk_pts <= 0:
          continue

        tp_price = round(entry_price + (rr_ratio * risk_pts), 2)
        res, exit_dt, pnl = simulate_exit(sub, k, entry_price, sl_price, tp_price)
        if res is not None:
          rows.append({
              "Symbol": sym_clean,
              "Signal": bull_sig,
              "ATH_Swing_Date": sw["swing_date"].strftime("%Y-%m"),
              "Break_Month": sw["break_date"].strftime("%Y-%m"),
              "ATH_Level": round(sw_lvl, 2),
              "Entry_Date": curr_dt.strftime("%Y-%m-%d"),
              "Exit_Date": exit_dt,
              "Entry_Price": entry_price,
              "SL_Price": sl_price,
              "TP_Price": tp_price,
              "Result": res,
              "PnL_%": pnl,
          })
          break

    return rows
  except Exception:
    return []


# -------------------------------------------------------------
# 2. RUN BACKTEST, PRINT SUMMARY & SAVE TO GOOGLE SHEET
# -------------------------------------------------------------
all_rows = []
for sym in STOCKS:
  all_rows.extend(
      backtest_fresh_ath_breakout(
          sym,
          lookback=3,
          rr_ratio=2.0,
          min_turnover=20_000_000,
          max_bars_after_break=15,
          max_above_pct=3.0,
      )
  )

if all_rows:
  df_all = pd.DataFrame(all_rows)
  tot = len(df_all)
  w = len(df_all[df_all["Result"] == "WIN"])
  l = len(df_all[df_all["Result"] == "LOSS"])
  wr = round((w / tot) * 100, 2)
  pnl = round(df_all["PnL_%"].sum(), 2)

  print("\n===========================================================")
  print(" FRESH ATH MONTHLY SWING (3M/3M) BREAKOUT BACKTEST")
  print("===========================================================")
  print(
      f" OVERALL | Trades: {tot:<4} | Wins: {w:<4} | Losses: {l:<4} |"
      f" Win Rate: {wr:>6}% | PnL: {pnl:>8}%"
  )
  print("===========================================================")

  tab_name = "FRESH_ATH_SWING_BREAKOUT_BT"
  try:
    ws = (
        sh.worksheet(tab_name)
        if tab_name in [x.title for x in sh.worksheets()]
        else sh.add_worksheet(tab_name, 4000, 15)
    )
    ws.clear()
    ws.append_row([
        "FRESH ATH MONTHLY SWING (3M/3M) BREAKOUT |"
        f" {datetime.now(IST).strftime('%d-%b-%Y')}"
    ])
    ws.append_row([
        "Symbol",
        "Signal",
        "ATH Swing Date",
        "Break Month",
        "ATH Level",
        "Entry Date",
        "Exit Date",
        "Entry Price",
        "SL Price",
        "TP Price",
        "Result",
        "PnL %",
    ])
    ws.append_rows(df_all.values.tolist(), value_input_option="USER_ENTERED")
    print(f"✅ Saved backtest log to '{tab_name}'!")
  except Exception as e:
    print(f"❌ Sheet update error: {e}")
else:
  print("⚠️ Koi trade nahi mili.")
    
