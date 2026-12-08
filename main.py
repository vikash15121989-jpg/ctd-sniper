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
CROSS_LOOKBACK = 3
MAX_EMA_DIST_PCT = 0.030  # Within 3.0% of 20-EMA during consolidation
WK_SWING_LEFT = 3
WK_SWING_RIGHT = 3
MIN_TURNOVER = 40_000_000  # ₹4 Cr minimum 20D avg turnover
ENTRY_WAIT_DAYS = 5  # Max sessions to wait for 10D high breakout after vol spike
RR_RATIO = 2.0

TAB_A = "BT_POCKET_10CROSS20"
TAB_B = "BT_POCKET_10GT20"

print("=== CTD_SNIPER BACKTEST: PRE-BREAKOUT VOL (>10D VOL, HIGH < 10D HIGH) -> ENTRY AT 10D HIGH ===")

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


def step1_weekly_bullish_choch_3lr(
    df_w, target_dt, left=WK_SWING_LEFT, right=WK_SWING_RIGHT
):
  if df_w is None or df_w.empty:
    return False, None, None

  past_w = df_w[df_w.index <= target_dt]
  min_w_bars = left + right + 3
  if len(past_w) < min_w_bars:
    return False, None, None

  w_highs = past_w["High"].values.astype(float)
  w_closes = past_w["Close"].values.astype(float)
  w_dates = past_w.index

  pivot_highs = []
  end_idx = len(past_w) - right
  for idx in range(left, end_idx):
    h_val = w_highs[idx]
    left_ok = all(h_val > w_highs[idx - l] for l in range(1, left + 1))
    right_ok = all(h_val >= w_highs[idx + r] for r in range(1, right + 1))
    if left_ok and right_ok:
      pivot_highs.append((idx, h_val))

  if len(pivot_highs) < 2:
    return False, None, None

  prev_swing_high = pivot_highs[-2][1]
  last_swing_idx, last_swing_high = pivot_highs[-1]

  if last_swing_high > prev_swing_high * 1.02:
    return False, None, None

  for w_i in range(last_swing_idx + 1, len(past_w)):
    if w_closes[w_i] > last_swing_high:
      return True, round(last_swing_high, 2), w_dates[w_i]

  return False, None, None


def is_ema20_consolidating(
    closes,
    ema20s,
    k,
    slow_ema=SLOW_EMA,
    cons_lookback=CONS_LOOKBACK,
    max_dist=MAX_EMA_DIST_PCT,
):
  cons_start = max(slow_ema, k - cons_lookback)
  if cons_start >= k:
    return False

  for j in range(cons_start, k):
    e20_j = float(ema20s[j])
    c_j = float(closes[j])
    if np.isnan(e20_j) or e20_j <= 0:
      return False
    if abs(c_j - e20_j) / e20_j > max_dist:
      return False
  return True


def is_ema10_crossing_ema20(ema10s, ema20s, k, lookback=CROSS_LOOKBACK):
  if k < 1:
    return False
  curr_10 = float(ema10s[k])
  curr_20 = float(ema20s[k])
  if np.isnan(curr_10) or np.isnan(curr_20) or curr_10 <= curr_20:
    return False

  start_idx = max(0, k - lookback)
  for j in range(start_idx, k):
    e10_j = float(ema10s[j])
    e20_j = float(ema20s[j])
    if not np.isnan(e10_j) and not np.isnan(e20_j) and e10_j <= e20_j:
      return True
  return False


def simulate_delayed_breakout_and_exit(
    highs, lows, dates, sig_k, target_entry, sl_price, tp_price, wait_days=ENTRY_WAIT_DAYS
):
  """
    After signal day `sig_k` (where vol > 10D max & high < 10D max), waits up to
    `wait_days` sessions for price to cross `target_entry` (10D max high).
    Invalidates if `sl_price` is breached before trigger. Once triggered,
    simulates 1:2 RR exit.
    """
  n = len(highs)
  max_wait_idx = min(n, sig_k + 1 + wait_days)
  entry_k = None

  for m in range(sig_k + 1, max_wait_idx):
    if float(lows[m]) <= sl_price:
      return None, None, None, None, -1
    if float(highs[m]) >= target_entry:
      entry_k = m
      break

  if entry_k is None:
    return None, None, None, None, -1

  entry_dt_str = dates[entry_k].strftime("%Y-%m-%d")

  # Check exit starting from the bar after entry_k (or same bar if high >= tp after trigger)
  for e in range(entry_k + 1, n):
    if float(lows[e]) <= sl_price:
      pnl = round(((sl_price - target_entry) / target_entry) * 100.0, 2)
      return entry_dt_str, dates[e].strftime("%Y-%m-%d"), "LOSS", pnl, e
    if float(highs[e]) >= tp_price:
      pnl = round(((tp_price - target_entry) / target_entry) * 100.0, 2)
      return entry_dt_str, dates[e].strftime("%Y-%m-%d"), "WIN", pnl, e

  return None, None, None, None, -1


