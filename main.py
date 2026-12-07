from datetime import datetime
import json
import os
import gspread
import numpy as np
import pandas as pd
import pytz
import yfinance as yf

IST = pytz.timezone("Asia/Kolkata")
FAST_EMA = 10
SLOW_EMA = 20
LOOKBACK_10D = 10
CONS_LOOKBACK = 5
CROSS_LOOKBACK = 3
MAX_EMA_DIST_PCT = 0.030  # Within 3.0% of 20-EMA during consolidation
WK_SWING_LEFT = 3
WK_SWING_RIGHT = 3
MIN_TURNOVER = 40_000_000  # ₹4 Cr minimum 20D avg turnover
RECENT_SPIKE_DAYS = 5  # Only keep volume spikes from the last 5 trading days
RR_RATIO = 2.0

TAB_1 = "WK_CHOCH3_STOCKS"
TAB_2 = "CHOCH_10GT20_CONS_VOL10D"
TAB_3 = "CHOCH_CONS_10CROSS20_VOL10D"

print("=== CTD_SNIPER LIVE SCANNER (3 SHEETS: CHOCH | 10>20 CONS VOL | 10 CROSS CONS VOL) ===")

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


def get_confirmed_weekly_choch_3lr(
    df_w, as_of_dt, left=WK_SWING_LEFT, right=WK_SWING_RIGHT
):
  """
    Uses closed weekly candles up to `as_of_dt` (dropping a partially formed
    current week if its end date hasn't passed) to detect a Bullish CHoCH
    using 3 left & 3 right confirmed swing highs.
    """
  if df_w is None or df_w.empty:
    return False, None, None

  w_sub = df_w[df_w.index <= as_of_dt].copy()
  if len(w_sub) < 2:
    return False, None, None

  # If the last weekly bar started within the last 6 days, treat it as still forming
  last_wk_start = w_sub.index[-1]
  if (as_of_dt - last_wk_start).days < 6:
    w_sub = w_sub.iloc[:-1]

  min_w_bars = left + right + 3
  if len(w_sub) < min_w_bars:
    return False, None, None

  w_highs = w_sub["High"].values.astype(float)
  w_closes = w_sub["Close"].values.astype(float)
  w_dates = w_sub.index

  pivot_highs = []
  end_idx = len(w_sub) - right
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

  for w_i in range(last_swing_idx + 1, len(w_sub)):
    if w_closes[w_i] > last_swing_high:
      return True, round(last_swing_high, 2), w_dates[w_i]

  return False, None, None


def is_ema20_consolidating(
    closes,
    ema20s,
    k,
    slow_ema=SLOW_EMA,
    cons_lookback=CONS_LOOKBACK,
    max_dist=MAX_EMA_DIST_PCT,
):
  cons_start = max(slow_ema, k - cons_lookback)
  if cons_start >= k:
    return False

  for j in range(cons_start, k):
    e20_j = float(ema20s[j])
    c_j = float(closes[j])
    if np.isnan(e20_j) or e20_j <= 0:
      return False
    if abs(c_j - e20_j) / e20_j > max_dist:
      return False
  return True


def is_ema10_crossing_ema20(ema10s, ema20s, k, lookback=CROSS_LOOKBACK):
  if k < 1:
    return False
  curr_10 = float(ema10s[k])
  curr_20 = float(ema20s[k])
  if np.isnan(curr_10) or np.isnan(curr_20) or curr_10 <= curr_20:
    return False

  start_idx = max(0, k - lookback)
  for j in range(start_idx, k):
    e10_j = float(ema10s[j])
    e20_j = float(ema20s[j])
    if not np.isnan(e10_j) and not np.isnan(e20_j) and e10_j <= e20_j:
      return True
  return False


