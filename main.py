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
MAX_EMA_DIST_PCT = 0.030  # Within 3.0% of 20-EMA during consolidation
WK_SWING_LEFT = 3
WK_SWING_RIGHT = 3
MIN_TURNOVER = 40_000_000  # ₹4 Cr minimum 20D avg turnover

TAB_1 = "CHOCH_EMA20_CONS_10D_INTACT"
TAB_2 = "CHOCH_10GT20_CONS_10D_INTACT"
TAB_3 = "CHOCH_CONS_10D_INTACT_EMA10_CURVE"

print(
    "=== CTD_SNIPER LIVE SCANNER: 3 SHEETS (10D HIGH INTACT + EMA10 CURVE +"
    " HYPERLINK) ==="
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


def tv_hyperlink_formula(sym_clean: str) -> str:
  url = f"https://in.tradingview.com/chart/?symbol=NSE%3A{sym_clean}"
  return f'=HYPERLINK("{url}", "TV Chart")'


def get_confirmed_weekly_choch_3lr(
    df_w, as_of_dt, left=WK_SWING_LEFT, right=WK_SWING_RIGHT
):
  if df_w is None or df_w.empty:
    return False, None, None

  w_sub = df_w[df_w.index <= as_of_dt].copy()
  if len(w_sub) < 2:
    return False, None, None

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


def is_ema20_consolidating_latest(
    closes, ema20s, lookback=CONS_LOOKBACK, max_dist=MAX_EMA_DIST_PCT
):
  n = len(closes)
  start_idx = max(0, n - lookback)
  if start_idx >= n:
    return False

  for j in range(start_idx, n):
    e20_j = float(ema20s[j])
    c_j = float(closes[j])
    if np.isnan(e20_j) or e20_j <= 0:
      return False
    if abs(c_j - e20_j) / e20_j > max_dist:
      return False
  return True


def is_ema10_curving_toward_ema20(ema10s, ema20s):
  """
    Checks that 10-EMA is curving toward 20-EMA (and NOT falling away from it):
    - If 10-EMA is below 20-EMA: 10-EMA must be turning/moving up (ema10[-1] >= ema10[-2]
      and ema10[-1] > ema10[-3] or rising toward 20-EMA).
    - If 10-EMA is already above 20-EMA: 10-EMA must not be curving downward away
      (ema10[-1] >= ema10[-2] * 0.998).
    """
  if len(ema10s) < 3 or len(ema20s) < 3:
    return False

  e10_now, e10_prev1, e10_prev2 = (
      float(ema10s[-1]),
      float(ema10s[-2]),
      float(ema10s[-3]),
  )
  e20_now = float(ema20s[-1])

  if any(np.isnan(x) for x in (e10_now, e10_prev1, e10_prev2, e20_now)):
    return False

  # 10-EMA is below 20-EMA -> must curve upward toward 20-EMA
  if e10_now < e20_now:
    return (e10_now > e10_prev1) and (e10_prev1 >= e10_prev2 * 0.995)

  # 10-EMA is at/above 20-EMA -> must not curve downward away
  return e10_now >= e10_prev1 * 0.998


def scan_stock_live(symbol):
  r1, r2, r3 = None, None, None

  try:
    sym_clean = clean_symbol(symbol)
    ticker = f"{sym_clean}.NS"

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
      return r1, r2, r3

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

    min_bars = SLOW_EMA + LOOKBACK_10D + CONS_LOOKBACK + 3
    if len(df_d) < min_bars or len(df_w) < (WK_SWING_LEFT + WK_SWING_RIGHT + 3):
      return r1, r2, r3

    df_d["EMA_10"] = df_d["Close"].ewm(span=FAST_EMA, adjust=False).mean()
    df_d["EMA_20"] = df_d["Close"].ewm(span=SLOW_EMA, adjust=False).mean()
    df_d["Turnover"] = df_d["Close"] * df_d["Volume"]
    df_d["Avg_Turnover_20D"] = df_d["Turnover"].rolling(window=20).mean()

    highs = df_d["High"].values.astype(float)
    lows = df_d["Low"].values.astype(float)
    closes = df_d["Close"].values.astype(float)
    ema10s = df_d["EMA_10"].values.astype(float)
    ema20s = df_d["EMA_20"].values.astype(float)
    avg_to = df_d["Avg_Turnover_20D"].values.astype(float)
    dates = df_d.index

    latest_dt = dates[-1]
    latest_close = float(closes[-1])
    latest_high = float(highs[-1])
    e10_now = float(ema10s[-1])
    e20_now = float(ema20s[-1])
    avg_to_now = float(avg_to[-1])

    if np.isnan(avg_to_now) or avg_to_now < MIN_TURNOVER:
      return r1, r2, r3
    if np.isnan(e10_now) or np.isnan(e20_now) or e20_now <= 0:
      return r1, r2, r3

    # 1. Confirmed Weekly Bullish CHoCH (3L/3R)
    choch_ok, choch_lvl, choch_wk_dt = get_confirmed_weekly_choch_3lr(
        df_w, latest_dt
    )
    if not choch_ok:
      return r1, r2, r3

    # 2. 20-EMA consolidation over latest `CONS_LOOKBACK` sessions
    if not is_ema20_consolidating_latest(closes, ema20s):
      return r1, r2, r3

    # 3. 10-Day High Intact (prior 10 sessions high not yet broken by latest high)
    prev_10d_highs = highs[-(LOOKBACK_10D + 1) : -1]
    if len(prev_10d_highs) < LOOKBACK_10D:
      return r1, r2, r3

    entry_10d_high = round(float(np.max(prev_10d_highs)), 2)
    if latest_high >= entry_10d_high:
      return r1, r2, r3

    recent_low = float(np.min(lows[-LOOKBACK_10D:]))
    sl_price = round(min(float(lows[-1]), recent_low, entry_10d_high * 0.985), 2)
    if sl_price >= entry_10d_high:
      sl_price = round(entry_10d_high * 0.98, 2)

    gap_pct = round(((entry_10d_high - latest_close) / latest_close) * 100.0, 2)
    ema10_slope = round(e10_now - float(ema10s[-2]), 2)
    link_cell = tv_hyperlink_formula(sym_clean)

    common_row = [
        sym_clean,
        entry_10d_high,
        round(latest_close, 2),
        gap_pct,
        sl_price,
        choch_lvl,
        choch_wk_dt.strftime("%Y-%m-%d"),
        round(e10_now, 2),
        round(e20_now, 2),
        ema10_slope,
        round(avg_to_now / 10_000_000, 2),
        latest_dt.strftime("%Y-%m-%d"),
        link_cell,
    ]

    # Sheet 1: CHoCH + 20-EMA consolidate + 10D high intact
    r1 = common_row

    # Sheet 2: CHoCH + 10-EMA > 20-EMA + 20-EMA consolidate + 10D high intact
    if e10_now > e20_now:
      r2 = common_row

    # Sheet 3: CHoCH + 20-EMA consolidate + 10D high intact + 10-EMA curving toward 20-EMA
    if is_ema10_curving_toward_ema20(ema10s, ema20s):
      r3 = common_row

    return r1, r2, r3
  except Exception:
    return r1, r2, r3


def write_sheet_with_links(spreadsheet, tab_name, banner, headers, rows):
  try:
    titles = [ws.title for ws in spreadsheet.worksheets()]
    if tab_name in titles:
      ws = spreadsheet.worksheet(tab_name)
    else:
      ws = spreadsheet.add_worksheet(
          tab_name, max(500, len(rows) + 25), max(14, len(headers) + 2)
      )
    ws.clear()
    ws.append_row([
        f"{banner} | Updated: {datetime.now(IST).strftime('%d-%b-%Y %H:%M IST')}"
    ])
    ws.append_row(headers)
    if rows:
      ws.append_rows(rows, value_input_option="USER_ENTERED")
    print(f"✅ Updated '{tab_name}' ({len(rows)} rows).")
  except Exception as e:
    print(f"❌ Error updating '{tab_name}': {e}")


# -------------------------------------------------------------
# 2. RUN SCAN & UPDATE ALL 3 SHEETS
# -------------------------------------------------------------
s1_rows, s2_rows, s3_rows = [], [], []

for sym in STOCKS:
  row1, row2, row3 = scan_stock_live(sym)
  if row1:
    s1_rows.append(row1)
  if row2:
    s2_rows.append(row2)
  if row3:
    s3_rows.append(row3)

# Sort closest to 10D high breakout first
s1_rows.sort(key=lambda x: x[3])
s2_rows.sort(key=lambda x: x[3])
s3_rows.sort(key=lambda x: x[3])

headers = [
    "Symbol",
    "Entry (10D High)",
    "Latest Close",
    "Gap To Entry %",
    "SL Price",
    "Weekly CHoCH Level",
    "Weekly Break Date",
    "EMA 10",
    "EMA 20",
    "EMA 10 Slope",
    "20D Avg TO (₹ Cr)",
    "As Of Date",
    "Chart",
]

write_sheet_with_links(
    sh,
    TAB_1,
    "1) WK CHoCH + 20EMA CONS + 10D HIGH INTACT",
    headers,
    s1_rows,
)

write_sheet_with_links(
    sh,
    TAB_2,
    "2) WK CHoCH + 10EMA > 20EMA + 20EMA CONS + 10D HIGH INTACT",
    headers,
    s2_rows,
)

write_sheet_with_links(
    sh,
    TAB_3,
    "3) WK CHoCH + 20EMA CONS + 10D HIGH INTACT + 10EMA CURVING TO 20EMA",
    headers,
    s3_rows,
)
