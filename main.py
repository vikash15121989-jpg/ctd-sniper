from __future__ import annotations

from datetime import datetime, timedelta
import io
import json
import os
import time
import gspread
import numpy as np
import pandas as pd
import requests
import yfinance as yf

SHEET_NAME = "CTD_Sniper"
WATCHLIST_TAB = "Watchlist"

TAB_1 = "Tab1_SH_Vol_Setup"
TAB_2 = "Tab2_Approaching_SH"
TAB_3 = "Tab3_Cross_Retest"

PERIOD = "2y"
LOOKBACK_20D = 20
MIN_DAILY_TO = 60_000_000          # ₹6 Cr/day turnover floor

WEEKLY_PIVOT_N = 3                 # Completed 3L + 3R weekly pivot
SH_VOL_LOOKBACK_W = 8
SH_VOL_MODE = "avg_mult"           # "avg_mult" (previous 8W avg * 1.3x) ya "max" (previous 8W max)
SH_VOL_MULT = 1.3

MAX_DROP_FROM_SH = 0.25            # 25% drop-cap (set None to disable)
APPROACH_PCT = 0.05                # Tab 2: within 5% below Ref_High

CROSS_LOOKBACK_DAYS = 65
PRE_CROSS_MIN_LAG = 5
PRE_CROSS_MAX_LAG = 10
VOL_SPIKE_LOOKBACK = 10

RETEST_WINDOW_DAYS = 25
RETEST_TOLERANCE_PCT = 0.015
MAX_RETEST_VOL_MULT = 0.90

MAX_SL_PCT = 0.06
SL_BUFFER_PCT = 0.015
TARGET_R = 2.0

DELIVERY_LOOKBACK_DAYS = 3
DELIVERY_SEARCH_CAL_DAYS = 10
SLEEP_BETWEEN_STOCKS = 0.06

NON_STOCK_KEYWORDS = (
    "BEES", "ETF", "GOLD", "SILVER", "NIFTY", "LIQUID",
    "SENSEX", "FINNIFTY", "MIDCPNIFTY", "NEXT50", "MON100", "MAFANG",
)


def clean_symbol(symbol: str) -> str:
  return (
      symbol.strip().upper()
      .replace(".NS", "").replace(".BO", "").replace("&", "_").replace("-", "_")
  )


def is_equity_stock(symbol: str) -> bool:
  s = symbol.strip().upper()
  if not s or len(s) <= 2 or s in {"STOCK", "SYMBOL"} or s.startswith(("^", "$")):
    return False
  return not any(kw in clean_symbol(s) for kw in NON_STOCK_KEYWORDS)


def normalize_ohlcv(df: pd.DataFrame) -> pd.DataFrame:
  if df is None or df.empty:
    return pd.DataFrame()
  if isinstance(df.columns, pd.MultiIndex):
    df.columns = df.columns.get_level_values(0)
  df = df.dropna(subset=["Open", "High", "Low", "Close", "Volume"]).copy()
  if df.index.tz is not None:
    df.index = df.index.tz_localize(None)
  return df


def build_completed_weekly(df_d: pd.DataFrame) -> pd.DataFrame:
  df_w = (
      df_d.resample("W-FRI")
      .agg({"Open": "first", "High": "max", "Low": "min", "Close": "last", "Volume": "sum"})
      .dropna(subset=["Open", "High", "Low", "Close", "Volume"])
  )
  df_w = df_w[df_w["Volume"] > 0].copy()
  last_bar = df_d.index[-1]
  if len(df_w) > 0 and df_w.index[-1] > last_bar:
    df_w = df_w.iloc[:-1].copy()
  if len(df_w) > 0 and df_w.index[-1].weekday() == 4 and last_bar.normalize() < df_w.index[-1].normalize():
    df_w = df_w.iloc[:-1].copy()
  df_w["EMA20_W"] = df_w["Close"].ewm(span=20, adjust=False).mean()
  return df_w


