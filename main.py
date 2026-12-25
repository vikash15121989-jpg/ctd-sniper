from __future__ import annotations

import datetime as dt
import io
import json
import os
import time
import gspread
import numpy as np
import pandas as pd
import requests
import yfinance as yf

# ---------------- SETTINGS ----------------
SHEET_NAME = "CTD_Sniper"
WATCHLIST_TAB = "Watchlist"

TAB_1 = "Tab1_Downtrend_SH"      # Weekly LL-LH + 3L3R SH with High Vol
TAB_2 = "Tab2_Near_SH_Vol10D"    # >10D Max Vol Surge + Price Near SH
TAB_3 = "Tab3_Cross_Pullback"    # Crossed SH w/ >10D Vol + Dry-Vol Pullback

PERIOD = "2y"
LOOKBACK_20D = 20
MIN_TURNOVER = 40_000_000        # ₹4 Cr minimum 20D avg turnover

PIVOT_LR_WEEKLY = 3              # 3L + 3R weekly swing high
PREV_VOL_WEEKS = 5               # Swing week vol > previous 5 weeks
POST_VOL_MIN_WEEKS = 3           # Swing week vol > post min 3 weeks
VOL_LOOKBACK_10D = 10            # Daily vol > previous 10 trading days max vol

DELIVERY_LOOKBACK_DAYS = 3       # Last 3 trading days NSE bhavcopy values
NEAR_SH_LOWER_PCT = -0.05        # SH se 5% neeche tak "near"
NEAR_SH_UPPER_PCT = 0.015        # SH se +1.5% upar tak "near"
VOL_SURGE_LOOKBACK = 10          # Tab 2: last 10 days mein >10D vol surge
MAX_RETEST_WAIT_DAYS = 20        # Tab 3: breakout ke baad retest window
RETEST_ZONE_PCT = 0.015          # Tab 3: SH + 1.5% tak pullback
LOW_VOL_RATIO = 0.65             # Tab 3: pullback vol < 65% of breakout vol
SL_PCT_FROM_SH = 0.02            # Exact 2% SL below SH

PROGRESS_EVERY = 50
SLEEP_BETWEEN_STOCKS = 0.08

