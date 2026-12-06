from datetime import datetime
import json
import os
import gspread
import numpy as np
import pandas as pd
import pytz
import yfinance as yf

IST = pytz.timezone("Asia/Kolkata")
MIN_ATH_AGE_MONTHS = 6
MIN_VOL_RATIO = 1.5
MIN_TURNOVER = 20_000_000
RR_RATIO = 2.0

print(
    "=== CTD_SNIPER BACKTEST: ROLLING ATH (6M+ BASE) + DAILY CLOSE +"
    " 1.5X VOL ==="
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


def get_confirmed_monthly_ath_before_date(df_m_completed, target_dt):
  past_m = df_m_completed[df_m_completed.index < target_dt]
  if past_m.empty:
    return None, None

  highs = past_m["High"].values
  idx = int(np.argmax(highs))
  return float(highs[idx]), past_m.index[idx]


def months_between(earlier_dt, later_dt):
  return (later_dt.year - earlier_dt.year) * 12 + (
      later_dt.month - earlier_dt.month
  )


def backtest_ath_filtered_breakout(
    symbol,
    min_age_months=MIN_ATH_AGE_MONTHS,
    min_vol_ratio=MIN_VOL_RATIO,
    rr_ratio=RR_RATIO,
    min_turnover=MIN_TURNOVER,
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
    if len(df_d) < 25 or len(df_m) < 4:
      return rows

    df_m_completed = df_m.iloc[:-1].copy()
    if len(df_m_completed) < 2:
      return rows

    df_d["Turnover"] = df_d["Close"] * df_d["Volume"]
    df_d["Avg_Turnover_20D"] = df_d["Turnover"].rolling(window=20).mean()
    df_d["Avg_Vol_20D"] = df_d["Volume"].rolling(window=20).mean()

    opens = df_d["Open"].values
    highs = df_d["High"].values
    lows = df_d["Low"].values
    closes = df_d["Close"].values
    vols = df_d["Volume"].values
    avg_to = df_d["Avg_Turnover_20D"].values
    avg_vol = df_d["Avg_Vol_20D"].values
    dates = df_d.index

    last_triggered_ath_lvl = None

    for k in range(1, len(df_d)):
      curr_dt = dates[k]
      ath_lvl, ath_month_dt = get_confirmed_monthly_ath_before_date(
          df_m_completed, curr_dt
      )
      if ath_lvl is None or ath_month_dt is None:
        continue

      # Lock ATH level once triggered so repeated minor re-crosses don't fire
      if (
          last_triggered_ath_lvl is not None
          and abs(ath_lvl - last_triggered_ath_lvl) <= 1e-6
      ):
        continue

      age_m = months_between(ath_month_dt, curr_dt)
      if age_m < min_age_months:
        continue

      d_open = float(opens[k])
      d_high = float(highs[k])
      d_low = float(lows[k])
      d_close = float(closes[k])
      d_vol = float(vols[k])
      d_avg_to = float(avg_to[k])
      d_avg_vol = float(avg_vol[k])

      if np.isnan(d_avg_to) or d_avg_to < min_turnover:
        continue
      if np.isnan(d_avg_vol) or d_avg_vol <= 0 or d_vol < (min_vol_ratio * d_avg_vol):
        continue
      if d_close <= ath_lvl:
        continue

      bull_sig = get_bullish_signal(
          float(opens[k - 1]),
          float(highs[k - 1]),
          float(lows[k - 1]),
          float(closes[k - 1]),
          d_open,
          d_high,
          d_low,
          d_close,
      )
      if not bull_sig:
        continue

      entry_price = round(d_close, 2)
      sl_price = round(min(d_low, ath_lvl) * 0.99, 2)
      risk_pts = entry_price - sl_price
      if risk_pts <= 0:
        continue

      tp_price = round(entry_price + (rr_ratio * risk_pts), 2)
      res, exit_dt, pnl = simulate_exit(df_d, k, entry_price, sl_price, tp_price)
      if res is not None:
        last_triggered_ath_lvl = ath_lvl
        vol_mult = round(d_vol / d_avg_vol, 2)
        rows.append({
            "Symbol": sym_clean,
            "Signal": bull_sig,
            "ATH_Month": ath_month_dt.strftime("%Y-%m"),
            "ATH_Age_M": age_m,
            "Monthly_ATH": round(ath_lvl, 2),
            "Vol_Mult": vol_mult,
            "Entry_Date": curr_dt.strftime("%Y-%m-%d"),
            "Exit_Date": exit_dt,
            "Entry_Price": entry_price,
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
      backtest_ath_filtered_breakout(
          sym,
          min_age_months=MIN_ATH_AGE_MONTHS,
          min_vol_ratio=MIN_VOL_RATIO,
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

  print("\n===========================================================")
  print(" ROLLING ATH (6M+ BASE) + DAILY CLOSE + 1.5X VOL BACKTEST")
  print("===========================================================")
  print(
      f" OVERALL | Trades: {tot:<4} | Wins: {w:<4} | Losses: {l:<4} |"
      f" Win Rate: {wr:>6}% | PnL: {pnl:>8}%"
  )
  print("===========================================================")

  tab_name = "ATH_6M_BASE_15X_VOL_BT"
  try:
    ws = (
        sh.worksheet(tab_name)
        if tab_name in [x.title for x in sh.worksheets()]
        else sh.add_worksheet(tab_name, 4000, 15)
    )
    ws.clear()
    ws.append_row([
        "ROLLING ATH (6M+ BASE) + DAILY CLOSE + 1.5X VOL |"
        f" {datetime.now(IST).strftime('%d-%b-%Y')}"
    ])
    ws.append_row([
        "Symbol",
        "Signal",
        "ATH Month",
        "ATH Age (M)",
        "Monthly ATH",
        "Vol Mult",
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
    