def fetch_3d_delivery_map(symbols: set[str]) -> dict[str, float]:
  """NSE sec_bhavdata_full se last 3 trading days ka average delivery % nikalta hai."""
  if not symbols:
    return {}

  sess = requests.Session()
  headers = {
      "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
      "Referer": "https://www.nseindia.com/",
      "Accept": "*/*",
  }
  try:
    sess.get("https://www.nseindia.com/", headers=headers, timeout=10)
  except Exception:
    pass

  per_sym_vals: dict[str, list[float]] = {s: [] for s in symbols}
  days_collected = 0
  today = datetime.now().date()

  for offset in range(DELIVERY_SEARCH_CAL_DAYS):
    if days_collected >= DELIVERY_LOOKBACK_DAYS:
      break
    dt = today - timedelta(days=offset)
    if dt.weekday() >= 5:
      continue
    dstr = dt.strftime("%d%m%Y")
    urls = [
        f"https://narchives.nseindia.com/products/content/sec_bhavdata_full_{dstr}.csv",
        f"https://archives.nseindia.com/products/content/sec_bhavdata_full_{dstr}.csv",
    ]
    day_df = None
    for url in urls:
      try:
        resp = sess.get(url, headers=headers, timeout=12)
        if resp.status_code == 200 and "SYMBOL" in resp.text[:300]:
          day_df = pd.read_csv(io.StringIO(resp.text))
          break
      except Exception:
        continue

    if day_df is None or day_df.empty:
      continue

    day_df.columns = [c.strip().upper() for c in day_df.columns]
    if "SERIES" in day_df.columns:
      day_df = day_df[day_df["SERIES"].astype(str).str.strip() == "EQ"]
    deliv_col = next((c for c in ("DELIV_PER", "DELIV_%") if c in day_df.columns), None)
    if not deliv_col or "SYMBOL" not in day_df.columns:
      continue

    day_df["SYM_CLEAN"] = day_df["SYMBOL"].astype(str).map(clean_symbol)
    day_df["DELIV_NUM"] = pd.to_numeric(day_df[deliv_col], errors="coerce")
    sub = day_df[day_df["SYM_CLEAN"].isin(symbols)].dropna(subset=["DELIV_NUM"])
    if sub.empty:
      continue

    mapped = dict(zip(sub["SYM_CLEAN"], sub["DELIV_NUM"]))
    for s in symbols:
      if s in mapped:
        per_sym_vals[s].append(float(mapped[s]))
    days_collected += 1

  result: dict[str, float] = {}
  for s, vals in per_sym_vals.items():
    if vals:
      result[s] = round(float(np.mean(vals[:DELIVERY_LOOKBACK_DAYS])), 2)
  return result


def find_pivots(highs: np.ndarray, lows: np.ndarray, n: int = 3) -> tuple[list[int], list[int]]:
  sl, sh = [], []
  for i in range(n, len(lows) - n):
    if lows[i] < np.min(lows[i - n : i]) and lows[i] <= np.min(lows[i + 1 : i + n + 1]):
      sl.append(i)
    if highs[i] > np.max(highs[i - n : i]) and highs[i] >= np.max(highs[i + 1 : i + n + 1]):
      sh.append(i)
  return sl, sh


def sh_3w_volume_check(wv: np.ndarray, p_idx: int) -> tuple[bool, float]:
  best_ratio = 0.0
  passed = False
  for w_i in (p_idx - 1, p_idx, p_idx + 1):
    if w_i < SH_VOL_LOOKBACK_W or w_i >= len(wv):
      continue
    prior = wv[w_i - SH_VOL_LOOKBACK_W : w_i]
    if len(prior) == 0:
      continue
    if SH_VOL_MODE == "max":
      ref = float(np.max(prior))
      if ref > 0:
        ratio = float(wv[w_i]) / ref
        best_ratio = max(best_ratio, ratio)
        if wv[w_i] > ref:
          passed = True
    else:
      ref = float(np.mean(prior))
      if ref > 0:
        ratio = float(wv[w_i]) / ref
        best_ratio = max(best_ratio, ratio)
        if wv[w_i] >= ref * SH_VOL_MULT:
          passed = True
  return passed, round(best_ratio, 2)


def has_pre_cross_volume_spike(v: np.ndarray, cross_idx: int) -> bool:
  start_k = cross_idx - PRE_CROSS_MAX_LAG
  end_k = cross_idx - PRE_CROSS_MIN_LAG
  if start_k < VOL_SPIKE_LOOKBACK:
    return False
  for k in range(start_k, end_k + 1):
    prev_max = float(np.max(v[k - VOL_SPIKE_LOOKBACK : k]))
    if prev_max > 0 and v[k] > prev_max:
      return True
  return False


def tv_hyperlink(sym: str) -> str:
  url = f"https://www.tradingview.com/chart/?symbol=NSE%3A{sym}"
  return f'=HYPERLINK("{url}","{sym}")'