NON_STOCK_KEYWORDS = (
    "BEES", "ETF", "GOLD", "SILVER", "NIFTY", "LIQUID",
    "SENSEX", "FINNIFTY", "MIDCPNIFTY", "NEXT50", "MON100", "MAFANG",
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
  return not any(kw in c for kw in NON_STOCK_KEYWORDS)


def tv_formula(sym_clean: str) -> str:
  tv_sym = sym_clean.replace("_", "-")
  url = f"https://in.tradingview.com/chart/?symbol=NSE:{tv_sym}"
  return f'=HYPERLINK("{url}", "{sym_clean}")'


def _download_bhavcopy_for_date(session: requests.Session, d: dt.date) -> dict[str, float]:
  headers = {
      "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
      "Accept": "*/*",
      "Referer": "https://www.nseindia.com/",
  }
  ds = d.strftime("%d%m%Y")
  urls = [
      f"https://nsearchives.nseindia.com/products/content/sec_bhavdata_full_{ds}.csv",
      f"https://archives.nseindia.com/products/content/sec_bhavdata_full_{ds}.csv",
  ]
  for url in urls:
    try:
      r = session.get(url, headers=headers, timeout=12)
      if r.status_code == 200 and "DELIV_PER" in r.text:
        df = pd.read_csv(io.StringIO(r.text))
        df.columns = [c.strip() for c in df.columns]
        if "SERIES" in df.columns:
          df = df[df["SERIES"].astype(str).str.strip() == "EQ"]
        day_map: dict[str, float] = {}
        for _, row in df.iterrows():
          sym = clean_symbol(str(row["SYMBOL"]))
          try:
            day_map[sym] = round(float(str(row["DELIV_PER"]).strip()), 2)
          except Exception:
            continue
        if day_map:
          return day_map
    except Exception:
      continue
  return {}


def fetch_nse_delivery_3d_series(days_needed: int = DELIVERY_LOOKBACK_DAYS) -> dict[str, str]:
  """NSE se last N trading days ki bhavcopy lekar teeno din ka delivery % string banata hai."""
  headers = {
      "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
      "Accept": "*/*",
      "Referer": "https://www.nseindia.com/",
  }
  session = requests.Session()
  try:
    session.get("https://www.nseindia.com", headers=headers, timeout=10)
  except Exception:
    pass

  collected_days: list[tuple[dt.date, dict[str, float]]] = []
  today = dt.date.today()

  for delta in range(0, 12):
    d = today - dt.timedelta(days=delta)
    if d.weekday() >= 5:
      continue
    day_map = _download_bhavcopy_for_date(session, d)
    if day_map:
      collected_days.append((d, day_map))
      if len(collected_days) >= days_needed:
        break

  if not collected_days:
    print("Warning: Last 3 trading days bhavcopy nahi mili; Deliv_3D = N/A.", flush=True)
    return {}

  # Oldest -> Latest order mein dikhane ke liye reverse
  collected_days.reverse()
  used_dates = ", ".join(str(d) for d, _ in collected_days)
  print(f"Loaded NSE Delivery % for {len(collected_days)} trading days: {used_dates}", flush=True)

  all_syms = {sym for _, m in collected_days for sym in m}
  series_map: dict[str, str] = {}
  for sym in all_syms:
    parts = [
        f"{m[sym]:.1f}" if sym in m else "-"
        for _, m in collected_days
    ]
    if any(p != "-" for p in parts):
      series_map[sym] = " / ".join(parts)
  return series_map


def normalize_ohlcv(df: pd.DataFrame) -> pd.DataFrame:
  if df is None or df.empty:
    return pd.DataFrame()
  if isinstance(df.columns, pd.MultiIndex):
    df.columns = df.columns.get_level_values(0)
  req = ["Open", "High", "Low", "Close", "Volume"]
  df = df.dropna(subset=req).copy()
  if df.index.tz is not None:
    df.index = df.index.tz_localize(None)
  return df


def is_weekly_downtrend_ll_lh(df_w: pd.DataFrame, sh_idx: int) -> bool:
  if sh_idx < 10:
    return False
  sub_h = df_w["High"].to_numpy(dtype=float)[:sh_idx]
  sub_l = df_w["Low"].to_numpy(dtype=float)[:sh_idx]
  mid = len(sub_h) // 2
  prev_high = float(np.max(sub_h[:mid]))
  curr_high = float(np.max(sub_h[mid:]))
  prev_low = float(np.min(sub_l[:mid]))
  curr_low = float(np.min(sub_l[mid:]))
  return (curr_high < prev_high) and (curr_low < prev_low)


def find_latest_weekly_sh(df_w: pd.DataFrame) -> dict | None:
  highs = df_w["High"].to_numpy(dtype=float)
  vols = df_w["Volume"].to_numpy(dtype=float)
  dates = df_w.index
  n = len(df_w)

  start_i = max(PIVOT_LR_WEEKLY, PREV_VOL_WEEKS)
  end_i = n - max(PIVOT_LR_WEEKLY, POST_VOL_MIN_WEEKS)
  latest = None

  for i in range(start_i, end_i):
    is_3l3r = (
        highs[i] > float(np.max(highs[i - PIVOT_LR_WEEKLY : i]))
        and highs[i] >= float(np.max(highs[i + 1 : i + PIVOT_LR_WEEKLY + 1]))
    )
    if not is_3l3r:
      continue

    prev_max = float(np.max(vols[i - PREV_VOL_WEEKS : i]))
    post_end = min(n, i + max(POST_VOL_MIN_WEEKS, PIVOT_LR_WEEKLY) + 1)
    post_max = float(np.max(vols[i + 1 : post_end]))
    if vols[i] <= 0 or vols[i] <= prev_max or vols[i] <= post_max:
      continue

    conf_idx = min(n - 1, i + max(PIVOT_LR_WEEKLY, POST_VOL_MIN_WEEKS))
    latest = {
        "idx": i,
        "sh_price": round(float(highs[i]), 2),
        "sh_vol": float(vols[i]),
        "sh_date": dates[i].strftime("%Y-%m-%d"),
        "conf_date": dates[conf_idx],
        "is_ll_lh": is_weekly_downtrend_ll_lh(df_w, i),
    }

  return latest


def date_sort_key(row: list) -> tuple[int, float]:
  """Recent YYYY-MM-DD sabse upar; same date par Dist_% ke sabse kareeb stock pehle."""
  digits = "".join(ch for ch in str(row[6]) if ch.isdigit())
  date_num = int(digits) if digits else 0
  return (-date_num, abs(float(row[5])))


def write_tab(sh, tab_name: str, headers: list[str], rows: list[list]):
  titles = [w.title for w in sh.worksheets()]
  ws = (
      sh.worksheet(tab_name)
      if tab_name in titles
      else sh.add_worksheet(tab_name, max(100, len(rows) + 20), len(headers) + 2)
  )
  ws.clear()
  payload = [headers] + rows
  ws.update(range_name="A1", values=payload, value_input_option="USER_ENTERED")
  print(f"Updated {tab_name}: {len(rows)} rows", flush=True)


def main():
  gc = gspread.service_account_from_dict(json.loads(os.environ["GSHEET_KEY"]))
  sh = gc.open(SHEET_NAME)
  raw = sh.worksheet(WATCHLIST_TAB).col_values(1)
  stocks = list(dict.fromkeys([clean_symbol(s) for s in raw if is_equity_stock(s)]))
  print(f"Scanning {len(stocks)} equity stocks from {SHEET_NAME} -> {WATCHLIST_TAB}", flush=True)

  deliv_map = fetch_nse_delivery_3d_series(DELIVERY_LOOKBACK_DAYS)

  tab1_rows, tab2_rows, tab3_rows = [], [], []
  t0 = time.time()

  for i, sym in enumerate(stocks, start=1):
    try:
      ticker = f"{sym}.NS"
      df_d = normalize_ohlcv(
          yf.download(
              ticker, period=PERIOD, interval="1d",
              auto_adjust=False, progress=False, threads=False, timeout=15,
          )
      )
      df_w = normalize_ohlcv(
          yf.download(
              ticker, period=PERIOD, interval="1wk",
              auto_adjust=False, progress=False, threads=False, timeout=15,
          )
      )
      if df_d.empty or df_w.empty or len(df_d) < LOOKBACK_20D + 15:
        continue

      df_d["Turnover"] = df_d["Close"] * df_d["Volume"]
      avg_to = float(df_d["Turnover"].tail(LOOKBACK_20D).mean())
      if np.isnan(avg_to) or avg_to < MIN_TURNOVER:
        continue

      piv = find_latest_weekly_sh(df_w)
      if piv is None:
        continue

      sh_px = piv["sh_price"]
      sl_px = round(sh_px * (1.0 - SL_PCT_FROM_SH), 2)
      ltp = round(float(df_d["Close"].iloc[-1]), 2)
      dist_pct = round(((ltp - sh_px) / sh_px) * 100.0, 2)
      deliv_3d = deliv_map.get(sym, "N/A")
      chart = tv_formula(sym)
      to_cr = round(avg_to / 1e7, 2)

      highs = df_d["High"].to_numpy(dtype=float)
      lows = df_d["Low"].to_numpy(dtype=float)
      vols = df_d["Volume"].to_numpy(dtype=float)
      dates = df_d.index
      n_d = len(df_d)

      # ---- TAB 1: Weekly LL-LH Downtrend + High-Vol SH ----
      if piv["is_ll_lh"]:
        tab1_rows.append([
            chart, sym, ltp, sh_px, sl_px, dist_pct,
            piv["sh_date"], to_cr, deliv_3d,
        ])

      # ---- TAB 2: >10D Max Vol Surge + Price Near SH ----
      has_recent_10d_vol = False
      surge_date = ""
      for k in range(max(VOL_LOOKBACK_10D, n_d - VOL_SURGE_LOOKBACK), n_d):
        p10 = float(np.max(vols[k - VOL_LOOKBACK_10D : k]))
        if p10 > 0 and vols[k] > p10:
          has_recent_10d_vol = True
          surge_date = dates[k].strftime("%Y-%m-%d")

      if has_recent_10d_vol and (
          NEAR_SH_LOWER_PCT * 100.0 <= dist_pct <= NEAR_SH_UPPER_PCT * 100.0
      ):
        tab2_rows.append([
            chart, sym, ltp, sh_px, sl_px, dist_pct,
            surge_date, to_cr, deliv_3d,
        ])

      # ---- TAB 3: Crossed SH w/ >10D Max Vol + Dry-Vol Pullback ----
      start_idx = max(
          int(np.searchsorted(dates, piv["conf_date"], side="right")),
          VOL_LOOKBACK_10D,
      )
      if start_idx < n_d - 2:
        bo_idx = None
        for d_i in range(start_idx, n_d - 1):
          if highs[d_i] > sh_px:
            p10 = float(np.max(vols[d_i - VOL_LOOKBACK_10D : d_i]))
            if p10 > 0 and vols[d_i] > p10:
              bo_idx = d_i
            break

        if bo_idx is not None and (n_d - 1 - bo_idx) <= MAX_RETEST_WAIT_DAYS:
          bo_vol = float(vols[bo_idx])
          curr_vol = float(vols[-1])
          curr_low = float(lows[-1])
          broke_sl = bool(np.min(lows[bo_idx + 1 :]) <= sl_px)
          in_retest_zone = curr_low <= sh_px * (1.0 + RETEST_ZONE_PCT) and ltp >= sl_px
          is_dry_vol = curr_vol < (bo_vol * LOW_VOL_RATIO)

          if not broke_sl and in_retest_zone and is_dry_vol:
            vol_ratio_pct = round((curr_vol / bo_vol) * 100.0, 1)
            tab3_rows.append([
                chart, sym, ltp, sh_px, sl_px, dist_pct,
                dates[bo_idx].strftime("%Y-%m-%d"), vol_ratio_pct, to_cr, deliv_3d,
            ])

    except Exception:
      pass

    if i % PROGRESS_EVERY == 0 or i == len(stocks):
      print(
          f"Progress: {i}/{len(stocks)} | T1:{len(tab1_rows)} T2:{len(tab2_rows)} T3:{len(tab3_rows)}"
          f" | Elapsed: {round(time.time() - t0, 1)}s",
          flush=True,
      )
    time.sleep(SLEEP_BETWEEN_STOCKS)

  tab1_rows.sort(key=date_sort_key)
  tab2_rows.sort(key=date_sort_key)
  tab3_rows.sort(key=date_sort_key)

  write_tab(
      sh, TAB_1,
      ["Chart", "Symbol", "LTP", "SH_Price", "SL_2%", "Dist_%", "SH_Date", "AvgTO_Cr", "Deliv_3D"],
      tab1_rows,
  )
  write_tab(
      sh, TAB_2,
      ["Chart", "Symbol", "LTP", "SH_Price", "SL_2%", "Dist_%", "VolSurge_Date", "AvgTO_Cr", "Deliv_3D"],
      tab2_rows,
  )
  write_tab(
      sh, TAB_3,
      ["Chart", "Symbol", "LTP", "SH_Price", "SL_2%", "Dist_%", "Breakout_Date", "VolRatio_%", "AvgTO_Cr", "Deliv_3D"],
      tab3_rows,
  )


if __name__ == "__main__":
  main()
