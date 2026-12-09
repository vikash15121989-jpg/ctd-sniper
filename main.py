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
EMA_LEN = 20
CONS_BARS = 5
CONS_MAX_RANGE_PCT = 0.12
VOL_10D_LOOKBACK = 10
MAX_RISK_PCT = 0.10
MIN_TURNOVER = 40_000_000    # ₹4 Cr minimum 20D avg turnover
FIXED_TARGET_PCT = 4.0
TRAIL_START_PCT = 4.0
TRAIL_STEP_PCT = 2.0
TRAIL_LOCK_OFFSET = 2.0
CHOCH_FRESH_WINDOW = 20      # Max days since CHoCH to still be considered active/ready

TAB_CHOCH = "CHoCH_Done"
TAB_READY = "Ready_For_Tomorrow"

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


def find_latest_choch_idx(
    opens: np.ndarray,
    highs: np.ndarray,
    lows: np.ndarray,
    closes: np.ndarray,
    min_idx: int = 8,
    search_back: int = 90,
):
  """
    Finds the most recent confirmed bullish CHoCH index up to len(closes) - 1:
    1. Prior LH + LL structure.
    2. Last buying candle (Close > Open) leading into LH had its low broken on drop to LL.
    3. Body close above LH (`closes[idx] > lh_price` and `closes[idx - 1] <= lh_price`).
    """
  n = len(closes)
  start_scan = max(min_idx, n - search_back)

  for idx in range(n - 1, start_scan - 1, -1):
    sub_start = max(2, idx - 45)
    swing_highs = []
    swing_lows = []
    for p in range(sub_start, idx - 1):
      if highs[p] > highs[p - 1] and highs[p] >= highs[p + 1]:
        swing_highs.append((p, float(highs[p])))
      if lows[p] < lows[p - 1] and lows[p] <= lows[p + 1]:
        swing_lows.append((p, float(lows[p])))

    if len(swing_highs) < 2 or len(swing_lows) < 2:
      continue

    prev_sh_idx, prev_sh = swing_highs[-2]
    lh_idx, lh_price = swing_highs[-1]

    prev_sl_idx, prev_sl = swing_lows[-2]
    ll_idx, ll_price = swing_lows[-1]

    if not (lh_price < prev_sh and ll_price < prev_sl and ll_idx > lh_idx):
      continue

    last_buy_idx = None
    for b in range(lh_idx, max(-1, lh_idx - 5), -1):
      if closes[b] > opens[b]:
        last_buy_idx = b
        break
    if last_buy_idx is None:
      continue

    buy_low = float(lows[last_buy_idx])
    if not any(float(lows[r]) < buy_low for r in range(lh_idx + 1, ll_idx + 1)):
      continue

    if (
        float(closes[idx - 1]) <= lh_price
        and float(closes[idx]) > lh_price
        and float(closes[idx]) > float(opens[idx])
    ):
      return idx, round(lh_price, 2), round(ll_price, 2)

  return None, None, None