def backtest_both_pocket_modes(symbol):
  rows_cross = []
  rows_gt20 = []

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
    df_w = yf.download(
        ticker,
        start="2015-01-01",
        interval="1wk",
        auto_adjust=False,
        progress=False,
        threads=False,
    )

    if df_d is None or df_d.empty or df_w is None or df_w.empty:
      return rows_cross, rows_gt20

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

    min_bars = SLOW_EMA + LOOKBACK_10D + CONS_LOOKBACK + ENTRY_WAIT_DAYS + 2
    if len(df_d) < min_bars or len(df_w) < (WK_SWING_LEFT + WK_SWING_RIGHT + 3):
      return rows_cross, rows_gt20

    df_d["EMA_10"] = df_d["Close"].ewm(span=FAST_EMA, adjust=False).mean()
    df_d["EMA_20"] = df_d["Close"].ewm(span=SLOW_EMA, adjust=False).mean()
    df_d["Turnover"] = df_d["Close"] * df_d["Volume"]
    df_d["Avg_Turnover_20D"] = df_d["Turnover"].rolling(window=20).mean()

    highs = df_d["High"].values
    lows = df_d["Low"].values
    closes = df_d["Close"].values
    vols = df_d["Volume"].values
    ema10s = df_d["EMA_10"].values
    ema20s = df_d["EMA_20"].values
    avg_to = df_d["Avg_Turnover_20D"].values
    dates = df_d.index

    last_exit_cross = -1
    last_exit_gt20 = -1
    start_k = max(SLOW_EMA, LOOKBACK_10D + 1)

    for k in range(start_k, len(df_d) - 2):
      if k <= last_exit_cross and k <= last_exit_gt20:
        continue

      d_avg_to = float(avg_to[k])
      d_ema10 = float(ema10s[k])
      d_ema20 = float(ema20s[k])
      if np.isnan(d_avg_to) or d_avg_to < MIN_TURNOVER:
        continue
      if np.isnan(d_ema10) or np.isnan(d_ema20) or d_ema20 <= 0:
        continue

      # Base alignment required in both: 10-EMA > 20-EMA
      if d_ema10 <= d_ema20:
        continue

      # Weekly Bullish CHoCH (3L/3R)
      choch_ok, choch_lvl, choch_wk_dt = step1_weekly_bullish_choch_3lr(
          df_w, dates[k]
      )
      if not choch_ok or dates[k] < choch_wk_dt:
        continue

      # 20-EMA consolidation over prior 5 bars
      if not is_ema20_consolidating(closes, ema20s, k):
        continue

      prev_10d_highs = highs[k - LOOKBACK_10D : k]
      prev_10d_vols = vols[k - LOOKBACK_10D : k]
      if len(prev_10d_highs) < LOOKBACK_10D or len(prev_10d_vols) < LOOKBACK_10D:
        continue

      max_high_10d = float(np.max(prev_10d_highs))
      max_vol_10d = float(np.max(prev_10d_vols))

      d_high = float(highs[k])
      d_low = float(lows[k])
      d_close = float(closes[k])
      d_vol = float(vols[k])

      # KEY CONDITION: Volume > 10D max volume, BUT today's high < 10D max high
      if d_vol <= max_vol_10d or d_high >= max_high_10d or d_close <= d_ema20:
        continue

      entry_price = round(max_high_10d, 2)
      recent_low = float(np.min(lows[k - LOOKBACK_10D : k + 1]))
      sl_price = round(min(d_low, recent_low, entry_price * 0.985), 2)
      if sl_price >= entry_price:
        sl_price = round(entry_price * 0.98, 2)

      risk_pts = entry_price - sl_price
      if risk_pts <= 0:
        continue

      tp_price = round(entry_price + (RR_RATIO * risk_pts), 2)
      vol_mult = round(d_vol / max_vol_10d, 2) if max_vol_10d > 0 else 0.0
      sig_dt_str = dates[k].strftime("%Y-%m-%d")

      # Test B: 10-EMA > 20-EMA
      if k > last_exit_gt20:
        e_dt, x_dt, res, pnl, ex_idx = simulate_delayed_breakout_and_exit(
            highs, lows, dates, k, entry_price, sl_price, tp_price
        )
        if res is not None:
          last_exit_gt20 = ex_idx
          rows_gt20.append({
              "Symbol": sym_clean,
              "Year": e_dt[:4],
              "Vol_Spike_Date": sig_dt_str,
              "Entry_Date": e_dt,
              "Exit_Date": x_dt,
              "Wk_CHoCH_Lvl": choch_lvl,
              "Entry_10D_High": entry_price,
              "SL_Price": sl_price,
              "TP_Price": tp_price,
              "Vol_vs_10DMax": vol_mult,
              "Result": res,
              "PnL_%": pnl,
          })

      # Test A: 10-EMA Crosses 20-EMA
      if k > last_exit_cross and is_ema10_crossing_ema20(ema10s, ema20s, k):
        e_dt, x_dt, res, pnl, ex_idx = simulate_delayed_breakout_and_exit(
            highs, lows, dates, k, entry_price, sl_price, tp_price
        )
        if res is not None:
          last_exit_cross = ex_idx
          rows_cross.append({
              "Symbol": sym_clean,
              "Year": e_dt[:4],
              "Vol_Spike_Date": sig_dt_str,
              "Entry_Date": e_dt,
              "Exit_Date": x_dt,
              "Wk_CHoCH_Lvl": choch_lvl,
              "Entry_10D_High": entry_price,
              "SL_Price": sl_price,
              "TP_Price": tp_price,
              "Vol_vs_10DMax": vol_mult,
              "Result": res,
              "PnL_%": pnl,
          })

    return rows_cross, rows_gt20
  except Exception:
    return rows_cross, rows_gt20


