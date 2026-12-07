from datetime import datetime
import json
import os
import gspread
import numpy as np
import pandas as pd
import pytz
import yfinance as yf

IST = pytz.timezone("Asia/Kolkata")
LOOKBACK_10D = 10
WK_SWING_LEFT = 3
WK_SWING_RIGHT = 3
MIN_TURNOVER = 40_000_000  # ₹4 Cr minimum 20D avg turnover
RR_RATIO = 2.0

print(
    "=== CTD_SNIPER BACKTEST (NO EMA): WK BULLISH CHoCH (3L/3R) + >10D VOL +"
    " EXACT 10D HIGH ==="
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


def has_weekly_bullish_choch_3lr(
    df_w, target_dt, left=WK_SWING_LEFT, right=WK_SWING_RIGHT
):
  """
    Checks confirmed weekly bars up to `target_dt` for a Bullish CHoCH using 3 left & 3 right
    weekly swing highs, returning (is_choch, swing_high_level, break_date_str).
    """
  if df_w is None or df_w.empty:
    return False, None, None

  past_w = df_w[df_w.index <= target_dt]
  min_w_bars = left + right + 3
  if len(past_w) < min_w_bars:
    return False, None, None

  w_highs = past_w["High"].values.astype(float)
  w_closes = past_w["Close"].values.astype(float)
  w_dates = past_w.index

  pivot_highs = []
  end_idx = len(past_w) - right
  for idx in range(left, end_idx):
    h_val = w_highs[idx]
    left_ok = all(h_val > w_highs[idx - l] for l in range(1, left + 1))
    right_ok = all(h_val >= w_highs[idx + r] for r in range(1, right + 1))
    if left_ok and right_ok:
      pivot_highs.append((idx, h_val))

  if len(pivot_highs) < 2:
    return False, None, None

  prev_swing_idx, prev_swing_high = pivot_highs[-2]
  last_swing_idx, last_swing_high = pivot_highs[-1]

  is_lower_high_or_pullback = last_swing_high <= prev_swing_high * 1.02
  if not is_lower_high_or_pullback:
    return False, None, None

  for w_i in range(last_swing_idx + 1, len(past_w)):
    if w_closes[w_i] > last_swing_high:
      return True, round(last_swing_high, 2), w_dates[w_i].strftime("%Y-%m-%d")

  return False, None, None


def backtest_choch_vol10d_10dhigh_no_ema(
    symbol,
    lookback_10d=LOOKBACK_10D,
    rr_ratio=RR_RATIO,
    min_turnover=MIN_TURNOVER,
):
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

    min_bars = lookback_10d + 20
    if len(df_d) < min_bars or len(df_w) < (WK_SWING_LEFT + WK_SWING_RIGHT + 3):
      return rows

    df_d["Turnover"] = df_d["Close"] * df_d["Volume"]
    df_d["Avg_Turnover_20D"] = df_d["Turnover"].rolling(window=20).mean()

    highs = df_d["High"].values
    lows = df_d["Low"].values
    closes = df_d["Close"].values
    vols = df_d["Volume"].values
    avg_to = df_d["Avg_Turnover_20D"].values
    dates = df_d.index

    last_exit_idx = -1
    start_k = max(20, lookback_10d + 1)

    for k in range(start_k, len(df_d)):
      if k <= last_exit_idx:
        continue

      d_avg_to = float(avg_to[k])
      if np.isnan(d_avg_to) or d_avg_to < min_turnover:
        continue

      prev_10d_highs = highs[k - lookback_10d : k]
      prev_10d_vols = vols[k - lookback_10d : k]
      if len(prev_10d_highs) < lookback_10d or len(prev_10d_vols) < lookback_10d:
        continue

      max_high_10d = float(np.max(prev_10d_highs))
      max_vol_10d = float(np.max(prev_10d_vols))

      d_high = float(highs[k])
      d_low = float(lows[k])
      d_close = float(closes[k])
      d_vol = float(vols[k])

      # Volume > 10D max volume and exact 10D high reached
      if d_vol <= max_vol_10d or d_high < max_high_10d:
        continue

      # Weekly Bullish CHoCH confirmed up to current date
      choch_ok, choch_lvl, choch_wk_dt = has_weekly_bullish_choch_3lr(
          df_w, dates[k]
      )
      if not choch_ok:
        continue

      entry_price = round(max_high_10d, 2)
      recent_low = float(np.min(lows[k - lookback_10d : k + 1]))
      sl_price = round(min(d_low, recent_low, entry_price * 0.985), 2)
      if sl_price >= entry_price:
        sl_price = round(entry_price * 0.98, 2)

      risk_pts = entry_price - sl_price
      if risk_pts <= 0:
        continue

      tp_price = round(entry_price + (rr_ratio * risk_pts), 2)
      res, exit_dt, pnl = simulate_exit(df_d, k, entry_price, sl_price, tp_price)
      if res is not None:
        exit_idx = int(np.where(dates.strftime("%Y-%m-%d") == exit_dt)[0][0])
        last_exit_idx = exit_idx
        vol_vs_10d = round(d_vol / max_vol_10d, 2) if max_vol_10d > 0 else 0.0
        rows.append({
            "Symbol": sym_clean,
            "Year": dates[k].strftime("%Y"),
            "Wk_CHoCH_Lvl": choch_lvl,
            "Wk_Break_Date": choch_wk_dt,
            "Close_Price": round(d_close, 2),
            "Exact_10D_High": entry_price,
            "Vol_vs_10DMax": vol_vs_10d,
            "Entry_Date": dates[k].strftime("%Y-%m-%d"),
            "Exit_Date": exit_dt,
            "SL_Price": sl_price,
            "TP_Price": tp_price,
            "Result": res,
            "PnL_%": pnl,
        })

    return rows
  except Exception:
    return []


# -------------------------------------------------------------
# 2. RUN BACKTEST, PRINT SUMMARY & SAVE TO GOOGLE SHEET
# -------------------------------------------------------------
all_rows = []
for sym in STOCKS:
  all_rows.extend(
      backtest_choch_vol10d_10dhigh_no_ema(
          sym,
          lookback_10d=LOOKBACK_10D,
          rr_ratio=RR_RATIO,
          min_turnover=MIN_TURNOVER,
      )
  )

if all_rows:
  df_all = pd.DataFrame(all_rows)
  tot = len(df_all)
  w = len(df_all[df_all["Result"] == "WIN"])
  l = len(df_all[df_all["Result"] == "LOSS"])
  wr = round((w / tot) * 100, 2)
  pnl = round(df_all["PnL_%"].sum(), 2)
  num_years = max(1, df_all["Year"].nunique())
  avg_trades_per_yr = round(tot / num_years, 1)

  print("\n===========================================================")
  print(" WK BULLISH CHoCH (3L/3R) + >10D VOL + EXACT 10D HIGH (NO EMA)")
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
      f" OVERALL | Trades: {tot:<4} (~{avg_trades_per_yr}/yr) | Wins: {w:<4} |"
      f" Losses: {l:<4} | Win Rate: {wr:>6}% | PnL: {pnl:>8}%"
  )
  print("===========================================================")

  tab_name = "WK_CHOCH3_VOL10D_10DHIGH_BT"
  try:
    ws = (
        sh.worksheet(tab_name)
        if tab_name in [x.title for x in sh.worksheets()]
        else sh.add_worksheet(tab_name, 5000, 15)
    )
    ws.clear()
    ws.append_row([
        "WK BULLISH CHoCH (3L/3R) + >10D VOL + EXACT 10D HIGH (NO EMA) |"
        f" {datetime.now(IST).strftime('%d-%b-%Y')}"
    ])
    ws.append_row([
        "Symbol",
        "Year",
        "Weekly CHoCH Level",
        "Weekly Break Date",
        "Close Price",
        "Exact 10D High (Entry)",
        "Vol vs 10D Max",
        "Entry Date",
        "Exit Date",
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
    
