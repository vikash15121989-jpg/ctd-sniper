from datetime import datetime
import json
import os
import time
import gspread
import numpy as np
import pandas as pd
import pytz
import yfinance as yf

IST = pytz.timezone("Asia/Kolkata")
LOOKBACK_20D = 20
MAX_RISK_PCT = 0.12
MIN_TURNOVER = 40_000_000      # ₹4 Cr minimum 20D avg turnover
RETEST_BAND_PCT = 0.02         # Pullback within 2% around CHoCH LH level
FIXED_TARGET_PCT = 4.0
EXTRA_TARGET_PCTS = [6.0, 8.0]
RR_RATIO = 2.0

LEFT_BARS = 3
RIGHT_BARS = 3

TAB_NAME = "WK_CHOCH_RETEST_4PCT_BT"

print("=== CTD_SNIPER BACKTEST: WEEKLY CHoCH -> EOD RETEST + VOLUME -> 4% TARGET ===")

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
  print(f"✅ Loaded {len(STOCKS)} equity stocks.", flush=True)
except Exception as e:
  print(f"❌ Google Sheet Connection Error: {e}", flush=True)
  STOCKS = []


def resample_to_weekly(df_d: pd.DataFrame) -> pd.DataFrame:
  agg = {
      "Open": "first",
      "High": "max",
      "Low": "min",
      "Close": "last",
      "Volume": "sum",
  }
  df_w = df_d.resample("W-FRI").agg(agg)
  df_w.dropna(subset=["Open", "High", "Low", "Close"], inplace=True)
  return df_w


def extract_3l3r_pivots(highs: np.ndarray, lows: np.ndarray, up_to_idx: int):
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


def get_all_choch_events(
    opens: np.ndarray,
    highs: np.ndarray,
    lows: np.ndarray,
    closes: np.ndarray,
    dates: pd.DatetimeIndex,
    max_idx: int,
):
  choch_events = []
  last_lh_key = None

  for idx in range(LEFT_BARS + RIGHT_BARS + 3, max_idx + 1):
    pivots = extract_3l3r_pivots(highs, lows, idx - 1)
    sh_pivots = [x for x in pivots if x[2] == "H"]
    sl_pivots = [x for x in pivots if x[2] == "L"]

    if len(sh_pivots) < 2 or len(sl_pivots) < 2:
      continue

    prev_sh = sh_pivots[-2][3]
    lh_idx, _, _, lh_price = sh_pivots[-1]

    prev_sl = sl_pivots[-2][3]
    ll_idx, _, _, ll_price = sl_pivots[-1]

    if not (lh_price < prev_sh and ll_price < prev_sl and ll_idx > lh_idx):
      continue

    last_sell_idx = None
    for s in range(lh_idx, max(-1, lh_idx - 5), -1):
      if closes[s] < opens[s]:
        last_sell_idx = s
        break
    if last_sell_idx is None:
      continue

    sell_low = float(lows[last_sell_idx])
    if not any(float(lows[r]) < sell_low for r in range(lh_idx + 1, ll_idx + 1)):
      continue

    if float(closes[idx - 1]) <= lh_price and float(closes[idx]) > lh_price:
      key = (lh_idx, round(lh_price, 2))
      if key != last_lh_key:
        last_lh_key = key
        choch_events.append({
            "choch_idx": idx,
            "choch_dt": dates[idx],
            "lh_price": round(lh_price, 2),
            "ll_price": round(ll_price, 2),
        })

  return choch_events


def simulate_fixed_pct(d_highs, d_lows, start_idx, entry_price, sl_price, tgt_pct):
  tp_price = round(entry_price * (1.0 + (tgt_pct / 100.0)), 2)
  for e in range(start_idx, len(d_highs)):
    if float(d_lows[e]) <= sl_price:
      pnl = round(((sl_price - entry_price) / entry_price) * 100.0, 2)
      return "LOSS", pnl, e
    if float(d_highs[e]) >= tp_price:
      pnl = round(((tp_price - entry_price) / entry_price) * 100.0, 2)
      return "WIN", pnl, e
  return None


def simulate_rr_trade(d_highs, d_lows, d_dates, start_idx, entry_price, sl_price):
  risk_pts = entry_price - sl_price
  tp_price = round(entry_price + (RR_RATIO * risk_pts), 2)
  for e in range(start_idx, len(d_highs)):
    if float(d_lows[e]) <= sl_price:
      pnl = round(((sl_price - entry_price) / entry_price) * 100.0, 2)
      return "LOSS", pnl, d_dates[e].strftime("%Y-%m-%d"), tp_price, e
    if float(d_highs[e]) >= tp_price:
      pnl = round(((tp_price - entry_price) / entry_price) * 100.0, 2)
      return "WIN", pnl, d_dates[e].strftime("%Y-%m-%d"), tp_price, e
  return None


