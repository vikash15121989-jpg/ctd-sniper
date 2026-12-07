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
MAX_EMA_DIST_PCT = 0.035
FVG_LOOKBACK = 15
FVG_PROXIMITY_PCT = 0.015
MIN_TURNOVER = 30_000_000  # ₹3 Cr
RR_RATIO = 2.0

print(
    "=== CTD_SNIPER BACKTEST: 20-EMA CONS + 10EMA>20EMA + FVG + >10D VOL +"
    " CLOSE>20EMA + EXACT 10D HIGH ==="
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
  print(
      f"✅ Loaded {len(STOCKS)} equity stocks (filtered out"
      " ETFs/indices/invalid)."
  )
except Exception as e:
  print(f"❌ Google Sheet Connection Error: {e}")
  STOCKS = []


def get_bullish_signal(
    prev_o, prev_h, prev_l, prev_c, curr_o, curr_h, curr_l, curr_c
):
  total_range = curr_h - curr_l
  if total_range <= 1e-9 or curr_c <= 0:
    return ""

  body = abs(curr_c - curr_o)
  lower_wick = min(curr_o, curr_c) - curr_l
  upper_wick = curr_h - max(curr_o, curr_c)
  is_green = curr_c > curr_o

  if (
      prev_c < prev_o
      and is_green
      and min(curr_o, curr_c) <= min(prev_o, prev_c)
      and max(curr_o, curr_c) >= max(prev_o, prev_c)
  ):
    return "BULLISH_ENGULFING"

  if (
      curr_c >= curr_o
      and (body / curr_c) >= 0.003
      and lower_wick >= 1.8 * body
      and upper_wick <= 0.4 * body
  ):
    return "HAMMER"

  if (
      is_green
      and (body / total_range) >= 0.45
      and ((curr_c - curr_l) / total_range) >= 0.65
  ):
    return "BULLISH_GREEN"

  return ""


def is_near_bullish_fvg(
    highs,
    lows,
    idx,
    d_low,
    d_high,
    d_close,
    lookback=FVG_LOOKBACK,
    tol=FVG_PROXIMITY_PCT,
):
  start_m = max(2, idx - lookback)
  for m in range(start_m, idx):
    fvg_bottom = float(highs[m - 2])
    fvg_top = float(lows[m])
    if fvg_top > fvg_bottom and fvg_bottom > 0:
      zone_low = fvg_bottom * (1.0 - tol)
      zone_high = fvg_top * (1.0 + tol)
      overlaps_or_near = (d_low <= zone_high) and (d_high >= zone_low)
      close_near = zone_low <= d_close <= zone_high
      if overlaps_or_near or close_near:
        return True, round(fvg_bottom, 2), round(fvg_top, 2)
  return False, None, None


def simulate_exit(sub, start_k, entry_price, sl_price, tp_price):
  highs = sub["High"].values
  lows = sub["Low"].values
  dates = sub.index

  for k in range(start_k + 1, len(sub)):
    d_low = float(lows[k])
    d_high = float(highs[k])
    curr_dt = dates[k]

    if d_low <= sl_price:
      pnl = ((sl_price - entry_price) / entry_price) * 100.0
      return "LOSS", curr_dt.strftime("%Y-%m-%d"), round(pnl, 2)

    if d_high >= tp_price:
      pnl = ((tp_price - entry_price) / entry_price) * 100.0
      return "WIN", curr_dt.strftime("%Y-%m-%d"), round(pnl, 2)

  return None, None, None


def backtest_ema10_gt_ema20_fvg_10d(
    symbol,
    fast_ema=FAST_EMA,
    slow_ema=SLOW_EMA,
    lookback_10d=LOOKBACK_10D,
    cons_lookback=CONS_LOOKBACK,
    max_ema_dist_pct=MAX_EMA_DIST_PCT,
    rr_ratio=RR_RATIO,
    min_turnover=MIN_TURNOVER,
):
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
    min_bars = slow_ema + lookback_10d + cons_lookback + 2
    if len(df_d) < min_bars:
      return rows

    df_d["EMA_10"] = df_d["Close"].ewm(span=fast_ema, adjust=False).mean()
    df_d["EMA_20"] = df_d["Close"].ewm(span=slow_ema, adjust=False).mean()
    df_d["Turnover"] = df_d["Close"] * df_d["Volume"]
    df_d["Avg_Turnover_20D"] = df_d["Turnover"].rolling(window=20).mean()

    opens = df_d["Open"].values
    highs = df_d["High"].values
    lows = df_d["Low"].values
    closes = df_d["Close"].values
    vols = df_d["Volume"].values
    ema10s = df_d["EMA_10"].values
    ema20s = df_d["EMA_20"].values
    avg_to = df_d["Avg_Turnover_20D"].values
    dates = df_d.index

    last_exit_idx = -1
    start_k = max(slow_ema, lookback_10d + 1)

    for k in range(start_k, len(df_d)):
      if k <= last_exit_idx:
        continue

      d_avg_to = float(avg_to[k])
      d_ema10 = float(ema10s[k])
      d_ema20 = float(ema20s[k])
      if np.isnan(d_avg_to) or d_avg_to < min_turnover:
        continue
      if np.isnan(d_ema10) or np.isnan(d_ema20) or d_ema20 <= 0:
        continue

      # 1. 10-EMA > 20-EMA
      if d_ema10 <= d_ema20:
        continue

      # 2. Consolidation near 20-EMA over prior `cons_lookback` days
      cons_start = max(slow_ema, k - cons_lookback)
      if cons_start >= k:
        continue

      consolidating = True
      for j in range(cons_start, k):
        e20_j = float(ema20s[j])
        c_j = float(closes[j])
        if np.isnan(e20_j) or e20_j <= 0:
          consolidating = False
          break
        if abs(c_j - e20_j) / e20_j > max_ema_dist_pct:
          consolidating = False
          break
      if not consolidating:
        continue

      prev_10d_highs = highs[k - lookback_10d : k]
      prev_10d_vols = vols[k - lookback_10d : k]
      if len(prev_10d_highs) < lookback_10d or len(prev_10d_vols) < lookback_10d:
        continue

      max_high_10d = float(np.max(prev_10d_highs))
      max_vol_10d = float(np.max(prev_10d_vols))

      d_open = float(opens[k])
      d_high = float(highs[k])
      d_low = float(lows[k])
      d_close = float(closes[k])
      d_vol = float(vols[k])

      # 3. Volume > 10D max volume, close > 20-EMA, and exact 10D high reached
      if d_vol <= max_vol_10d or d_close <= d_ema20 or d_high < max_high_10d:
        continue

      # 4. Near bullish Fair Value Gap
      near_fvg, fvg_low, fvg_top = is_near_bullish_fvg(
          highs, lows, k, d_low, d_high, d_close
      )
      if not near_fvg:
        continue

      bull_sig = get_bullish_signal(
          float(opens[k - 1]),
          float(highs[k - 1]),
          float(lows[k - 1]),
          float(closes[k - 1]),
          d_open,
          d_high,
          d_low,
          d_close,
      )
      if not bull_sig:
        continue

      entry_price = round(max_high_10d, 2)
      recent_low = float(np.min(lows[k - lookback_10d : k + 1]))
      sl_price = round(min(d_low, recent_low, entry_price * 0.985), 2)
      if sl_price >= entry_price:
        sl_price = round(entry_price * 0.98, 2)

      risk_pts = entry_price - sl_price
      if risk_pts <= 0:
        continue

      tp_price = round(entry_price + (rr_ratio * risk_pts), 2)
      res, exit_dt, pnl = simulate_exit(df_d, k, entry_price, sl_price, tp_price)
      if res is not None:
        exit_idx = int(np.where(dates.strftime("%Y-%m-%d") == exit_dt)[0][0])
        last_exit_idx = exit_idx
        vol_vs_10d = round(d_vol / max_vol_10d, 2) if max_vol_10d > 0 else 0.0
        rows.append({
            "Symbol": sym_clean,
            "Year": dates[k].strftime("%Y"),
            "Signal": bull_sig,
            "FVG_Zone": f"{fvg_low}-{fvg_top}",
            "EMA_10": round(d_ema10, 2),
            "EMA_20": round(d_ema20, 2),
            "Close_Price": round(d_close, 2),
            "Exact_10D_High": entry_price,
            "Vol_vs_10DMax": vol_vs_10d,
            "Entry_Date": dates[k].strftime("%Y-%m-%d"),
            "Exit_Date": exit_dt,
            "SL_Price": sl_price,
            "TP_Price": tp_price,
            "Result": res,
            "PnL_%": pnl,
        })

    return rows
  except Exception:
    return []


# -------------------------------------------------------------
# 2. RUN BACKTEST, PRINT SUMMARY & SAVE TO GOOGLE SHEET
# -------------------------------------------------------------
all_rows = []
for sym in STOCKS:
  all_rows.extend(
      backtest_ema10_gt_ema20_fvg_10d(
          sym,
          fast_ema=FAST_EMA,
          slow_ema=SLOW_EMA,
          lookback_10d=LOOKBACK_10D,
          cons_lookback=CONS_LOOKBACK,
          max_ema_dist_pct=MAX_EMA_DIST_PCT,
          rr_ratio=RR_RATIO,
          min_turnover=MIN_TURNOVER,
      )
  )

if all_rows:
  df_all = pd.DataFrame(all_rows)
  tot = len(df_all)
  w = len(df_all[df_all["Result"] == "WIN"])
  l = len(df_all[df_all["Result"] == "LOSS"])
  wr = round((w / tot) * 100, 2)
  pnl = round(df_all["PnL_%"].sum(), 2)

  print("\n===========================================================")
  print(" 20-EMA CONS + 10EMA>20EMA + FVG + >10D VOL + CLOSE>20EMA + 10D HIGH")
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
      f" OVERALL | Trades: {tot:<4} | Wins: {w:<4} | Losses: {l:<4} |"
      f" Win Rate: {wr:>6}% | PnL: {pnl:>8}%"
  )
  print("===========================================================")

  tab_name = "EMA10_GT_EMA20_FVG_10D_BT"
  try:
    ws = (
        sh.worksheet(tab_name)
        if tab_name in [x.title for x in sh.worksheets()]
        else sh.add_worksheet(tab_name, 5000, 16)
    )
    ws.clear()
    ws.append_row([
        "20-EMA CONS + 10EMA>20EMA + FVG + >10D VOL + CLOSE>20EMA + 10D HIGH"
        f" | {datetime.now(IST).strftime('%d-%b-%Y')}"
    ])
    ws.append_row([
        "Symbol",
        "Year",
        "Signal",
        "FVG Zone",
        "EMA 10",
        "EMA 20",
        "Close Price",
        "Exact 10D High (Entry)",
        "Vol vs 10D Max",
        "Entry Date",
        "Exit Date",
        "SL Price",
        "TP Price",
        "Result",
        "PnL %",
    ])
    ws.append_rows(df_all.values.tolist(), value_input_option="USER_ENTERED")
    print(f"✅ Saved backtest log to '{tab_name}'!")
  except Exception as e:
    print(f"❌ Sheet update error: {e}")
else:
  print("⚠️ Koi trade nahi mili.")
    