def scan_symbol(
    sym: str,
    df_d: pd.DataFrame,
    df_w: pd.DataFrame,
    deliv_3d: float | None,
) -> tuple[dict | None, str | None]:
  wh = df_w["High"].to_numpy(dtype=float)
  wl = df_w["Low"].to_numpy(dtype=float)
  wc = df_w["Close"].to_numpy(dtype=float)
  wv = df_w["Volume"].to_numpy(dtype=float)
  w_ema20 = df_w["EMA20_W"].to_numpy(dtype=float)
  w_dates = df_w.index

  h = df_d["High"].to_numpy(dtype=float)
  l = df_d["Low"].to_numpy(dtype=float)
  c = df_d["Close"].to_numpy(dtype=float)
  v = df_d["Volume"].to_numpy(dtype=float)
  to_d = df_d["TO_D"].to_numpy(dtype=float)
  avg_to_d = df_d["TO_20D"].to_numpy(dtype=float)
  avg_vol_d = df_d["Vol_20D"].to_numpy(dtype=float)
  d_dates = df_d.index

  sl_w, sh_w = find_pivots(wh, wl, WEEKLY_PIVOT_N)
  if len(sh_w) < 2:
    return None, None

  p_idx = sh_w[-1]
  prev_sh_idx = sh_w[-2]
  if p_idx < SH_VOL_LOOKBACK_W + 2:
    return None, None

  prev_sl = [x for x in sl_w if x < p_idx]
  if len(prev_sl) < 2:
    return None, None
  prev_low_idx, older_low_idx = prev_sl[-1], prev_sl[-2]

  if not (wh[p_idx] < wh[prev_sh_idx] and wl[prev_low_idx] < wl[older_low_idx]):
    return None, None
  if not (wc[p_idx] < w_ema20[p_idx] * 1.05):
    return None, None

  vol_ok, sh_vol_ratio = sh_3w_volume_check(wv, p_idx)
  if not vol_ok:
    return None, None

  post_sl = [x for x in sl_w if x > p_idx]
  sweep_low = float(wl[post_sl[-1]]) if post_sl else float(np.min(wl[p_idx:]))
  ref_high = float(wh[p_idx])
  if ref_high <= 0:
    return None, None

  drop_pct = ((ref_high - sweep_low) / ref_high) * 100.0
  if MAX_DROP_FROM_SH is not None and (drop_pct / 100.0) > MAX_DROP_FROM_SH:
    return None, None

  n_d = len(df_d)
  last_i = n_d - 1
  if np.isnan(avg_to_d[last_i]) or avg_to_d[last_i] < MIN_DAILY_TO:
    return None, None

  confirm_w_idx = min(len(df_w) - 1, p_idx + WEEKLY_PIVOT_N)
  start_d = int(np.searchsorted(d_dates, w_dates[confirm_w_idx], side="right"))

  cross_idx = None
  search_start = max(start_d, n_d - CROSS_LOOKBACK_DAYS)
  for d in range(search_start, n_d):
    if to_d[d] >= MIN_DAILY_TO and c[d] > ref_high and has_pre_cross_volume_spike(v, d):
      cross_idx = d

  last_close = float(c[last_i])
  dist_to_sh_pct = ((ref_high - last_close) / ref_high) * 100.0

  raw_sl = min(sweep_low * (1.0 - SL_BUFFER_PCT), ref_high * (1.0 - SL_BUFFER_PCT))
  sl_px = max(raw_sl, ref_high * (1.0 - MAX_SL_PCT))
  risk = max(ref_high - sl_px, 0.01)
  tgt_2r = ref_high + TARGET_R * risk
  deliv_str = "N/A" if deliv_3d is None else f"{deliv_3d:.2f}"

  base_row = {
      "Symbol": sym,
      "SH_Date": str(w_dates[p_idx].date()),
      "Ref_High": round(ref_high, 2),
      "Last_Close": round(last_close, 2),
      "Dist_SH_%": round(dist_to_sh_pct, 2),
      "SH_Drop_%": round(drop_pct, 2),
      "SH_Vol_x": sh_vol_ratio,
      "Avg_TO_Cr": round(float(avg_to_d[last_i]) / 1e7, 2),
      "Del_3D_%": deliv_str,
      "SL_Ref": round(sl_px, 2),
      "Tgt_2R_Ref": round(tgt_2r, 2),
  }

  # Tab 3: Crossed Ref_High and currently in retest window
  if cross_idx is not None and (last_i - cross_idx) <= RETEST_WINDOW_DAYS:
    vol_ratio = round(float(v[last_i] / avg_vol_d[last_i]), 2) if avg_vol_d[last_i] > 0 else 0.0
    in_retest_zone = (l[last_i] <= ref_high * (1.0 + RETEST_TOLERANCE_PCT)) and (c[last_i] >= ref_high * 0.95)
    dry_now = (v[last_i] < v[cross_idx]) and (vol_ratio <= MAX_RETEST_VOL_MULT)
    row = dict(base_row)
    row.update({
        "Cross_Date": str(d_dates[cross_idx].date()),
        "Days_Since_Cross": int(last_i - cross_idx),
        "Last_Vol_x": vol_ratio,
        "Retest_State": "DRY_RETEST_READY" if (in_retest_zone and dry_now) else ("IN_ZONE" if in_retest_zone else "ABOVE_WATCH"),
        "Chart": tv_hyperlink(sym),
    })
    return row, TAB_3

  # Tab 2: Mur kar Ref_High ke paas aa gaya
  if last_close <= ref_high and dist_to_sh_pct <= (APPROACH_PCT * 100.0):
    row = dict(base_row)
    row["Status"] = "APPROACHING_SH"
    row["Chart"] = tv_hyperlink(sym)
    return row, TAB_2

  # Tab 1: Valid SH + Vol setup
  if last_close <= ref_high:
    row = dict(base_row)
    row["Status"] = "SH_VOL_SETUP"
    row["Chart"] = tv_hyperlink(sym)
    return row, TAB_1

  return None, None