def backtest_choch_retest_eod(symbol: str):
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
    if df_d is None or df_d.empty:
      return rows

    if isinstance(df_d.columns, pd.MultiIndex):
      df_d.columns = df_d.columns.get_level_values(0)

    df_d.dropna(subset=["Open", "High", "Low", "Close", "Volume"], inplace=True)
    if df_d.index.tz is not None:
      df_d.index = df_d.index.tz_localize(None)

    if len(df_d) < LOOKBACK_20D + 60:
      return rows

    df_d["Turnover"] = df_d["Close"] * df_d["Volume"]
    df_d["Avg_Turnover_20D"] = df_d["Turnover"].rolling(window=LOOKBACK_20D).mean()
    df_d["Avg_Vol_20D"] = df_d["Volume"].rolling(window=LOOKBACK_20D).mean()

    df_w = resample_to_weekly(df_d)
    if len(df_w) < LEFT_BARS + RIGHT_BARS + 6:
      return rows

    w_opens = df_w["Open"].values.astype(float)
    w_highs = df_w["High"].values.astype(float)
    w_lows = df_w["Low"].values.astype(float)
    w_closes = df_w["Close"].values.astype(float)
    w_dates = df_w.index

    all_choch = get_all_choch_events(
        w_opens, w_highs, w_lows, w_closes, w_dates, len(df_w) - 3
    )
    if not all_choch:
      return rows

    d_opens = df_d["Open"].values.astype(float)
    d_highs = df_d["High"].values.astype(float)
    d_lows = df_d["Low"].values.astype(float)
    d_closes = df_d["Close"].values.astype(float)
    d_vols = df_d["Volume"].values.astype(float)
    d_to20 = df_d["Avg_Turnover_20D"].values.astype(float)
    d_vol20 = df_d["Avg_Vol_20D"].values.astype(float)
    d_dates = df_d.index

    last_exit_d_idx = -1

    for ch in all_choch:
      choch_dt = ch["choch_dt"]
      lh_price = ch["lh_price"]
      ll_price = ch["ll_price"]

      start_d_idx = int(np.searchsorted(d_dates, choch_dt, side="right"))
      if start_d_idx < LOOKBACK_20D + 2 or start_d_idx >= len(df_d) - 3:
        continue

      retest_seen = False
      retest_low = None
      retest_vol_low = None

      for d_idx in range(start_d_idx, len(df_d) - 2):
        if d_idx <= last_exit_d_idx:
          continue

        if float(d_closes[d_idx]) < ll_price * 0.99:
          retest_seen = False
          break

        lower_band = lh_price * (1.0 - RETEST_BAND_PCT)
        upper_band = lh_price * (1.0 + RETEST_BAND_PCT)

        if float(d_lows[d_idx]) <= upper_band and float(d_highs[d_idx]) >= lower_band:
          retest_seen = True
          retest_low = (
              float(d_lows[d_idx])
              if retest_low is None
              else min(retest_low, float(d_lows[d_idx]))
          )
          retest_vol_low = (
              float(d_vols[d_idx])
              if retest_vol_low is None
              else min(retest_vol_low, float(d_vols[d_idx]))
          )
          continue

        if retest_seen and retest_low is not None:
          eod_bounce = (
              float(d_closes[d_idx]) > lh_price
              and float(d_closes[d_idx]) > float(d_opens[d_idx])
              and float(d_closes[d_idx - 1]) <= upper_band
          )
          if not eod_bounce:
            continue

          if (
              np.isnan(d_to20[d_idx])
              or np.isnan(d_vol20[d_idx])
              or d_to20[d_idx] < MIN_TURNOVER
          ):
            continue

          vol_dryup_ok = (
              retest_vol_low is not None and retest_vol_low <= d_vol20[d_idx] * 1.15
          )
          vol_bounce_ok = d_vols[d_idx] >= d_vol20[d_idx] * 0.85
          if not (vol_dryup_ok and vol_bounce_ok):
            continue

          entry_price = round(float(d_closes[d_idx]), 2)
          sl_price = round(min(retest_low, float(d_lows[d_idx])) * 0.995, 2)
          if sl_price >= entry_price:
            sl_price = round(entry_price * 0.96, 2)

          risk_pts = entry_price - sl_price
          if risk_pts <= 0 or (risk_pts / entry_price) > MAX_RISK_PCT:
            continue

          sim_4 = simulate_fixed_pct(
              d_highs, d_lows, d_idx + 1, entry_price, sl_price, FIXED_TARGET_PCT
          )
          if sim_4 is None:
            continue

          res_4, pnl_4, ex_4_idx = sim_4

          extra_res = {}
          for ep in EXTRA_TARGET_PCTS:
            sp = simulate_fixed_pct(
                d_highs, d_lows, d_idx + 1, entry_price, sl_price, ep
            )
            extra_res[ep] = sp[0] if sp else "OPEN"

          rr_sim = simulate_rr_trade(
              d_highs, d_lows, d_dates, d_idx + 1, entry_price, sl_price
          )
          res_rr = rr_sim[0] if rr_sim else "OPEN"
          pnl_rr = rr_sim[1] if rr_sim else 0.0

          entry_dt_str = d_dates[d_idx].strftime("%Y-%m-%d")
          rows.append([
              sym_clean,
              entry_dt_str[:4],
              choch_dt.strftime("%Y-%m-%d"),
              lh_price,
              entry_dt_str,
              entry_price,
              sl_price,
              round(d_to20[d_idx] / 10_000_000, 2),
              round(d_vols[d_idx] / max(1.0, d_vol20[d_idx]), 2),
              res_4,
              pnl_4,
              extra_res.get(6.0, "OPEN"),
              extra_res.get(8.0, "OPEN"),
              res_rr,
              pnl_rr,
          ])

          last_exit_d_idx = ex_4_idx
          retest_seen = False
          retest_low = None
          retest_vol_low = None

    return rows
  except Exception:
    return []


