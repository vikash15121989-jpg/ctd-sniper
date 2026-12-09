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
MN_VOL_LOOKBACK = 12          # 12-month average volume baseline
ULTRA_VOL_MULT = 2.0          # Ultra-high volume selling candle: >= 2.0x 12M avg volume
MIN_HOLD_MONTHS_BEFORE_BD = 1 # At least 1 month holding before low breaks by close
MAX_MONTHS_TO_BD = 12         # Max months to wait for low close breakdown
MAX_MONTHS_TO_RECLAIM = 18    # Max months after breakdown to reclaim ultra-vol candle high
MAX_RISK_PCT = 0.15           # Monthly swing setups have wider ranges; cap max risk at 15%
MIN_TURNOVER = 40_000_000     # ₹4 Cr minimum 20D avg turnover
RR_RATIO = 2.0

TAB_NAME = "MN_ULTRAVOL_SELL_BREAK_RECLAIM_BT"

print(
    "=== CTD_SNIPER BACKTEST: MONTHLY ULTRA-VOL SELL CANDLE -> LOW/HIGH"
    " CLOSE HOLD -> LOW CLOSE BREAK -> RECLAIM SELL HIGH ==="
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


def get_daily_turnover_on_or_before(df_d: pd.DataFrame, target_dt):
  """Returns 20D average turnover on or before `target_dt` without look-ahead."""
  if df_d is None or df_d.empty:
    return None
  sub = df_d[df_d.index <= target_dt]
  if len(sub) < LOOKBACK_20D:
    return None
  val = float(sub["Avg_Turnover_20D"].iloc[-1])
  return None if np.isnan(val) else val


def backtest_monthly_ultravol_sell_reclaim(symbol):
  rows = []
  try:
    sym_clean = clean_symbol(symbol)
    ticker = f"{sym_clean}.NS"

    df_d = yf.download(
        ticker,
        start="2014-01-01",
        interval="1d",
        auto_adjust=False,
        progress=False,
        threads=False,
    )
    df_m = yf.download(
        ticker,
        start="2014-01-01",
        interval="1mo",
        auto_adjust=False,
        progress=False,
        threads=False,
    )

    if df_d is None or df_d.empty or df_m is None or df_m.empty:
      return rows

    if isinstance(df_d.columns, pd.MultiIndex):
      df_d.columns = df_d.columns.get_level_values(0)
    if isinstance(df_m.columns, pd.MultiIndex):
      df_m.columns = df_m.columns.get_level_values(0)

    df_d.dropna(subset=["Open", "High", "Low", "Close", "Volume"], inplace=True)
    df_m.dropna(
        subset=["Open", "High", "Low", "Close", "Volume"], inplace=True
    )

    if df_d.index.tz is not None:
      df_d.index = df_d.index.tz_localize(None)
    if df_m.index.tz is not None:
      df_m.index = df_m.index.tz_localize(None)

    if len(df_m) < MN_VOL_LOOKBACK + 5 or len(df_d) < LOOKBACK_20D + 10:
      return rows

    df_d["Turnover"] = df_d["Close"] * df_d["Volume"]
    df_d["Avg_Turnover_20D"] = df_d["Turnover"].rolling(window=LOOKBACK_20D).mean()

    df_m["Avg_Vol_12M"] = df_m["Volume"].rolling(window=MN_VOL_LOOKBACK).mean()

    m_opens = df_m["Open"].values.astype(float)
    m_highs = df_m["High"].values.astype(float)
    m_lows = df_m["Low"].values.astype(float)
    m_closes = df_m["Close"].values.astype(float)
    m_vols = df_m["Volume"].values.astype(float)
    m_avg_vol = df_m["Avg_Vol_12M"].values.astype(float)
    m_dates = df_m.index

    n_m = len(df_m)
    last_exit_m_idx = -1
    m_idx = MN_VOL_LOOKBACK

    while m_idx < n_m - 3:
      if m_idx <= last_exit_m_idx:
        m_idx += 1
        continue

      # 1. Monthly selling candle (Close < Open) with ultra-high volume
      is_sell_candle = float(m_closes[m_idx]) < float(m_opens[m_idx])
      base_avg_vol = float(m_avg_vol[m_idx])
      if not is_sell_candle or np.isnan(base_avg_vol) or base_avg_vol <= 0:
        m_idx += 1
        continue

      vol_mult = float(m_vols[m_idx]) / base_avg_vol
      if vol_mult < ULTRA_VOL_MULT:
        m_idx += 1
        continue

      sell_high = round(float(m_highs[m_idx]), 2)
      sell_low = round(float(m_lows[m_idx]), 2)
      if sell_high <= sell_low or sell_low <= 0:
        m_idx += 1
        continue

      # 2. Scan subsequent months:
      # - Before low breaks by close: low must NOT break by close (`close >= sell_low`),
      #   AND high must NOT break by close (`close <= sell_high`).
      # - Then low breaks by close at `bd_idx`.
      bd_idx = None
      pre_bd_ok = True
      bd_limit = min(n_m - 2, m_idx + 1 + MAX_MONTHS_TO_BD)

      for j in range(m_idx + 1, bd_limit):
        j_close = float(m_closes[j])

        # Low broke by close before minimum hold months
        if j_close < sell_low:
          if (j - m_idx) < MIN_HOLD_MONTHS_BEFORE_BD:
            pre_bd_ok = False
            break
          bd_idx = j
          break

        # Before low breaks, high must not be broken by close
        if j_close > sell_high:
          pre_bd_ok = False
          break

      if not pre_bd_ok or bd_idx is None:
        m_idx += 1
        continue

      # 3. After low breakdown (`bd_idx`), wait for price to turn back up and break `sell_high`
      entry_m_idx = None
      reclaim_limit = min(n_m - 1, bd_idx + 1 + MAX_MONTHS_TO_RECLAIM)

      for r in range(bd_idx + 1, reclaim_limit):
        if float(m_highs[r]) >= sell_high:
          entry_m_idx = r
          break

      if entry_m_idx is None:
        m_idx += 1
        continue

      entry_dt_obj = m_dates[entry_m_idx]
      avg_to = get_daily_turnover_on_or_before(df_d, entry_dt_obj)
      if avg_to is None or avg_to < MIN_TURNOVER:
        m_idx += 1
        continue

      entry_price = sell_high
      # Swing low between breakdown and entry month as structural SL reference
      post_bd_low = float(np.min(m_lows[bd_idx : entry_m_idx + 1]))
      sl_price = round(post_bd_low * 0.99, 2)
      if sl_price >= entry_price:
        sl_price = round(sell_low * 0.98, 2)

      risk_pts = entry_price - sl_price
      if risk_pts <= 0 or (risk_pts / entry_price) > MAX_RISK_PCT:
        m_idx += 1
        continue

      tp_price = round(entry_price + (RR_RATIO * risk_pts), 2)
      entry_dt_str = entry_dt_obj.strftime("%Y-%m-%d")

      # Check exit on entry month or subsequent monthly candles
      trade_closed = False
      for e in range(entry_m_idx, n_m):
        e_low = float(m_lows[e])
        e_high = float(m_highs[e])

        # If entry happens on `entry_m_idx`, ensure we only count a low breach if not already broken prior
        if e_low <= sl_price:
          pnl = round(((sl_price - entry_price) / entry_price) * 100.0, 2)
          rows.append([
              sym_clean,
              entry_dt_str[:4],
              m_dates[m_idx].strftime("%Y-%m-%d"),
              round(vol_mult, 2),
              sell_low,
              sell_high,
              m_dates[bd_idx].strftime("%Y-%m-%d"),
              entry_price,
              entry_dt_str,
              m_dates[e].strftime("%Y-%m-%d"),
              sl_price,
              tp_price,
              "LOSS",
              pnl,
          ])
          last_exit_m_idx = e
          m_idx = e + 1
          trade_closed = True
          break

        if e_high >= tp_price:
          pnl = round(((tp_price - entry_price) / entry_price) * 100.0, 2)
          rows.append([
              sym_clean,
              entry_dt_str[:4],
              m_dates[m_idx].strftime("%Y-%m-%d"),
              round(vol_mult, 2),
              sell_low,
              sell_high,
              m_dates[bd_idx].strftime("%Y-%m-%d"),
              entry_price,
              entry_dt_str,
              m_dates[e].strftime("%Y-%m-%d"),
              sl_price,
              tp_price,
              "WIN",
              pnl,
          ])
          last_exit_m_idx = e
          m_idx = e + 1
          trade_closed = True
          break

      if not trade_closed:
        m_idx += 1

    return rows
  except Exception:
    return []


# -------------------------------------------------------------
# 2. RUN BACKTEST, PRINT SUMMARY & SAVE TO GOOGLE SHEET
# -------------------------------------------------------------
all_rows = []
for sym in STOCKS:
  all_rows.extend(backtest_monthly_ultravol_sell_reclaim(sym))

if all_rows:
  cols = [
      "Symbol",
      "Year",
      "Sell_Candle_Date",
      "Vol_Mult_12M",
      "Sell_Low",
      "Sell_High",
      "Low_Break_Month",
      "Entry_Sell_High",
      "Entry_Month",
      "Exit_Month",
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
      " MONTHLY ULTRA-VOL SELL CANDLE -> LOW CLOSE BREAK -> RECLAIM SELL HIGH"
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
        else sh.add_worksheet(TAB_NAME, max(3000, tot + 20), 15)
    )
    ws.clear()
    ws.append_row([
        "MONTHLY ULTRA-VOL SELL CANDLE -> LOW CLOSE BREAK -> RECLAIM SELL HIGH"
        f" | {datetime.now(IST).strftime('%d-%b-%Y')}"
    ])
    ws.append_row(cols)
    ws.append_rows(all_rows, value_input_option="USER_ENTERED")
    print(f"✅ Saved backtest log to '{TAB_NAME}'!")
  except Exception as e:
    print(f"❌ Sheet update error: {e}")
else:
  print("⚠️ Koi trade nahi mili.")
    