def compute_trade_levels(highs, lows, k, lookback_10d=LOOKBACK_10D, rr=RR_RATIO):
  prev_10d_highs = highs[k - lookback_10d : k]
  entry_price = round(float(np.max(prev_10d_highs)), 2)

  d_low = float(lows[k])
  recent_low = float(np.min(lows[k - lookback_10d : k + 1]))
  sl_price = round(min(d_low, recent_low, entry_price * 0.985), 2)
  if sl_price >= entry_price:
    sl_price = round(entry_price * 0.98, 2)

  risk_pts = max(0.01, entry_price - sl_price)
  tp_price = round(entry_price + (rr * risk_pts), 2)
  return entry_price, sl_price, tp_price


def scan_live_stock(symbol):
  tab1_item = None
  tab2_items = []
  tab3_items = []

  try:
    sym_clean = clean_symbol(symbol)
    ticker = f"{sym_clean}.NS"

    # Fetch 2 years of daily & weekly data (enough for 3L/3R weekly pivots + 20-EMA + 10D lookback)
    df_d = yf.download(
        ticker,
        period="2y",
        interval="1d",
        auto_adjust=False,
        progress=False,
        threads=False,
    )
    df_w = yf.download(
        ticker,
        period="2y",
        interval="1wk",
        auto_adjust=False,
        progress=False,
        threads=False,
    )

    if df_d is None or df_d.empty or df_w is None or df_w.empty:
      return tab1_item, tab2_items, tab3_items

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

    min_bars = SLOW_EMA + LOOKBACK_10D + CONS_LOOKBACK + 2
    if len(df_d) < min_bars or len(df_w) < (WK_SWING_LEFT + WK_SWING_RIGHT + 3):
      return tab1_item, tab2_items, tab3_items

    df_d["EMA_10"] = df_d["Close"].ewm(span=FAST_EMA, adjust=False).mean()
    df_d["EMA_20"] = df_d["Close"].ewm(span=SLOW_EMA, adjust=False).mean()
    df_d["Turnover"] = df_d["Close"] * df_d["Volume"]
    df_d["Avg_Turnover_20D"] = df_d["Turnover"].rolling(window=20).mean()

    highs = df_d["High"].values
    lows = df_d["Low"].values
    closes = df_d["Close"].values
    vols = df_d["Volume"].values
    ema10s = df_d["EMA_10"].values
    ema20s = df_d["EMA_20"].values
    avg_to = df_d["Avg_Turnover_20D"].values
    dates = df_d.index

    latest_dt = dates[-1]
    latest_close = round(float(closes[-1]), 2)
    latest_avg_to = float(avg_to[-1]) if not np.isnan(avg_to[-1]) else 0.0

    # Tab 1: Active confirmed Weekly Bullish CHoCH (3L/3R)
    choch_ok, choch_lvl, choch_wk_dt = get_confirmed_weekly_choch_3lr(
        df_w, latest_dt
    )
    if not choch_ok or latest_avg_to < MIN_TURNOVER:
      return tab1_item, tab2_items, tab3_items

    tv_link = f"https://www.tradingview.com/chart/?symbol=NSE:{sym_clean}"

    tab1_item = [
        sym_clean,
        choch_lvl,
        choch_wk_dt.strftime("%Y-%m-%d"),
        latest_close,
        round(float(ema10s[-1]), 2),
        round(float(ema20s[-1]), 2),
        round(latest_avg_to / 10_000_000, 2),  # Turnover in ₹ Cr
        latest_dt.strftime("%Y-%m-%d"),
        tv_link,
    ]

    # Check recent sessions (last RECENT_SPIKE_DAYS bars) for volume > 10D max
    scan_start = max(SLOW_EMA + LOOKBACK_10D, len(df_d) - RECENT_SPIKE_DAYS)
    for k in range(scan_start, len(df_d)):
      if dates[k] < choch_wk_dt:
        continue

      d_avg_to = float(avg_to[k])
      d_ema10 = float(ema10s[k])
      d_ema20 = float(ema20s[k])
      if np.isnan(d_avg_to) or d_avg_to < MIN_TURNOVER:
        continue
      if np.isnan(d_ema10) or np.isnan(d_ema20) or d_ema20 <= 0:
        continue

      prev_10d_vols = vols[k - LOOKBACK_10D : k]
      if len(prev_10d_vols) < LOOKBACK_10D:
        continue

      max_vol_10d = float(np.max(prev_10d_vols))
      d_vol = float(vols[k])
      if d_vol <= max_vol_10d:
        continue

      if not is_ema20_consolidating(closes, ema20s, k):
        continue

      entry_price, sl_price, tp_price = compute_trade_levels(highs, lows, k)
      vol_spike_date = dates[k].strftime("%Y-%m-%d")
      vol_mult = round(d_vol / max_vol_10d, 2) if max_vol_10d > 0 else 0.0

      base_row = [
          sym_clean,
          vol_spike_date,
          entry_price,
          sl_price,
          tp_price,
          choch_lvl,
          round(d_ema10, 2),
          round(d_ema20, 2),
          vol_mult,
          round(float(closes[k]), 2),
          tv_link,
      ]

      # Tab 2: CHoCH + 10-EMA > 20-EMA + 20-EMA consolidate + vol > 10D max
      if d_ema10 > d_ema20:
        tab2_items.append(base_row)

      # Tab 3: CHoCH + 20-EMA consolidate + 10-EMA cross 20-EMA + vol > 10D max
      if is_ema10_crossing_ema20(ema10s, ema20s, k):
        tab3_items.append(base_row)

    return tab1_item, tab2_items, tab3_items
  except Exception:
    return tab1_item, tab2_items, tab3_items


