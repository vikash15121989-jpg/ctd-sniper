from __future__ import annotations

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
VOL_LOOKBACK = 10                # Volume > last 10 trading days max volume
PIVOT_LR_WEEKLY = 3              # 3L + 3R on direct 1wk candles
PAUSE_DAYS_MIN = 1               # Minimum 1 day after BO without breaking BO high
PAUSE_DAYS_MAX = 2               # Up to 2 days after BO without breaking BO high
MAX_DAYS_SINCE_BO = 10           # Keep recent active setups within 10 trading days of BO
MAX_ABOVE_BO_HIGH_PCT = 0.05     # Exclude setups that ran >5% above BO high
DELIV_SESSIONS_COUNT = 3         # Last 3 trading days delivery % from NSE bhavcopy
PROGRESS_EVERY = 25

SHEET_NAME = "CTD_Sniper"
WATCHLIST_TAB = "Watchlist"
OUTPUT_TAB = "WK_3L3R_10DVOL_PAUSE"

NSE_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Referer": "https://www.nseindia.com/",
    "Accept": "*/*",
}

print("CTD_SNIPER MERGED LIVE RUNNER + 3D NSE BHAVCOPY DELIVERY %", flush=True)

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
  print("Loaded equity stocks:", len(STOCKS), flush=True)
except Exception as e:
  print("Google Sheet Connection Error:", e, flush=True)
  STOCKS = []


# -------------------------------------------------------------
# NEW SCAN LOGIC: WEEKLY 3L+3R SWING + >10D MAX VOL + 1-2D PAUSE
# -------------------------------------------------------------
def find_weekly_3l3r_swing_highs(df_w: pd.DataFrame) -> list[dict]:
  highs = df_w["High"].values.astype(float)
  dates = df_w.index
  lr = PIVOT_LR_WEEKLY
  pivots = []

  for i in range(lr, len(df_w) - lr):
    left_max = float(np.max(highs[i - lr : i]))
    right_max = float(np.max(highs[i + 1 : i + lr + 1]))
    if highs[i] > left_max and highs[i] >= right_max:
      pivots.append({
          "sh_price": float(highs[i]),
          "sh_date": dates[i],
          "conf_date": dates[i + lr],
      })
  return pivots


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

    if df_d.empty or df_w.empty or len(df_d) < 40 or len(df_w) < (PIVOT_LR_WEEKLY * 2 + 3):
      return None

    df_d["Turnover"] = df_d["Close"] * df_d["Volume"]
    avg_to = float(df_d["Turnover"].tail(LOOKBACK_20D).mean())
    if np.isnan(avg_to) or avg_to < MIN_TURNOVER:
      return None

    pivots = find_weekly_3l3r_swing_highs(df_w)
    if not pivots:
      return None

    highs = df_d["High"].values.astype(float)
    lows = df_d["Low"].values.astype(float)
    closes = df_d["Close"].values.astype(float)
    vols = df_d["Volume"].values.astype(float)
    dates = df_d.index
    n_d = len(df_d)

    for p in reversed(pivots):
      sh_price = p["sh_price"]
      start_idx = max(int(np.searchsorted(dates, p["conf_date"], side="right")), VOL_LOOKBACK)
      min_bo_idx = max(start_idx, (n_d - 1) - MAX_DAYS_SINCE_BO)
      max_bo_idx = (n_d - 1) - PAUSE_DAYS_MIN

      for bo_idx in range(max_bo_idx, min_bo_idx - 1, -1):
        prev_10d_max_vol = float(np.max(vols[bo_idx - VOL_LOOKBACK : bo_idx]))
        if prev_10d_max_vol <= 0:
          continue

        if not (highs[bo_idx] > sh_price and vols[bo_idx] > prev_10d_max_vol):
          continue

        bo_high = float(highs[bo_idx])
        days_after_bo = (n_d - 1) - bo_idx
        check_pause_days = min(PAUSE_DAYS_MAX, days_after_bo)
        if check_pause_days < PAUSE_DAYS_MIN:
          continue

        if any(highs[bo_idx + k] > bo_high for k in range(1, check_pause_days + 1)):
          continue

        cmp_price = round(float(closes[-1]), 2)
        if cmp_price > bo_high * (1.0 + MAX_ABOVE_BO_HIGH_PCT):
          continue

        subsequent_max_high = float(np.max(highs[bo_idx + 1 :]))
        if subsequent_max_high <= bo_high:
          status = f"PAUSE_{days_after_bo}D_ENTRY_AT_BO_HIGH"
          priority = 0
        else:
          status = f"TRIGGERED_AFTER_{check_pause_days}D_PAUSE"
          priority = 1

        vol_multiple = round(float(vols[bo_idx]) / prev_10d_max_vol, 2)
        entry_price = round(bo_high, 2)
        ref_sl_low = round(float(np.min(lows[bo_idx:])) * 0.995, 2)
        avg_to_cr = round(avg_to / 10_000_000.0, 2)

        return {
            "symbol": sym_clean,
            "sort_key": (priority, -bo_idx, -vol_multiple),
            "row_prefix": [
                sym_clean,
                status,
                cmp_price,
                entry_price,
                ref_sl_low,
                round(sh_price, 2),
                p["sh_date"].strftime("%Y-%m-%d"),
                dates[bo_idx].strftime("%Y-%m-%d"),
                days_after_bo,
                vol_multiple,
                avg_to_cr,
            ],
            "tv_cell": make_tv_hyperlink(sym_clean),
        }

    return None
  except Exception:
    return None


