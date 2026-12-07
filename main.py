from datetime import datetime
import json
import os
import gspread
import numpy as np
import pandas as pd
import pytz
import yfinance as yf

IST = pytz.timezone("Asia/Kolkata")
MA_PERIOD = 20
LOOKBACK_10D = 10
CONS_LOOKBACK = 5
MAX_MA_DIST_PCT = 0.035
MIN_TURNOVER = 30_000_000  # ₹3 Cr minimum 20D avg turnover for strong liquidity
RR_RATIO = 2.0

print(
    "=== CTD_SNIPER BACKTEST: 20-MA CONS + >10D MAX VOL + EXACT 10D HIGH"
    " (₹3CR LIQ) ==="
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


def backtest_ma20_cons_10d_exact_high_liq(
    symbol,
    ma_period=MA_PERIOD,
    lookback_10d=LOOKBACK_10D,
    cons_lookback=CONS_LOOKBACK,
    max_ma_dist_pct=MAX_MA_DIST_PCT,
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
    min_bars = ma_period + lookback_10d + cons_lookback + 2
    if len(df_d) < min_bars:
      return rows

    df_d["SMA_20"] = df_d["Close"].rolling(window=ma_period).mean()
    df_d["Turnover"] = df_d["Close"] * df_d["Volume"]
    df_d["Avg_Turnover_20D"] = df_d["Turnover"].rolling(window=20).mean()

    opens = df_d["Open"].values
    highs = df_d["High"].values
    lows = df_d["Low"].values
    closes = df_d["Close"].values
    vols = df_d["Volume"].values
    sma20s = df_d["SMA_20"].values
    avg_to = df_d["Avg_Turnover_20D"].values
    dates = df_d.index

    last_exit_idx = -1

    for k in range(max(ma_period, lookback_10d + 1), len(df_d)):
      if k <= last_exit_idx:
        continue

      d_avg_to = float(avg_to[k])
      d_sma20 = float(sma20s[k])
      if np.isnan(d_avg_to) or d_avg_to < min_turnover:
        continue
      if np.isnan(d_sma20) or d_sma20 <= 0:
        continue

      cons_start = max(ma_period, k - cons_lookback)
      if cons_start >= k:
        continue

      consolidating = True
      for j in range(cons_start, k):
        s_j = float(sma20s[j])
        c_j = float(closes[j])
        if np.isnan(s_j) or s_j <= 0:
          consolidating = False
          break
        if abs(c_j - s_j) / s_j > max_ma_dist_pct:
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

      if d_high < max_high_10d or d_vol <= max_vol_10d:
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
        avg_to_cr = round(d_avg_to / 10_000_000, 2)
        rows.append({
            "Symbol": sym_clean,
            "Year": dates[k].strftime("%Y"),
            "Signal": bull_sig,
            "Avg_TO_Cr": avg_to_cr,
            "SMA_20": round(d_sma20, 2),
            "Exact_10D_High": entry_price,
            "Close_Price": round(d_close, 2),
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
      backtest_ma20_cons_10d_exact_high_liq(
          sym,
          ma_period=MA_PERIOD,
          lookback_10d=LOOKBACK_10D,
          cons_lookback=CONS_LOOKBACK,
          max_ma_dist_pct=MAX_MA_DIST_PCT,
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
  print(" 20-MA CONS + >10D MAX VOL + EXACT 10D HIGH (₹3CR LIQ)")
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

  tab_name = "MA20_CONS_10D_EXACT_HIGH_LIQ_BT"
  try:
    ws = (
        sh.worksheet(tab_name)
        if tab_name in [x.title for x in sh.worksheets()]
        else sh.add_worksheet(tab_name, 5000, 16)
    )
    ws.clear()
    ws.append_row([
        "20-MA CONS + >10D MAX VOL + EXACT 10D HIGH (₹3CR LIQ) |"
        f" {datetime.now(IST).strftime('%d-%b-%Y')}"
    ])
    ws.append_row([
        "Symbol",
        "Year",
        "Signal",
        "Avg TO (₹ Cr)",
        "SMA 20",
        "Exact 10D High (Entry)",
        "Close Price",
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
    