def write_tab(sh: gspread.Spreadsheet, title: str, rows: list[dict]) -> None:
  titles = [w.title for w in sh.worksheets()]
  ws = sh.worksheet(title) if title in titles else sh.add_worksheet(title, max(50, len(rows) + 10), 18)
  ws.clear()
  if not rows:
    ws.update(range_name="A1", values=[["Status"], ["No matching stocks today"]], value_input_option="USER_ENTERED")
    return
  df = pd.DataFrame(rows).sort_values("Dist_SH_%" if "Dist_SH_%" in rows[0] else "Symbol")
  ws.update(
      range_name="A1",
      values=[df.columns.tolist()] + df.astype(str).values.tolist(),
      value_input_option="USER_ENTERED",
  )


def main() -> None:
  gc = gspread.service_account_from_dict(json.loads(os.environ["GSHEET_KEY"]))
  sh = gc.open(SHEET_NAME)
  raw = sh.worksheet(WATCHLIST_TAB).col_values(1)
  stocks = list(dict.fromkeys([clean_symbol(s) for s in raw if is_equity_stock(s)]))

  candidates: list[tuple[str, pd.DataFrame, pd.DataFrame]] = []
  t0 = time.time()

  for i, sym in enumerate(stocks, start=1):
    try:
      df_d = normalize_ohlcv(
          yf.download(
              f"{sym}.NS", period=PERIOD, interval="1d",
              auto_adjust=False, progress=False, threads=False, timeout=15,
          )
      )
      if not df_d.empty and len(df_d) >= 160:
        df_d["TO_D"] = df_d["Close"] * df_d["Volume"]
        df_d["Vol_20D"] = df_d["Volume"].rolling(LOOKBACK_20D).mean()
        df_d["TO_20D"] = df_d["TO_D"].rolling(LOOKBACK_20D).mean()
        df_w = build_completed_weekly(df_d)
        if len(df_w) >= 20:
          candidates.append((sym, df_d, df_w))
    except Exception:
      pass
    if i % 200 == 0 or i == len(stocks):
      print(f"Downloaded {i}/{len(stocks)} ({round(time.time()-t0,1)}s)", flush=True)
    time.sleep(SLEEP_BETWEEN_STOCKS)

  deliv_map = fetch_3d_delivery_map({s for s, _, _ in candidates})

  t1, t2, t3 = [], [], []
  for sym, df_d, df_w in candidates:
    row, target_tab = scan_symbol(sym, df_d, df_w, deliv_map.get(sym))
    if target_tab == TAB_1 and row:
      t1.append(row)
    elif target_tab == TAB_2 and row:
      t2.append(row)
    elif target_tab == TAB_3 and row:
      t3.append(row)

  write_tab(sh, TAB_1, t1)
  write_tab(sh, TAB_2, t2)
  write_tab(sh, TAB_3, t3)
  print(f"Done -> {TAB_1}: {len(t1)}, {TAB_2}: {len(t2)}, {TAB_3}: {len(t3)}", flush=True)


if __name__ == "__main__":
  main()
