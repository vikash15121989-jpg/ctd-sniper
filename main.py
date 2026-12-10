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
VOL_10D_LOOKBACK = 10
VOL_RECENCY_BARS = 5       # Kitne recent daily bars ke andar 10D max vol spike valid maana jayega
MAX_RISK_PCT = 0.12
MIN_TURNOVER = 40_000_000  # ₹4 Cr minimum 20D avg turnover
FIXED_TARGET_PCT = 4.0     # 4% milestone lock target
TRAIL_START_PCT = 4.0
TRAIL_LOCK_OFFSET = 2.0

LEFT_BARS = 3
RIGHT_BARS = 3

TAB_1_CHOCH = "CHoCH_Done"
TAB_2_VOL = "Vol_10D_Break"
TAB_3_READY = "Ready_For_Tomorrow"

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


def extract_3l3r_pivots(highs: np.ndarray, lows: np.ndarray, up_to_idx: int):
  """Extracts strict 3L + 3R swing highs and lows already confirmed by `up_to_idx`."""
  pivots = []
  max_pivot_idx = up_to_idx - RIGHT_BARS
  if max_pivot_idx < LEFT_BARS:
    return pivots

  for p in range(LEFT_BARS, max_pivot_idx + 1):
    left_h = highs[p - LEFT_BARS : p]
    right_h = highs[p + 1 : p + RIGHT_BARS + 1]
    if highs[p] > np.max(left_h) and highs[p] > np.max(right_h):
      pivots.append((p, p + RIGHT_BARS, "H", float(highs[p])))

    left_l = lows[p - LEFT_BARS : p]
    right_l = lows[p + 1 : p + RIGHT_BARS + 1]
    if lows[p] < np.min(left_l) and lows[p] < np.min(right_l):
      pivots.append((p, p + RIGHT_BARS, "L", float(lows[p])))

  pivots.sort(key=lambda x: x[0])
  return pivots


def get_confirmed_3l3r_weekly_setup(df_w: pd.DataFrame):
  """
    Finds latest confirmed 3L+3R Weekly Swing High setup:
    1. Confirmed 3L+3R Swing High `h_idx` (`h_idx + 3 <= last_w_idx`).
    2. Prior confirmed 3L+3R highs & lows show LL + LH context.
    3. Last selling candle (`Close < Open`) around `h_idx` had its Low broken
       by a subsequent confirmed candle (`conf_idx`).
    """
  if df_w is None or df_w.empty:
    return None

  n_p = len(df_w)
  if n_p < LEFT_BARS + RIGHT_BARS + 4:
    return None

  opens = df_w["Open"].values.astype(float)
  highs = df_w["High"].values.astype(float)
  lows = df_w["Low"].values.astype(float)
  closes = df_w["Close"].values.astype(float)
  dates = df_w.index

  pivots = extract_3l3r_pivots(highs, lows, n_p - 1)
  sh_pivots = [x for x in pivots if x[2] == "H"]
  sl_pivots = [x for x in pivots if x[2] == "L"]

  confirmed_setup = None

  for pos_h, (h_idx, h_conf_idx, _, sh_price) in enumerate(sh_pivots):
    prior_hs = [x[3] for x in sh_pivots[:pos_h] if x[1] <= h_conf_idx]
    prior_ls = [x[3] for x in sl_pivots if x[1] <= h_conf_idx and x[0] < h_idx]
    if len(prior_hs) < 2 or len(prior_ls) < 2:
      continue

    if not (prior_hs[-1] < prior_hs[-2] and prior_ls[-1] < prior_ls[-2]):
      continue

    last_sell_idx = None
    for s in range(h_idx, max(-1, h_idx - 5), -1):
      if closes[s] < opens[s]:
        last_sell_idx = s
        break
    if last_sell_idx is None:
      continue

    sell_low = float(lows[last_sell_idx])

    conf_idx = None
    for p in range(h_idx + 1, n_p):
      if float(closes[p]) < sell_low:
        conf_idx = max(h_conf_idx, p)
        break

    if conf_idx is not None and conf_idx <= n_p - 1:
      sl_ref_low = float(np.min(lows[conf_idx : n_p]))
      confirmed_setup = {
          "sh_price": round(sh_price, 2),
          "sh_date": dates[h_idx].strftime("%Y-%m-%d"),
          "conf_date": dates[conf_idx].strftime("%Y-%m-%d"),
          "conf_dt_obj": dates[conf_idx],
          "sell_low": round(sell_low, 2),
          "sl_ref_low": sl_ref_low,
      }

  return confirmed_setup


