from datetime import datetime, timedelta
import io
import json
import os
import time
import gspread
import numpy as np
import pandas as pd
import pytz
import requests
import yfinance as yf

IST = pytz.timezone("Asia/Kolkata")
LOOKBACK_20D = 20
MIN_TURNOVER = 40_000_000        # ₹4 Cr minimum 20D avg turnover
MAX_RISK_PCT = 0.12              # Max 12% risk cap from entry to SL
FIXED_TARGET_PCT = 4.0           # Primary target % from backtest
MAX_CHASE_ABOVE_SH = 0.015       # Max 1.5% above sh_price for immediate GTT readiness
MAX_BELOW_SH_WATCH = 0.05        # Watch if within 5% below sh_price and above SL

VOL_LOOKBACK = 10                # Volume > last 10 trading days max volume
MAX_ABOVE_SH_PCT = 0.06          # Exclude stocks that ran away into an extended uptrend
MAX_BELOW_SH_PCT = 0.15          # Allow pullback/retest below SH as long as post-SH low & structure hold
PIVOT_LR_WEEKLY = 3              # 3L + 3R on direct 1wk candles
RECENT_VOL_BO_DAYS = 21          # Keep active >10D max vol setups within 21 trading days
DELIV_SESSIONS_COUNT = 3         # Last 3 trading days delivery % from NSE bhavcopy
PROGRESS_EVERY = 25

SHEET_NAME = "CTD_Sniper"
WATCHLIST_TAB = "Watchlist"
READY_TAB = "Ready For Tomorrow"
CHOCH_VOL_TAB = "WK_3L3R_CHOCH_10D_VOL"

NSE_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Referer": "https://www.nseindia.com/",
    "Accept": "*/*",
}