def evaluate_symbol(symbol: str):
  choch_row = None
  ready_row = None
  try:
    sym_clean = clean_symbol(symbol)
    ticker = f"{sym_clean}.NS"

    df_d = yf.download(
        ticker,
        period="1y",
        interval="1d",
        auto_adjust=False,
        progress=False,
        threads=False,
    )
    if df_d is None or df_d.empty:
      return None, None

    if isinstance(df_d.columns, pd.MultiIndex):
      df_d.columns = df_d.columns.get_level_values(0)

    df_d.dropna(subset=["Open", "High", "Low", "Close", "Volume"], inplace=True)
    if df_d.index.tz is not None:
      df_d.index = df_d.index.tz_localize(None)

    min_len = max(LOOKBACK_20D, EMA_LEN, VOL_10D_LOOKBACK) + CONS_BARS + 10
    if len(df_d) < min_len:
      return None, None

    df_d["Turnover"] = df_d["Close"] * df_d["Volume"]
    df_d["Avg_Turnover_20D"] = df_d["Turnover"].rolling(window=LOOKBACK_20D).mean()
    df_d["EMA_20"] = df_d["Close"].ewm(span=EMA_LEN, adjust=False).mean()

    avg_to = float(df_d["Avg_Turnover_20D"].iloc[-1])
    if np.isnan(avg_to) or avg_to < MIN_TURNOVER:
      return None, None

    opens = df_d["Open"].values.astype(float)
    highs = df_d["High"].values.astype(float)
    lows = df_d["Low"].values.astype(float)
    closes = df_d["Close"].values.astype(float)
    vols = df_d["Volume"].values.astype(float)
    ema20 = df_d["EMA_20"].values.astype(float)
    dates = df_d.index

    last_idx = len(df_d) - 1
    last_close = round(float(closes[last_idx]), 2)
    avg_to_cr = round(avg_to / 10_000_000.0, 2)

    choch_idx, choch_lvl, ll_lvl = find_latest_choch_idx(
        opens, highs, lows, closes
    )
    if choch_idx is None:
      return None, None

    bars_since_choch = last_idx - choch_idx
    choch_date_str = dates[choch_idx].strftime("%Y-%m-%d")
    choch_status = (
        "FRESH_CHOCH"
        if bars_since_choch <= CHOCH_FRESH_WINDOW
        else "OLDER_CHOCH"
    )

    choch_row = [
        sym_clean,
        choch_date_str,
        bars_since_choch,
        choch_lvl,
        ll_lvl,
        last_close,
        avg_to_cr,
        choch_status,
    ]

    # Check if ready for tomorrow: active CHoCH window + pullback/consolidation
    # + 10D volume spike + Entry_Price > Last_Close (for GTT order)
    if bars_since_choch > CHOCH_FRESH_WINDOW:
      return choch_row, None

    c_start = max(choch_idx + 1, last_idx - CONS_BARS + 1)
    if last_idx - c_start + 1 < 3:
      return choch_row, None

    seg_highs = highs[c_start : last_idx + 1]
    seg_lows = lows[c_start : last_idx + 1]
    seg_closes = closes[c_start : last_idx + 1]
    seg_ema = ema20[c_start : last_idx + 1]

    box_h = float(np.max(seg_highs))
    box_l = float(np.min(seg_lows))
    if box_l <= 0 or ((box_h - box_l) / box_l) > CONS_MAX_RANGE_PCT:
      return choch_row, None

    # Price near or holding above 20 EMA during consolidation/pullback
    near_or_above_ema = np.all(
        (seg_closes >= seg_ema * 0.96)
        & (np.abs(seg_closes - seg_ema) / np.maximum(1e-6, seg_ema) <= 0.06)
    )
    if not near_or_above_ema:
      return choch_row, None

    # 10-day max volume condition on recent bars
    vol_spike_found = False
    vol_ratio = 0.0
    for s in range(max(VOL_10D_LOOKBACK, c_start), last_idx + 1):
      prev_10_v = vols[s - VOL_10D_LOOKBACK : s]
      if len(prev_10_v) == VOL_10D_LOOKBACK and not np.any(np.isnan(prev_10_v)):
        m10_v = float(np.max(prev_10_v))
        if m10_v > 0 and float(vols[s]) > m10_v:
          vol_spike_found = True
          vol_ratio = max(vol_ratio, round(float(vols[s]) / m10_v, 2))

    if not vol_spike_found:
      return choch_row, None

    # Entry level above recent consolidation / 10-day high; must be > Last_Close for GTT
    prev_10_h = highs[max(0, last_idx - VOL_10D_LOOKBACK + 1) : last_idx + 1]
    entry_price = round(max(box_h, float(np.max(prev_10_h))), 2)
    if not (entry_price > last_close):
      return choch_row, None

    init_sl = round(min(box_l, float(ema20[last_idx])) * 0.995, 2)
    if init_sl >= entry_price:
      init_sl = round(entry_price * 0.95, 2)

    risk_pct = ((entry_price - init_sl) / entry_price) * 100.0
    if risk_pct <= 0 or (risk_pct / 100.0) > MAX_RISK_PCT:
      return choch_row, None

    upside_to_entry_pct = round(
        ((entry_price - last_close) / last_close) * 100.0, 2
    )
    target_4pct_price = round(
        entry_price * (1.0 + (FIXED_TARGET_PCT / 100.0)), 2
    )
    trail_sl_at_4pct = round(
        entry_price * (1.0 + ((TRAIL_START_PCT - TRAIL_LOCK_OFFSET) / 100.0)),
        2,
    )

    ready_row = [
        sym_clean,
        choch_date_str,
        choch_lvl,
        last_close,
        entry_price,
        upside_to_entry_pct,
        init_sl,
        round(risk_pct, 2),
        target_4pct_price,
        trail_sl_at_4pct,
        vol_ratio,
        avg_to_cr,
        "GTT_READY_TOMORROW",
    ]
    return choch_row, ready_row
  except Exception:
    return None, None


choch_rows = []
ready_rows = []

for sym in STOCKS:
  c_row, r_row = evaluate_symbol(sym)
  if c_row:
    choch_rows.append(c_row)
  if r_row:
    ready_rows.append(r_row)

print(
    f"\n✅ CHoCH_Done count: {len(choch_rows)} | Ready_For_Tomorrow count:"
    f" {len(ready_rows)}"
)

now_str = datetime.now(IST).strftime("%d-%b-%Y %H:%M IST")

try:
  titles = [x.title for x in sh.worksheets()]

  # 1. Update CHoCH_Done tab
  ws_c = (
      sh.worksheet(TAB_CHOCH)
      if TAB_CHOCH in titles
      else sh.add_worksheet(TAB_CHOCH, max(2000, len(choch_rows) + 20), 10)
  )
  ws_c.clear()
  ws_c.append_row([f"CHOCH CONFIRMED STOCKS | Updated: {now_str}"])
  ws_c.append_row([
      "Symbol",
      "CHoCH_Date",
      "Days_Ago",
      "CHoCH_Level",
      "Prior_LL",
      "Last_Close",
      "Avg_Turnover_20D_Cr",
      "Status",
  ])
  if choch_rows:
    ws_c.append_rows(choch_rows, value_input_option="USER_ENTERED")

  # 2. Update Ready_For_Tomorrow tab
  ws_r = (
      sh.worksheet(TAB_READY)
      if TAB_READY in titles
      else sh.add_worksheet(TAB_READY, max(2000, len(ready_rows) + 20), 14)
  )
  ws_r.clear()
  ws_r.append_row(
      [f"READY FOR TOMORROW (GTT: ENTRY > LAST CLOSE) | Updated: {now_str}"]
  )
  ws_r.append_row([
      "Symbol",
      "CHoCH_Date",
      "CHoCH_Level",
      "Last_Close",
      "Entry_Price_GTT",
      "Upside_To_Entry_%",
      "Initial_SL",
      "Risk_%",
      "Target_4Pct_Price",
      "Trail_SL_At_4Pct",
      "Vol_vs_10DMax",
      "Avg_Turnover_20D_Cr",
      "Status",
  ])
  if ready_rows:
    ws_r.append_rows(ready_rows, value_input_option="USER_ENTERED")

  print(f"✅ Updated both '{TAB_CHOCH}' and '{TAB_READY}' sheets!")
except Exception as e:
  print(f"❌ Sheet update error: {e}")