all_rows = []
t0 = time.time()
total_stocks = len(STOCKS)

for i, sym in enumerate(STOCKS, start=1):
  all_rows.extend(backtest_choch_retest_eod(sym))
  if i % 50 == 0 or i == total_stocks:
    elapsed = round(time.time() - t0, 1)
    print(
        f"⏳ Progress: {i}/{total_stocks} stocks | Trades found: {len(all_rows)}"
        f" | Elapsed: {elapsed}s",
        flush=True,
    )

if all_rows:
  cols = [
      "Symbol",
      "Year",
      "WK_CHoCH_Date",
      "CHoCH_LH_Level",
      "EOD_Entry_Date",
      "Entry_Price",
      "SL_Price",
      "TO20_Cr",
      "Vol_vs_20D_Avg",
      "Res_4Pct",
      "PnL_4Pct_%",
      "Res_6Pct",
      "Res_8Pct",
      "Res_1_2RR",
      "PnL_1_2RR_%",
  ]
  df_all = pd.DataFrame(all_rows, columns=cols)

  tot = len(df_all)
  w_4 = len(df_all[df_all["Res_4Pct"] == "WIN"])
  wr_4 = round((w_4 / tot) * 100, 2)
  pnl_4 = round(df_all["PnL_4Pct_%"].sum(), 2)
  num_years = max(1, df_all["Year"].nunique())
  avg_yr = round(tot / num_years, 1)

  print("\n===========================================================")
  print(" WEEKLY CHoCH -> EOD RETEST + VOLUME -> 4% TARGET BACKTEST")
  print("===========================================================")
  print(
      f" 4% TARGET OVERALL | Trades: {tot} (~{avg_yr}/yr) | Win Rate: {wr_4}% |"
      f" PnL: {pnl_4}%"
  )
  for col_name, lbl in [("Res_6Pct", "6% TGT"), ("Res_8Pct", "8% TGT")]:
    closed = df_all[df_all[col_name].isin(["WIN", "LOSS"])]
    if not closed.empty:
      cw = len(closed[closed[col_name] == "WIN"])
      cwr = round((cw / len(closed)) * 100, 2)
      print(f" {lbl:<8} | Closed: {len(closed):<4} | Wins: {cw:<4} | WR: {cwr:>6}%")
  print("-----------------------------------------------------------")
  for yr, grp in df_all.groupby("Year", sort=True):
    yt = len(grp)
    yw = len(grp[grp["Res_4Pct"] == "WIN"])
    ywr = round((yw / yt) * 100, 2) if yt else 0.0
    ypnl = round(grp["PnL_4Pct_%"].sum(), 2)
    print(
        f" YEAR {yr} | Trades: {yt:<4} | 4% WR: {ywr:>6}% | 4% PnL: {ypnl:>8}%"
    )
  print("===========================================================")

  try:
    titles = [x.title for x in sh.worksheets()]
    ws = (
        sh.worksheet(TAB_NAME)
        if TAB_NAME in titles
        else sh.add_worksheet(TAB_NAME, max(3000, tot + 20), 16)
    )
    ws.clear()
    ws.append_row([
        "WK CHoCH -> EOD RETEST + VOLUME -> 4% TARGET |"
        f" {datetime.now(IST).strftime('%d-%b-%Y')}"
    ])
    ws.append_row(cols)
    ws.append_rows(all_rows, value_input_option="USER_ENTERED")
    print(f"✅ Saved backtest log to '{TAB_NAME}'!")
  except Exception as e:
    print(f"❌ Sheet update error: {e}")
else:
  print("⚠️ Is rule ke hisaab se koi trade nahi mili.")
    