def write_live_tab(spreadsheet, tab_name, banner, headers, rows):
  try:
    titles = [ws.title for ws in spreadsheet.worksheets()]
    if tab_name in titles:
      ws = spreadsheet.worksheet(tab_name)
    else:
      ws = spreadsheet.add_worksheet(
          tab_name, max(500, len(rows) + 25), max(12, len(headers) + 2)
      )
    ws.clear()
    ws.append_row([
        f"{banner} | Updated: {datetime.now(IST).strftime('%d-%b-%Y %H:%M IST')}"
    ])
    ws.append_row(headers)
    if rows:
      ws.append_rows(rows, value_input_option="USER_ENTERED")
    print(f"✅ Live tab '{tab_name}' updated ({len(rows)} rows).")
  except Exception as e:
    print(f"❌ Error updating '{tab_name}': {e}")


# -------------------------------------------------------------
# 2. RUN LIVE SCAN & UPDATE ALL 3 SHEETS
# -------------------------------------------------------------
rows_tab1 = []
rows_tab2 = []
rows_tab3 = []

for sym in STOCKS:
  r1, r2, r3 = scan_live_stock(sym)
  if r1:
    rows_tab1.append(r1)
  rows_tab2.extend(r2)
  rows_tab3.extend(r3)

write_live_tab(
    sh,
    TAB_1,
    "LIVE 1) CONFIRMED WEEKLY BULLISH CHoCH (3L/3R) STOCKS",
    [
        "Symbol",
        "Weekly CHoCH Level",
        "Weekly Break Date",
        "Latest Close",
        "EMA 10",
        "EMA 20",
        "20D Avg TO (₹ Cr)",
        "As Of Date",
        "Chart Link",
    ],
    rows_tab1,
)

write_live_tab(
    sh,
    TAB_2,
    "LIVE 2) WK CHoCH + 10EMA > 20EMA + 20EMA CONS + VOL > 10D MAX",
    [
        "Symbol",
        "Vol Spike Date",
        "Entry Price",
        "SL Price",
        "TP Price (1:2)",
        "Weekly CHoCH Level",
        "EMA 10",
        "EMA 20",
        "Vol vs 10D Max",
        "Close Price",
        "Chart Link",
    ],
    rows_tab2,
)

write_live_tab(
    sh,
    TAB_3,
    "LIVE 3) WK CHoCH + 20EMA CONS + 10EMA CROSS 20EMA + VOL > 10D MAX",
    [
        "Symbol",
        "Vol Spike Date",
        "Entry Price",
        "SL Price",
        "TP Price (1:2)",
        "Weekly CHoCH Level",
        "EMA 10",
        "EMA 20",
        "Vol vs 10D Max",
        "Close Price",
        "Chart Link",
    ],
    rows_tab3,
)