def scan_symbol_3tabs(symbol: str):
  row_choch = None
  row_vol = None
  row_ready = None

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
    df_w = yf.download(
        ticker,
        period="3y",
        interval="1wk",
        auto_adjust=False,
        progress=False,
        threads=False,
    )

    if df_d is None or df_d.empty or df_w is None or df_w.empty:
      return None, None, None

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

    if (
        len(df_w) < LEFT_BARS + RIGHT_BARS + 6
        or len(df_d) < max(LOOKBACK_20D, VOL_10D_LOOKBACK) + 5
    ):
      return None, None, None

    df_d["Turnover"] = df_d["Close"] * df_d["Volume"]
    df_d["Avg_Turnover_20D"] = df_d["Turnover"].rolling(window=LOOKBACK_20D).mean()
    avg_to = float(df_d["Avg_Turnover_20D"].iloc[-1])
    if np.isnan(avg_to) or avg_to < MIN_TURNOVER:
      return None, None, None

    avg_to_cr = round(avg_to / 10_000_000.0, 2)
    last_close = round(float(df_d["Close"].iloc[-1]), 2)

    # --- STEP 1: 3L+3R Weekly CHoCH / Pullback Confirmed ---
    setup = get_confirmed_3l3r_weekly_setup(df_w)
    if setup is None:
      return None, None, None

    sh_price = setup["sh_price"]
    sh_date = setup["sh_date"]
    conf_date = setup["conf_date"]
    sell_low = setup["sell_low"]
    sl_ref_low = setup["sl_ref_low"]

    # Skip if price has already broken far above SH (no longer pending CHoCH/GTT)
    # Still list in Sheet 1 if within reasonable range or pending breakout
    dist_to_sh_pct = round(((sh_price - last_close) / last_close) * 100.0, 2)

    row_choch = [
        sym_clean,
        sh_date,
        conf_date,
        sell_low,
        sh_price,
        last_close,
        dist_to_sh_pct,
        avg_to_cr,
        "3L3R_CHOCH_DONE",
    ]

    # --- STEP 2: Volume > 10-Day Max Volume (after pullback confirmation) ---
    d_vols = df_d["Volume"].values.astype(float)
    d_dates = df_d.index
    n_d = len(df_d)

    vol_break_date = None
    vol_ratio = 0.0
    vol_val = 0
    max10_val = 0

    scan_start_d = max(VOL_10D_LOOKBACK, n_d - VOL_RECENCY_BARS)
    for idx in range(scan_start_d, n_d):
      if d_dates[idx] < setup["conf_dt_obj"]:
        continue
      prev_10_v = d_vols[idx - VOL_10D_LOOKBACK : idx]
      if len(prev_10_v) == VOL_10D_LOOKBACK and not np.any(np.isnan(prev_10_v)):
        m10 = float(np.max(prev_10_v))
        cur_v = float(d_vols[idx])
        if m10 > 0 and cur_v > m10:
          ratio = round(cur_v / m10, 2)
          if ratio >= vol_ratio:
            vol_ratio = ratio
            vol_break_date = d_dates[idx].strftime("%Y-%m-%d")
            vol_val = int(cur_v)
            max10_val = int(m10)

    if vol_break_date is None:
      return row_choch, None, None

    row_vol = [
        sym_clean,
        conf_date,
        sh_price,
        last_close,
        vol_break_date,
        vol_val,
        max10_val,
        vol_ratio,
        avg_to_cr,
        "10D_MAX_VOL_BROKEN",
    ]

    # --- STEP 3: Ready For Tomorrow (Entry_Price > Last_Close for GTT + SL/Risk check) ---
    entry_price = sh_price
    if not (entry_price > last_close):
      return row_choch, row_vol, None

    init_sl = round(sl_ref_low * 0.995, 2)
    if init_sl >= entry_price:
      init_sl = round(entry_price * 0.95, 2)

    risk_pct = ((entry_price - init_sl) / entry_price) * 100.0
    if risk_pct <= 0 or (risk_pct / 100.0) > MAX_RISK_PCT:
      return row_choch, row_vol, None

    target_4pct_price = round(
        entry_price * (1.0 + (FIXED_TARGET_PCT / 100.0)), 2
    )
    trail_sl_at_4pct = round(
        entry_price * (1.0 + ((TRAIL_START_PCT - TRAIL_LOCK_OFFSET) / 100.0)),
        2,
    )

    row_ready = [
        sym_clean,
        sh_date,
        conf_date,
        vol_break_date,
        vol_ratio,
        last_close,
        entry_price,
        dist_to_sh_pct,
        init_sl,
        round(risk_pct, 2),
        target_4pct_price,
        trail_sl_at_4pct,
        avg_to_cr,
        "GTT_READY_TOMORROW",
    ]

    return row_choch, row_vol, row_ready
  except Exception:
    return None, None, None