def print_and_save_summary(title, tab_name, rows):
  if not rows:
    print(f"⚠️ {title}: Koi trade nahi mili.")
    return

  df_all = pd.DataFrame(rows)
  tot = len(df_all)
  w = len(df_all[df_all["Result"] == "WIN"])
  l = len(df_all[df_all["Result"] == "LOSS"])
  wr = round((w / tot) * 100, 2)
  pnl = round(df_all["PnL_%"].sum(), 2)
  num_years = max(1, df_all["Year"].nunique())
  avg_yr = round(tot / num_years, 1)

  print("\n===========================================================")
  print(f" {title}")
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
        sh.worksheet(tab_name)
        if tab_name in titles
        else sh.add_worksheet(tab_name, max(2000, tot + 20), 14)
    )
    ws.clear()
    ws.append_row([f"{title} | {datetime.now(IST).strftime('%d-%b-%Y')}"])
    ws.append_row([
        "Symbol",
        "Year",
        "Vol Spike Date",
        "Entry Date",
        "Exit Date",
        "Weekly CHoCH Level",
        "Entry (10D High)",
        "SL Price",
        "TP Price",
        "Vol vs 10D Max",
        "Result",
        "PnL %",
    ])
    ws.append_rows(df_all.values.tolist(), value_input_option="USER_ENTERED")
    print(f"✅ Saved to '{tab_name}'!")
  except Exception as e:
    print(f"❌ Sheet error ({tab_name}): {e}")


# -------------------------------------------------------------
# 2. RUN BOTH BACKTESTS IN ONE PASS
# -------------------------------------------------------------
all_cross = []
all_gt20 = []

for sym in STOCKS:
  r_cross, r_gt20 = backtest_both_pocket_modes(sym)
  all_cross.extend(r_cross)
  all_gt20.extend(r_gt20)

print_and_save_summary(
    "TEST A: WK CHoCH + 20EMA CONS + 10EMA CROSS 20EMA + (>10D VOL & HIGH < 10D HIGH) -> 10D HIGH ENTRY",
    TAB_A,
    all_cross,
)

print_and_save_summary(
    "TEST B: WK CHoCH + 20EMA CONS + 10EMA > 20EMA + (>10D VOL & HIGH < 10D HIGH) -> 10D HIGH ENTRY",
    TAB_B,
    all_gt20,
)