# -------------------------------------------------------------
# 2. NSE BHAVCOPY 3-DAY DELIVERY % FETCHER FOR MATCHED STOCKS
# -------------------------------------------------------------
def fetch_3d_delivery_map(
    target_symbols: set[str], sessions_needed: int = 3
) -> dict[str, str]:
  if not target_symbols:
    return {}

  session = requests.Session()
  session.headers.update(NSE_HEADERS)

  now_ist = datetime.now(IST)
  collected_sessions = []
  seen_trade_dates = set()

  for day_offset in range(0, 14):
    dt = now_ist - timedelta(days=day_offset)
    if dt.weekday() >= 5:
      continue

    ddmmyyyy = dt.strftime("%d%m%Y")
    url = (
        "https://nsearchives.nseindia.com/products/content/"
        f"sec_bhavdata_full_{ddmmyyyy}.csv"
    )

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

  collected_sessions.reverse()

  result = {}
  for sym in target_symbols:
    vals = [d_map.get(sym, "NA") for (_, d_map) in collected_sessions]
    result[sym] = " | ".join(vals)

  return result


# -------------------------------------------------------------
# 3. RUN SCANNER, ATTACH 3D DELIVERY % & UPDATE GOOGLE SHEET
# -------------------------------------------------------------
matched_items = []
t0 = time.time()
total_stocks = len(STOCKS)

for i, sym in enumerate(STOCKS, start=1):
  res = scan_symbol_merged(sym)
  if res is not None:
    matched_items.append(res)

  if i % PROGRESS_EVERY == 0 or i == total_stocks:
    elapsed = round(time.time() - t0, 1)
    print(
        f"Progress: {i}/{total_stocks} | Matched: {len(matched_items)}"
        f" | Elapsed: {elapsed}s",
        flush=True,
    )

matched_symbols = {item["symbol"] for item in matched_items}
print(
    f"Fetching {DELIV_SESSIONS_COUNT}D NSE Bhavcopy delivery % for"
    f" {len(matched_symbols)} matched stocks...",
    flush=True,
)
deliv_3d_map = fetch_3d_delivery_map(
    matched_symbols, sessions_needed=DELIV_SESSIONS_COUNT
)

if matched_items:
  matched_items.sort(key=lambda x: x["sort_key"])

output_rows = [
    item["row_prefix"]
    + [deliv_3d_map.get(item["symbol"], "NA"), item["tv_cell"]]
    for item in matched_items
]

cols_output = [
    "Symbol",
    "Status",
    "CMP",
    "Entry_BO_High",
    "Ref_SL_Low",
    "Wk_3L3R_SH",
    "Wk_SH_Date",
    "BO_Date",
    "Days_Since_BO",
    "Vol_vs_10DMax_X",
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
  run_ts = datetime.now(IST).strftime("%d-%b-%Y %I:%M %p IST")

  ws_out = (
      sh.worksheet(OUTPUT_TAB)
      if OUTPUT_TAB in titles
      else sh.add_worksheet(
          OUTPUT_TAB, max(1000, len(output_rows) + 20), len(cols_output)
      )
  )
  write_tab(
      ws_out,
      f"WEEKLY 3L+3R SWING + >10D MAX VOL + 1-2D PAUSE (MIN 4CR) | {run_ts}",
      cols_output,
      output_rows,
  )
  print("Updated tab:", OUTPUT_TAB, "| rows:", len(output_rows), flush=True)

except Exception as e:
  print("Sheet update error:", e, flush=True)
    