choch_list = []
vol_list = []
ready_list = []

for sym in STOCKS:
  r1, r2, r3 = scan_symbol_3tabs(sym)
  if r1:
    choch_list.append(r1)
  if r2:
    vol_list.append(r2)
  if r3:
    ready_list.append(r3)

# Sort Ready_For_Tomorrow by closest to GTT trigger (`Upside_To_Entry_%` ascending)
ready_list.sort(key=lambda x: x[7])

print(
    f"\n✅ 1) {TAB_1_CHOCH}: {len(choch_list)} | 2) {TAB_2_VOL}: {len(vol_list)}"
    f" | 3) {TAB_3_READY}: {len(ready_list)}"
)

now_str = datetime.now(IST).strftime("%d-%b-%Y %H:%M IST")

try:
  titles = [x.title for x in sh.worksheets()]

  # 1st Sheet: CHoCH_Done
  ws1 = (
      sh.worksheet(TAB_1_CHOCH)
      if TAB_1_CHOCH in titles
      else sh.add_worksheet(TAB_1_CHOCH, max(2500, len(choch_list) + 20), 10)
  )
  ws1.clear()
  ws1.append_row(
      [f"SHEET 1: 3L+3R WEEKLY CHOCH / PULLBACK DONE | Updated: {now_str}"]
  )
  ws1.append_row([
      "Symbol",
      "Swing_High_Date",
      "Pullback_Conf_Date",
      "Sell_Candle_Low",
      "Conf_Wk_Swing_High",
      "Last_Close",
      "Upside_To_SH_%",
      "Avg_Turnover_20D_Cr",
      "Status",
  ])
  if choch_list:
    ws1.append_rows(choch_list, value_input_option="USER_ENTERED")

  # 2nd Sheet: Vol_10D_Break
  ws2 = (
      sh.worksheet(TAB_2_VOL)
      if TAB_2_VOL in titles
      else sh.add_worksheet(TAB_2_VOL, max(2500, len(vol_list) + 20), 11)
  )
  ws2.clear()
  ws2.append_row([
      "SHEET 2: CHOCH DONE + VOLUME > 10D MAX VOLUME | Updated:"
      f" {now_str}"
  ])
  ws2.append_row([
      "Symbol",
      "Pullback_Conf_Date",
      "Conf_Wk_Swing_High",
      "Last_Close",
      "Vol_Break_Date",
      "Break_Volume",
      "Prev_10D_Max_Vol",
      "Vol_Ratio_x",
      "Avg_Turnover_20D_Cr",
      "Status",
  ])
  if vol_list:
    ws2.append_rows(vol_list, value_input_option="USER_ENTERED")

  # 3rd Sheet: Ready_For_Tomorrow
  ws3 = (
      sh.worksheet(TAB_3_READY)
      if TAB_3_READY in titles
      else sh.add_worksheet(TAB_3_READY, max(2500, len(ready_list) + 20), 15)
  )
  ws3.clear()
  ws3.append_row([
      "SHEET 3: READY FOR TOMORROW (GTT ENTRY > LAST CLOSE) | Updated:"
      f" {now_str}"
  ])
  ws3.append_row([
      "Symbol",
      "Swing_High_Date",
      "Pullback_Conf_Date",
      "Vol_Break_Date",
      "Vol_Ratio_x",
      "Last_Close",
      "Entry_Price_GTT",
      "Upside_To_Entry_%",
      "Initial_SL",
      "Risk_%",
      "Target_4Pct_Price",
      "Trail_SL_At_4Pct",
      "Avg_Turnover_20D_Cr",
      "Status",
  ])
  if ready_list:
    ws3.append_rows(ready_list, value_input_option="USER_ENTERED")

  print(
      f"✅ Successfully updated '{TAB_1_CHOCH}', '{TAB_2_VOL}', and"
      f" '{TAB_3_READY}'!"
  )
except Exception as e:
  print(f"❌ Sheet update error: {e}")
    
