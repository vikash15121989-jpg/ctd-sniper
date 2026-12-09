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
BIG_VOL_MULT = 2.0          # Big green candle volume >= 2.0x 20D avg volume
MID_CONS_WINDOW = 8         # Window after big green candle to check middle consolidation
LOW_CONS_WINDOW = 8         # Window for lower pullback + lower consolidation
MAX_WAIT_BREAKOUT = 8       # Max days after lower consolidation to wait for breakout
MAX_RISK_PCT = 0.10         # Max 10% risk cap from entry to SL
MIN_TURNOVER = 40_000_000   # ₹4 Cr minimum 20D avg turnover
RR_RATIO = 2.0

TAB_NAME = "D_BIGVOL_GREEN_MID_LOW_CONS_BREAKOUT_BT"

print(
    "=== CTD_SNIPER BACKTEST: BIG VOL GREEN -> MIDDLE CONS -> LOWER PULLBACK &"
    " CONS -> BREAKOUT ENTRY ==="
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


def backtest_bigvol_green_cons_breakout(symbol):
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
    if df_d is None or df_d.empty:
      return rows

    if isinstance(df_d.columns, pd.MultiIndex):
      df_d.columns = df_d.columns.get_level_values(0)

    df_d.dropna(subset=["Open", "High", "Low", "Close", "Volume"], inplace=True)
    if df_d.index.tz is not None:
      df_d.index = df_d.index.tz_localize(None)

    min_bars = LOOKBACK_20D + MID_CONS_WINDOW + LOW_CONS_WINDOW + MAX_WAIT_BREAKOUT + 8
    if len(df_d) < min_bars:
      return rows

    df_d["Turnover"] = df_d["Close"] * df_d["Volume"]
    df_d["Avg_Turnover_20D"] = df_d["Turnover"].rolling(window=LOOKBACK_20D).mean()
    df_d["Avg_Vol_20D"] = df_d["Volume"].rolling(window=LOOKBACK_20D).mean()

    opens = df_d["Open"].values.astype(float)
    highs = df_d["High"].values.astype(float)
    lows = df_d["Low"].values.astype(float)
    closes = df_d["Close"].values.astype(float)
    vols = df_d["Volume"].values.astype(float)
    avg_to = df_d["Avg_Turnover_20D"].values.astype(float)
    avg_vol = df_d["Avg_Vol_20D"].values.astype(float)
    dates = df_d.index

    n = len(df_d)
    last_exit_idx = -1
    v_idx = LOOKBACK_20D

    while v_idx < n - (MID_CONS_WINDOW + LOW_CONS_WINDOW + 4):
      if v_idx <= last_exit_idx:
        v_idx += 1
        continue

      d_avg_to = float(avg_to[v_idx])
      d_avg_vol = float(avg_vol[v_idx])
      if (
          np.isnan(d_avg_to)
          or d_avg_to < MIN_TURNOVER
          or np.isnan(d_avg_vol)
          or d_avg_vol <= 0
      ):
        v_idx += 1
        continue

      # 1. Big volume green candle (Close > Open)
      is_green = float(closes[v_idx]) > float(opens[v_idx])
      vol_mult = float(vols[v_idx]) / d_avg_vol
      if not (is_green and vol_mult >= BIG_VOL_MULT):
        v_idx += 1
        continue

      g_high = float(highs[v_idx])
      g_low = float(lows[v_idx])
      if g_high <= g_low:
        v_idx += 1
        continue

      green_mid = 0.5 * (g_high + g_low)
      green_rng = g_high - g_low

      # 2. Consolidation around the middle of the big green candle
      mid_start = v_idx + 1
      mid_end = min(n - LOW_CONS_WINDOW - 3, v_idx + 1 + MID_CONS_WINDOW)
      mid_found_end = None

      for m_end in range(mid_start + 2, mid_end + 1):
        seg_closes = closes[mid_start:m_end]
        seg_highs = highs[mid_start:m_end]
        seg_lows = lows[mid_start:m_end]

        # Closes stay reasonably near the green candle's middle zone
        near_mid = np.all(
            np.abs(seg_closes - green_mid) <= max(green_rng * 0.65, green_mid * 0.06)
        )
        tight_range = (float(np.max(seg_highs)) - float(np.min(seg_lows))) / max(
            1e-6, float(np.min(seg_lows))
        ) <= 0.14
        if near_mid and tight_range:
          mid_found_end = m_end
          break

      if mid_found_end is None:
        v_idx += 1
        continue

      # 3. Pullback lower + consolidation at the lower zone
      # Note: `yfinance` lacks direct NSE delivery %; if custom delivery data is attached,
      # filter for elevated delivery / volume absorption during consolidation.
      low_start = mid_found_end
      low_end_max = min(n - 3, low_start + LOW_CONS_WINDOW)
      cons_break_lvl = None
      cons_low_lvl = None
      cons_end_idx = None

      for c_end in range(low_start + 2, low_end_max + 1):
        pulled_lower = float(np.min(lows[low_start:c_end])) < float(
            np.min(lows[mid_start:mid_found_end])
        )
        if not pulled_lower:
          continue

        sub_highs = highs[low_start:c_end]
        sub_lows = lows[low_start:c_end]
        sub_vols = vols[low_start:c_end]
        sub_avg_vols = avg_vol[low_start:c_end]

        box_h = float(np.max(sub_highs))
        box_l = float(np.min(sub_lows))
        if box_l <= 0 or ((box_h - box_l) / box_l) > 0.14:
          continue

        # Accumulation/volume support proxy during lower consolidation
        valid_vol_mask = (~np.isnan(sub_avg_vols)) & (sub_avg_vols > 0)
        if np.any(valid_vol_mask):
          mean_vol_ratio = float(
              np.mean(sub_vols[valid_vol_mask] / sub_avg_vols[valid_vol_mask])
          )
          if mean_vol_ratio < 0.85:
            continue

        cons_break_lvl = round(box_h, 2)
        cons_low_lvl = round(box_l, 2)
        cons_end_idx = c_end - 1
        break

      if cons_end_idx is None or cons_break_lvl is None or cons_low_lvl is None:
        v_idx += 1
        continue

      # 4. Breakout entry above lower consolidation high (`cons_break_lvl`)
      entry_price = cons_break_lvl
      entry_k = None
      for b in range(cons_end_idx + 1, min(n - 1, cons_end_idx + 1 + MAX_WAIT_BREAKOUT)):
        if b <= last_exit_idx:
          continue
        if np.isnan(float(avg_to[b])) or float(avg_to[b]) < MIN_TURNOVER:
          continue
        if float(highs[b]) >= entry_price:
          entry_k = b
          break

      if entry_k is None:
        v_idx += 1
        continue

      sl_price = round(
          float(np.min(lows[low_start : entry_k + 1])) * 0.997, 2
      )
      if sl_price >= entry_price:
        sl_price = round(cons_low_lvl * 0.995, 2)
      if sl_price >= entry_price:
        sl_price = round(entry_price * 0.97, 2)

      risk_pts = entry_price - sl_price
      if risk_pts <= 0 or (risk_pts / entry_price) > MAX_RISK_PCT:
        v_idx += 1
        continue

      tp_price = round(entry_price + (RR_RATIO * risk_pts), 2)
      entry_dt = dates[entry_k].strftime("%Y-%m-%d")

      trade_closed = False
      for e in range(entry_k + 1, n):
        if float(lows[e]) <= sl_price:
          pnl = round(((sl_price - entry_price) / entry_price) * 100.0, 2)
          rows.append([
              sym_clean,
              entry_dt[:4],
              dates[v_idx].strftime("%Y-%m-%d"),
              round(vol_mult, 2),
              round(green_mid, 2),
              cons_low_lvl,
              entry_price,
              entry_dt,
              dates[e].strftime("%Y-%m-%d"),
              sl_price,
              tp_price,
              "LOSS",
              pnl,
          ])
          last_exit_idx = e
          v_idx = e + 1
          trade_closed = True
          break

        if float(highs[e]) >= tp_price:
          pnl = round(((tp_price - entry_price) / entry_price) * 100.0, 2)
          rows.append([
              sym_clean,
              entry_dt[:4],
              dates[v_idx].strftime("%Y-%m-%d"),
              round(vol_mult, 2),
              round(green_mid, 2),
              cons_low_lvl,
              entry_price,
              entry_dt,
              dates[e].strftime("%Y-%m-%d"),
              sl_price,
              tp_price,
              "WIN",
              pnl,
          ])
          last_exit_idx = e
          v_idx = e + 1
          trade_closed = True
          break

      if not trade_closed:
        v_idx += 1

    return rows
  except Exception:
    return []


# -------------------------------------------------------------
# 2. RUN BACKTEST, PRINT SUMMARY & SAVE TO GOOGLE SHEET
# -------------------------------------------------------------
all_rows = []
for sym in STOCKS:
  all_rows.extend(backtest_bigvol_green_cons_breakout(sym))

if all_rows:
  cols = [
      "Symbol",
      "Year",
      "BigGreen_Date",
      "Vol_Mult_20D",
      "Green_Mid_50Pct",
      "Low_Cons_Base",
      "Entry_Breakout",
      "Entry_Date",
      "Exit_Date",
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
  print(
      " BIG VOL GREEN -> MIDDLE CONS -> LOWER PULLBACK & CONS -> BREAKOUT"
  )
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
        else sh.add_worksheet(TAB_NAME, max(3000, tot + 20), 14)
    )
    ws.clear()
    ws.append_row([
        "BIG VOL GREEN -> MIDDLE CONS -> LOWER PULLBACK & CONS -> BREAKOUT |"
        f" {datetime.now(IST).strftime('%d-%b-%Y')}"
    ])
    ws.append_row(cols)
    ws.append_rows(all_rows, value_input_option="USER_ENTERED")
    print(f"✅ Saved backtest log to '{TAB_NAME}'!")
  except Exception as e:
    print(f"❌ Sheet update error: {e}")
else:
  print("⚠️ Koi trade nahi mili.")
    
