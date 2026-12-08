from datetime import datetime
import json
import os
import gspread
import numpy as np
import pandas as pd
import pytz
import yfinance as yf

IST = pytz.timezone("Asia/Kolkata")
MC_LOOKBACK = 3  # Encompasses prior 3 candles' high & low
MAX_WAIT_BARS = 15  # Max bars to wait for MC high break while MC low stays intact
WK_SWING_LEFT = 3
WK_SWING_RIGHT = 3
MIN_TURNOVER = 40_000_000  # ₹4 Cr minimum 20D avg turnover
RR_RATIO = 2.0

TAB_NAME = "WK_CHOCH3_MASTER_CANDLE_BT"

print(
    "=== CTD_SNIPER BACKTEST: WK CHoCH (3L/3R) -> MASTER CANDLE (LOW INTACT ->"
    " HIGH ENTRY) ==="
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


def step1_weekly_bullish_choch_3lr(
    df_w, target_dt, left=WK_SWING_LEFT, right=WK_SWING_RIGHT
):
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

  prev_swing_high = pivot_highs[-2][1]
  last_swing_idx, last_swing_high = pivot_highs[-1]

  if last_swing_high > prev_swing_high * 1.02:
    return False, None, None

  for w_i in range(last_swing_idx + 1, len(past_w)):
    if w_closes[w_i] > last_swing_high:
      return True, round(last_swing_high, 2), w_dates[w_i]

  return False, None, None


def is_master_candle(highs, lows, idx, lookback=MC_LOOKBACK):
  if idx < lookback:
    return False
  prior_h = highs[idx - lookback : idx]
  prior_l = lows[idx - lookback : idx]
  if len(prior_h) < lookback or len(prior_l) < lookback:
    return False

  mc_h = float(highs[idx])
  mc_l = float(lows[idx])
  return (mc_h > float(np.max(prior_h))) and (mc_l < float(np.min(prior_l)))


def simulate_mc_trade(highs, lows, dates, mc_idx, mc_high, mc_low, rr=RR_RATIO):
  """
    Keeps Master Candle valid as long as low > mc_low.
    If low <= mc_low before mc_high breaks -> invalidated (no trade).
    When high >= mc_high -> enter at exact `mc_high`, SL at `mc_low`, TP at 1:2 RR.
    """
  n = len(highs)
  limit_idx = min(n, mc_idx + 1 + MAX_WAIT_BARS)
  entry_idx = None

  for j in range(mc_idx + 1, limit_idx):
    j_low = float(lows[j])
    j_high = float(highs[j])

    # Master candle low broken -> setup invalid
    if j_low <= mc_low:
      return None

    # Master candle high broken while low still intact -> enter at exact mc_high
    if j_high >= mc_high:
      entry_idx = j
      break

  if entry_idx is None:
    return None

  entry_price = round(mc_high, 2)
  sl_price = round(mc_low, 2)
  risk_pts = entry_price - sl_price
  if risk_pts <= 0:
    return None

  # Cap extreme wide stop risk at 8% so single outlier doesn't distort % stats
  if (risk_pts / entry_price) > 0.08:
    sl_price = round(entry_price * 0.92, 2)
    risk_pts = entry_price - sl_price

  tp_price = round(entry_price + (rr * risk_pts), 2)
  entry_dt = dates[entry_idx].strftime("%Y-%m-%d")

  for k in range(entry_idx + 1, n):
    if float(lows[k]) <= sl_price:
      pnl = round(((sl_price - entry_price) / entry_price) * 100.0, 2)
      return entry_dt, dates[k].strftime("%Y-%m-%d"), entry_price, sl_price, tp_price, "LOSS", pnl, k

    if float(highs[k]) >= tp_price:
      pnl = round(((tp_price - entry_price) / entry_price) * 100.0, 2)
      return entry_dt, dates[k].strftime("%Y-%m-%d"), entry_price, sl_price, tp_price, "WIN", pnl, k

  return None


def backtest_master_candle_after_choch(symbol):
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

    min_bars = MC_LOOKBACK + MAX_WAIT_BARS + 5
    if len(df_d) < min_bars or len(df_w) < (WK_SWING_LEFT + WK_SWING_RIGHT + 3):
      return rows

    df_d["Turnover"] = df_d["Close"] * df_d["Volume"]
    df_d["Avg_Turnover_20D"] = df_d["Turnover"].rolling(window=20).mean()

    highs = df_d["High"].values.astype(float)
    lows = df_d["Low"].values.astype(float)
    avg_to = df_d["Avg_Turnover_20D"].values.astype(float)
    dates = df_d.index

    last_exit_idx = -1
    m = MC_LOOKBACK
    while m < len(df_d) - 2:
      if m <= last_exit_idx:
        m += 1
        continue

      d_avg_to = float(avg_to[m])
      if np.isnan(d_avg_to) or d_avg_to < MIN_TURNOVER:
        m += 1
        continue

      choch_ok, choch_lvl, choch_wk_dt = step1_weekly_bullish_choch_3lr(
          df_w, dates[m]
      )
      if not choch_ok or dates[m] < choch_wk_dt:
        m += 1
        continue

      if not is_master_candle(highs, lows, m, MC_LOOKBACK):
        m += 1
        continue

      mc_high = float(highs[m])
      mc_low = float(lows[m])
      mc_dt = dates[m].strftime("%Y-%m-%d")

      outcome = simulate_mc_trade(highs, lows, dates, m, mc_high, mc_low)
      if outcome is not None:
        entry_dt, exit_dt, e_px, s_px, t_px, res, pnl, ex_idx = outcome
        last_exit_idx = ex_idx
        rows.append([
            sym_clean,
            entry_dt[:4],
            choch_lvl,
            choch_wk_dt.strftime("%Y-%m-%d"),
            mc_dt,
            round(mc_high, 2),
            round(mc_low, 2),
            entry_dt,
            exit_dt,
            e_px,
            s_px,
            t_px,
            res,
            pnl,
        ])
        m = ex_idx + 1
      else:
        m += 1

    return rows
  except Exception:
    return []


# -------------------------------------------------------------
# 2. RUN BACKTEST, PRINT SUMMARY & SAVE TO GOOGLE SHEET
# -------------------------------------------------------------
all_rows = []
for sym in STOCKS:
  all_rows.extend(backtest_master_candle_after_choch(sym))

if all_rows:
  cols = [
      "Symbol",
      "Year",
      "Wk_CHoCH_Lvl",
      "Wk_Break_Date",
      "MC_Date",
      "MC_High",
      "MC_Low",
      "Entry_Date",
      "Exit_Date",
      "Entry_Price",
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
  print(" WK CHoCH (3L/3R) -> MASTER CANDLE (LOW INTACT -> HIGH ENTRY)")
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
        "WK CHoCH (3L/3R) -> MASTER CANDLE (LOW INTACT -> HIGH ENTRY) |"
        f" {datetime.now(IST).strftime('%d-%b-%Y')}"
    ])
    ws.append_row(cols)
    ws.append_rows(all_rows, value_input_option="USER_ENTERED")
    print(f"✅ Saved backtest log to '{TAB_NAME}'!")
  except Exception as e:
    print(f"❌ Sheet update error: {e}")
else:
  print("⚠️ Koi trade nahi mili.")
    