print(
    "=== CTD_SNIPER MERGED LIVE RUNNER + 3D NSE BHAVCOPY DELIVERY % ===",
    flush=True,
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


def make_tv_hyperlink(sym_clean: str) -> str:
  url = f"https://in.tradingview.com/chart/?symbol=NSE:{sym_clean}"
  return f'=HYPERLINK("{url}", "{sym_clean} Chart")'


def normalize_ohlcv(df: pd.DataFrame, require_volume: bool = True) -> pd.DataFrame:
  if df is None or df.empty:
    return pd.DataFrame()
  if isinstance(df.columns, pd.MultiIndex):
    df.columns = df.columns.get_level_values(0)
  req_cols = ["Open", "High", "Low", "Close"] + (["Volume"] if require_volume else [])
  df = df.dropna(subset=req_cols).copy()
  if df.index.tz is not None:
    df.index = df.index.tz_localize(None)
  return df


try:
  gc = gspread.service_account_from_dict(json.loads(os.environ["GSHEET_KEY"]))
  sh = gc.open(SHEET_NAME)
  raw = sh.worksheet(WATCHLIST_TAB).col_values(1)
  STOCKS = list(
      dict.fromkeys([s.strip().upper() for s in raw if is_equity_stock(s)])
  )
  print(f"✅ Loaded {len(STOCKS)} equity stocks.", flush=True)
except Exception as e:
  print(f"❌ Google Sheet Connection Error: {e}", flush=True)
  STOCKS = []


def get_confirmed_weekly_swing_high(
    df_w: pd.DataFrame,
    pullback_break_mode: str = "close",
    require_ll_lh: bool = True,
):
  """
  Finds the latest confirmed Weekly Swing High on direct 1wk data without look-ahead:
  1. Prior downtrend context (`LL` + `LH`) on weekly candles.
  2. Candidate weekly swing high `h_idx`.
  3. Last selling candle (`Close < Open`) around `h_idx`; pullback is valid ONLY
     when a subsequent candle breaks `lows[last_sell_idx]`.
  """
  if df_w is None or df_w.empty or len(df_w) < 6:
    return None, None, None, None, None

  opens = df_w["Open"].values.astype(float)
  highs = df_w["High"].values.astype(float)
  lows = df_w["Low"].values.astype(float)
  closes = df_w["Close"].values.astype(float)
  dates = df_w.index

  local_highs = []
  local_lows = []
  for j in range(1, len(df_w) - 1):
    if highs[j] > highs[j - 1] and highs[j] >= highs[j + 1]:
      local_highs.append((j, float(highs[j])))
    if lows[j] < lows[j - 1] and lows[j] <= lows[j + 1]:
      local_lows.append((j, float(lows[j])))

  confirmed_result = (None, None, None, None, None)

  for h_idx in range(2, len(df_w) - 1):
    sh_price = float(highs[h_idx])
    if not (sh_price > highs[h_idx - 1] and sh_price >= highs[h_idx + 1]):
      continue

    if require_ll_lh:
      prior_hs = [val for (idx_h, val) in local_highs if idx_h < h_idx]
      prior_ls = [val for (idx_l, val) in local_lows if idx_l < h_idx]
      if len(prior_hs) < 2 or len(prior_ls) < 2:
        continue
      has_lh = prior_hs[-1] < prior_hs[-2]
      has_ll = prior_ls[-1] < prior_ls[-2]
      if not (has_lh and has_ll):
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
    for p in range(h_idx + 1, len(df_w)):
      broke_sell_low = (
          (float(closes[p]) < sell_low)
          if pullback_break_mode == "close"
          else (float(lows[p]) < sell_low)
      )
      if broke_sell_low:
        conf_idx = p
        break

    if conf_idx is not None:
      confirmed_result = (
          round(sh_price, 2),
          h_idx,
          conf_idx,
          dates[h_idx],
          dates[conf_idx],
      )

  return confirmed_result


def scan_ready_for_tomorrow(
    sym_clean: str, df_d: pd.DataFrame, df_w: pd.DataFrame, avg_to: float
):
  """Logic 1: Weekly LL/LH -> Sell Low Break -> SH Entry & Structural SL."""
  if len(df_w) < 8 or len(df_d) < LOOKBACK_20D + 2:
    return None

  sh_price, h_idx, conf_idx, sh_dt, conf_dt = get_confirmed_weekly_swing_high(
      df_w
  )
  if sh_price is None or conf_idx is None:
    return None

  w_lows = df_w["Low"].values.astype(float)
  w_closes = df_w["Close"].values.astype(float)
  last_w_idx = len(df_w) - 1

  if last_w_idx <= conf_idx:
    return None

  crossed_now_or_recently = (
      float(w_closes[last_w_idx]) > sh_price
      or (
          last_w_idx >= 1
          and float(w_closes[last_w_idx - 1]) <= sh_price
          and float(w_closes[last_w_idx]) > sh_price
      )
  )
  if not crossed_now_or_recently:
    return None

  cmp_price = round(float(df_d["Close"].iloc[-1]), 2)
  entry_price = round(float(sh_price), 2)

  sl_ref_low = float(np.min(w_lows[conf_idx : last_w_idx + 1]))
  sl_price = round(min(sl_ref_low, float(w_lows[last_w_idx])) * 0.995, 2)
  if sl_price >= entry_price:
    sl_price = round(entry_price * 0.95, 2)

  if cmp_price <= sl_price:
    return None

  risk_pct = ((entry_price - sl_price) / entry_price) * 100.0
  if risk_pct <= 0 or (risk_pct / 100.0) > MAX_RISK_PCT:
    return None

  if entry_price <= cmp_price <= entry_price * (1.0 + MAX_CHASE_ABOVE_SH):
    status = "READY_GTT_NOW"
  elif entry_price * (1.0 - MAX_BELOW_SH_WATCH) <= cmp_price < entry_price:
    status = "WATCH_SH_CROSS"
  else:
    return None

  tp_4pct = round(entry_price * (1.0 + (FIXED_TARGET_PCT / 100.0)), 2)
  avg_to_cr = round(avg_to / 10_000_000.0, 2)

  return {
      "symbol": sym_clean,
      "sort_key": (0 if status == "READY_GTT_NOW" else 1, round(risk_pct, 2)),
      "row_prefix": [
          sym_clean,
          status,
          cmp_price,
          entry_price,
          sl_price,
          tp_4pct,
          round(risk_pct, 2),
          sh_dt.strftime("%Y-%m-%d"),
          conf_dt.strftime("%Y-%m-%d"),
          avg_to_cr,
      ],
      "tv_cell": make_tv_hyperlink(sym_clean),
  }


def scan_weekly_3l3r_choch_10d_vol(
    sym_clean: str,
    df_d: pd.DataFrame,
    df_w: pd.DataFrame,
    highs: np.ndarray,
    lows: np.ndarray,
    closes: np.ndarray,
    vols: np.ndarray,
    dates: pd.DatetimeIndex,
    avg_to: float,
):
  """
  Logic 2: Direct 1wk 3L+3R Downtrend Swing High CHoCH + >10D Max Volume.
  - Finds a weekly swing high (`wk_sh_price`) in a downtrend (`LL` + `LH`).
  - Checks that `CHoCH` occurred (`High >= wk_sh_price`, touch or close) after confirmation.
  - Excludes stocks that ran away into an extended uptrend (`cmp_price > wk_sh_price * (1 + MAX_ABOVE_SH_PCT)`).
  - Ensures the low formed after `wk_sh_price` (`post_sh_low`) was NOT broken downward (`no bearish BoS`).
  """
  n_d = len(df_d)
  n_w = len(df_w)
  lr = PIVOT_LR_WEEKLY
  if n_d < 60 or n_w < (lr * 2 + 4):
    return None

  w_highs = df_w["High"].values.astype(float)
  w_lows = df_w["Low"].values.astype(float)
  w_dates = df_w.index

  wk_sh_list = []
  wk_sl_list = []

  for i in range(lr, n_w - lr):
    if w_highs[i] > np.max(w_highs[i - lr : i]) and w_highs[i] >= np.max(
        w_highs[i + 1 : i + lr + 1]
    ):
      wk_sh_list.append((i, i + lr, float(w_highs[i])))
    if w_lows[i] < np.min(w_lows[i - lr : i]) and w_lows[i] <= np.min(
        w_lows[i + 1 : i + lr + 1]
    ):
      wk_sl_list.append((i, i + lr, float(w_lows[i])))

  dt_wk_sh_candidates = []
  for h_idx, h_conf_idx, sh_price in wk_sh_list:
    prior_hs = [val for (idx_h, _, val) in wk_sh_list if idx_h < h_idx]
    prior_ls = [val for (idx_l, _, val) in wk_sl_list if idx_l < h_idx]
    if len(prior_hs) < 2 or len(prior_ls) < 2:
      continue
    if not (prior_hs[-1] < prior_hs[-2] and prior_ls[-1] < prior_ls[-2]):
      continue

    subsequent_ls = [
        (idx_l, val) for (idx_l, _, val) in wk_sl_list if idx_l > h_idx
    ]
    if not subsequent_ls:
      continue
    if subsequent_ls[-1][1] >= prior_ls[-1]:
      continue

    dt_wk_sh_candidates.append((h_idx, h_conf_idx, sh_price))

  if not dt_wk_sh_candidates:
    return None

  h_idx, h_conf_idx, wk_sh_price = dt_wk_sh_candidates[-1]
  wk_sh_dt = w_dates[h_idx]

  newer_dt_after = [cand for cand in dt_wk_sh_candidates if cand[0] > h_idx]
  if newer_dt_after:
    return None

  conf_w_dt = w_dates[h_conf_idx]
  search_d_start = int(np.searchsorted(dates, conf_w_dt, side="right"))
  if search_d_start < 0 or search_d_start >= n_d:
    return None

  choch_d_idx = None
  for d_i in range(search_d_start, n_d):
    if highs[d_i] >= wk_sh_price:
      choch_d_idx = d_i
      break

  if choch_d_idx is None:
    return None

  post_sh_d_start = int(np.searchsorted(dates, wk_sh_dt, side="right"))
  if post_sh_d_start < n_d - 1:
    post_sh_low = float(np.min(lows[post_sh_d_start:-1]))
    if float(np.min(lows[post_sh_d_start:])) < post_sh_low or closes[-1] < post_sh_low:
      return None

  if h_idx + 1 < n_w:
    prior_wk_lows = w_lows[h_idx + 1 : n_w]
    if len(prior_wk_lows) >= 2:
      earlier_min_low = float(np.min(prior_wk_lows[:-1]))
      if float(np.min(prior_wk_lows)) < earlier_min_low:
        return None

  cmp_price = round(float(closes[-1]), 2)
  if cmp_price > wk_sh_price * (1.0 + MAX_ABOVE_SH_PCT):
    return None
  if cmp_price < wk_sh_price * (1.0 - MAX_BELOW_SH_PCT):
    return None

  vol_10d_bo_idx = None
  search_vol_start = max(choch_d_idx, VOL_LOOKBACK)
  for b in range(n_d - 1, search_vol_start - 1, -1):
    max_10d_vol = float(np.max(vols[b - VOL_LOOKBACK : b]))
    if vols[b] > max_10d_vol and vols[b] > 0:
      vol_10d_bo_idx = b
      break

  if vol_10d_bo_idx is None:
    return None

  days_since_vol_bo = (n_d - 1) - vol_10d_bo_idx
  if days_since_vol_bo > RECENT_VOL_BO_DAYS:
    return None

  choch_age_td = (n_d - 1) - choch_d_idx
  max_10d_prev = float(np.max(vols[vol_10d_bo_idx - VOL_LOOKBACK : vol_10d_bo_idx]))
  vol_multiple = round(float(vols[vol_10d_bo_idx]) / max(1.0, max_10d_prev), 2)
  bo_candle_high = round(float(highs[vol_10d_bo_idx]), 2)
  avg_to_cr = round(avg_to / 10_000_000.0, 2)

  status = (
      "TODAY_10D_VOL_BO"
      if days_since_vol_bo == 0
      else f"CHOCH_{choch_age_td}TD_VOL_{days_since_vol_bo}TDA"
  )

  return {
      "symbol": sym_clean,
      "sort_key": (dates[vol_10d_bo_idx], vol_multiple),
      "row_prefix": [
          sym_clean,
          status,
          cmp_price,
          round(wk_sh_price, 2),
          wk_sh_dt.strftime("%Y-%m-%d"),
          dates[choch_d_idx].strftime("%Y-%m-%d"),
          dates[vol_10d_bo_idx].strftime("%Y-%m-%d"),
          vol_multiple,
          bo_candle_high,
          avg_to_cr,
      ],
      "tv_cell": make_tv_hyperlink(sym_clean),
  }


def scan_symbol_merged(symbol: str):
  try:
    sym_clean = clean_symbol(symbol)
    ticker = f"{sym_clean}.NS"

    df_d_raw = yf.download(
        ticker,
        period="6mo",
        interval="1d",
        auto_adjust=False,
        progress=False,
        threads=False,
        timeout=15,
    )
    df_w_raw = yf.download(
        ticker,
        period="3y",
        interval="1wk",
        auto_adjust=False,
        progress=False,
        threads=False,
        timeout=15,
    )

    df_d = normalize_ohlcv(df_d_raw, require_volume=True)
    df_w = normalize_ohlcv(df_w_raw, require_volume=False)

    if df_d.empty or df_w.empty or len(df_d) < LOOKBACK_20D + 2:
      return None, None

    df_d["Turnover"] = df_d["Close"] * df_d["Volume"]
    avg_to = float(df_d["Turnover"].tail(LOOKBACK_20D).mean())
    if np.isnan(avg_to) or avg_to < MIN_TURNOVER:
      return None, None

    highs = df_d["High"].values.astype(float)
    lows = df_d["Low"].values.astype(float)
    closes = df_d["Close"].values.astype(float)
    vols = df_d["Volume"].values.astype(float)
    dates = df_d.index

    row_ready = scan_ready_for_tomorrow(sym_clean, df_d, df_w, avg_to)
    row_choch_vol = scan_weekly_3l3r_choch_10d_vol(
        sym_clean, df_d, df_w, highs, lows, closes, vols, dates, avg_to
    )
    return row_ready, row_choch_vol
  except Exception:
    return None, None


# -------------------------------------------------------------
# 2. NSE BHAVCOPY 3-DAY DELIVERY % FETCHER FOR MATCHED STOCKS
# -------------------------------------------------------------
def fetch_3d_delivery_map(target_symbols: set[str], sessions_needed: int = 3) -> dict[str, str]:
  """
  Downloads recent daily NSE full bhavcopies (`sec_bhavdata_full_DDMMYYYY.csv`)
  and returns {SYMBOL: "D-2% | D-1% | D%"} for the latest `sessions_needed` trading days.
  """
  if not target_symbols:
    return {}

  session = requests.Session()
  session.headers.update(NSE_HEADERS)

  now_ist = datetime.now(IST)
  collected_sessions = []  # list of (trade_date_str, {sym: deliv_pct_str})
  seen_trade_dates = set()

  for day_offset in range(0, 14):
    dt = now_ist - timedelta(days=day_offset)
    if dt.weekday() >= 5:  # Skip Saturday/Sunday
      continue

    ddmmyyyy = dt.strftime("%d%m%Y")
    url = f"https://nsearchives.nseindia.com/products/content/sec_bhavdata_full_{ddmmyyyy}.csv"

    try:
      resp = session.get(url, timeout=12)
      if resp.status_code != 200 or not resp.text:
        continue

      df_bc = pd.read_csv(io.StringIO(resp.text), dtype=str)
      df_bc.columns = [c.strip() for c in df_bc.columns]
      if not {"SYMBOL", "SERIES", "DELIV_PER"}.issubset(df_bc.columns):
        continue

      df_bc["SYMBOL"] = df_bc["SYMBOL"].fillna("").str.strip().str.upper()
      df_bc["SERIES"] = df_bc["SERIES"].fillna("").str.strip().str.upper()
      df_bc["DELIV_PER"] = df_bc["DELIV_PER"].fillna("").str.strip()

      trade_date_val = ""
      if "DATE1" in df_bc.columns:
        non_empty_dates = df_bc["DATE1"].fillna("").str.strip()
        non_empty_dates = non_empty_dates[non_empty_dates != ""]
        if not non_empty_dates.empty:
          trade_date_val = non_empty_dates.iloc[0]

      dedup_key = trade_date_val if trade_date_val else ddmmyyyy
      if dedup_key in seen_trade_dates:
        continue
      seen_trade_dates.add(dedup_key)

      sub = df_bc[
          (df_bc["SERIES"] == "EQ") & (df_bc["SYMBOL"].isin(target_symbols))
      ]
      if sub.empty:
        continue

      day_map = {}
      for _, r in sub.iterrows():
        sym = r["SYMBOL"]
        val_str = r["DELIV_PER"]
        try:
          num_val = float(val_str)
          day_map[sym] = f"{num_val:.1f}%"
        except ValueError:
          day_map[sym] = "NA"

      collected_sessions.append((dedup_key, day_map))
      if len(collected_sessions) >= sessions_needed:
        break

    except Exception:
      continue
    finally:
      time.sleep(0.25)

  if not collected_sessions:
    return {sym: "NA" for sym in target_symbols}

  # Reverse so order is chronological: oldest of the 3 -> latest trading day
  collected_sessions.reverse()

  result = {}
  for sym in target_symbols:
    vals = [d_map.get(sym, "NA") for (_, d_map) in collected_sessions]
    result[sym] = " | ".join(vals)

  return result


# -------------------------------------------------------------
# 3. RUN MERGED SCANNER, ATTACH 3D DELIVERY % & UPDATE SHEETS
# -------------------------------------------------------------
ready_items = []
choch_vol_items = []
t0 = time.time()
total_stocks = len(STOCKS)

for i, sym in enumerate(STOCKS, start=1):
  r1, r2 = scan_symbol_merged(sym)
  if r1 is not None:
    ready_items.append(r1)
  if r2 is not None:
    choch_vol_items.append(r2)

  if i % PROGRESS_EVERY == 0 or i == total_stocks:
    elapsed = round(time.time() - t0, 1)
    print(
        f"⏳ Progress: {i}/{total_stocks} stocks | Ready: {len(ready_items)}"
        f" | CHoCH+10DVol: {len(choch_vol_items)} | Elapsed: {elapsed}s",
        flush=True,
    )

matched_symbols = {item["symbol"] for item in ready_items} | {
    item["symbol"] for item in choch_vol_items
}
print(
    f"📥 Fetching {DELIV_SESSIONS_COUNT}D NSE Bhavcopy delivery % for"
    f" {len(matched_symbols)} matched stocks...",
    flush=True,
)
deliv_3d_map = fetch_3d_delivery_map(
    matched_symbols, sessions_needed=DELIV_SESSIONS_COUNT
)

if ready_items:
  ready_items.sort(key=lambda x: x["sort_key"])
if choch_vol_items:
  choch_vol_items.sort(key=lambda x: x["sort_key"], reverse=True)

ready_rows = [
    item["row_prefix"]
    + [deliv_3d_map.get(item["symbol"], "NA"), item["tv_cell"]]
    for item in ready_items
]
choch_vol_rows = [
    item["row_prefix"]
    + [deliv_3d_map.get(item["symbol"], "NA"), item["tv_cell"]]
    for item in choch_vol_items
]

cols_ready = [
    "Symbol",
    "Status",
    "CMP",
    "Entry_Price",
    "SL_Price",
    "Target_4Pct",
    "Risk_%",
    "Swing_High_Date",
    "Pullback_Conf_Date",
    "Avg_Turnover_Cr",
    "Deliv_%_3D",
    "TradingView",
]

cols_choch = [
    "Symbol",
    "Status",
    "CMP",
    "Wk_3L3R_CHoCH_SH",
    "Wk_SH_Date",
    "CHoCH_Cross_Date",
    "10D_MaxVol_Date",
    "Vol_vs_10DMax_X",
    "Vol_BO_Candle_High",
    "Avg_Turnover_Cr",
    "Deliv_%_3D",
    "TradingView",
]


def write_tab(ws, title_banner: str, headers: list, rows: list):
  ws.clear()
  payload = [[title_banner], headers] + rows
  ws.update(range_name="A1", values=payload, value_input_option="USER_ENTERED")


try:
  titles = [x.title for x in sh.worksheets()]

  ws_ready = (
      sh.worksheet(READY_TAB)
      if READY_TAB in titles
      else sh.add_worksheet(READY_TAB, max(1000, len(ready_rows) + 20), len(cols_ready))
  )
  write_tab(
      ws_ready,
      f"READY FOR TOMORROW | WEEKLY LL/LH -> SH ENTRY & SL | "
      f"{datetime.now(IST).strftime('%d-%b-%Y %I:%M %p IST')}",
      cols_ready,
      ready_rows,
  )
  print(f"✅ Updated '{READY_TAB}' ({len(ready_rows)} rows)!", flush=True)

  ws_choch = (
      sh.worksheet(CHOCH_VOL_TAB)
      if CHOCH_VOL_TAB in titles
      else sh.add_worksheet(
          CHOCH_VOL_TAB, max(1000, len(choch_vol_rows) + 20), len(cols_choch)
      )
  )
  write_tab(
      ws_choch,
      f"WEEKLY 3L+3R DOWNTREND CHoCH + >10
