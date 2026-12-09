from datetime import datetime
import json
import os
import gspread
import numpy as np
import pandas as pd
import pytz
import yfinance as yf

IST = pytz.timezone("Asia/Kolkata")
EMA_FAST = 10
EMA_SLOW = 20
LOOKBACK_20D = 20
CONS_MIN_BARS = 4            # Minimum consolidation bars around 20-EMA
CONS_SEARCH_DAYS = 25        # Max window after CHoCH break for consolidation + turn-up
EMA20_PROX_PCT = 0.03        # Price stays within ±3% of 20-EMA during consolidation
MAX_RISK_PCT = 0.08          # Max 8% risk cap from entry to SL
MAX_GAP_OPEN_PCT = 0.03      # Skip if next-day open gaps >3% above signal close
SLIPPAGE_PCT = 0.0015        # 0.15% conservative execution slippage
WK_SWING_LEFT = 3
WK_SWING_RIGHT = 3
MIN_TURNOVER = 40_000_000    # ₹4 Cr minimum 20D avg turnover
RR_RATIO = 2.0

TAB_NAME = "WK_CHOCH3_EMA20_CONS_EMA10_TURN_OPEN_BT"

print(
    "=== CTD_SNIPER LIVE-FEEL BACKTEST: WK CHoCH -> 20-EMA CONSOLIDATION +"
    " 10-EMA CROSS DOWN & TURN UP -> 20-EMA CLOSE -> NEXT-DAY OPEN ENTRY ==="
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


def get_weekly_choch_level(
    df_w, target_dt, left=WK_SWING_LEFT, right=WK_SWING_RIGHT
):
  if df_w is None or df_w.empty:
    return None, None

  past_w = df_w[df_w.index <= target_dt]
  min_w_bars = left + right + 3
  if len(past_w) < min_w_bars:
    return None, None

  w_highs = past_w["High"].values.astype(float)
  w_dates = past_w.index

  pivot_highs = []
  end_idx = len(past_w) - right
  for idx in range(left, end_idx):
    h_val = w_highs[idx]
    left_ok = all(h_val > w_highs[idx - l] for l in range(1, left + 1))
    right_ok = all(h_val >= w_highs[idx + r] for r in range(1, right + 1))
    if left_ok and right_ok:
      pivot_highs.append((idx, float(h_val), w_dates[idx]))

  if len(pivot_highs) < 2:
    return None, None

  prev_h = pivot_highs[-2][1]
  last_h = pivot_highs[-1][1]
  last_dt = pivot_highs[-1][2]

  if last_h > prev_h * 1.02:
    return None, None

  return round(last_h, 2), last_dt


def simulate_next_open_trade(
    opens,
    highs,
    lows,
    closes,
    dates,
    sig_idx,
    base_sl,
):
  """
    Live-feel execution on next day's open (`sig_idx + 1`):
    - Enters at `opens[sig_idx + 1]` + slippage.
    - Checks same-day SL hit on entry day itself.
    - Simulates 1:2 RR exit on subsequent sessions.
    """
  n = len(highs)
  entry_k = sig_idx + 1
  if entry_k >= n - 1:
    return None

  sig_close = float(closes[sig_idx])
  next_open = float(opens[entry_k])

  if next_open <= base_sl:
    return None
  if (next_open - sig_close) / sig_close > MAX_GAP_OPEN_PCT:
    return None

  fill_price = round(next_open * (1.0 + SLIPPAGE_PCT), 2)
  effective_sl = round(base_sl * (1.0 - SLIPPAGE_PCT), 2)

  if effective_sl >= fill_price:
    return None

  risk_pts = fill_price - effective_sl
  if risk_pts <= 0 or (risk_pts / fill_price) > MAX_RISK_PCT:
    return None

  effective_tp = round(fill_price + (RR_RATIO * risk_pts), 2)
  entry_dt = dates[entry_k].strftime("%Y-%m-%d")

  # Same-day SL check on entry bar
  if float(lows[entry_k]) <= effective_sl:
    pnl = round(((effective_sl - fill_price) / fill_price) * 100.0, 2)
    return (
        entry_dt,
        entry_dt,
        fill_price,
        effective_sl,
        effective_tp,
        "LOSS",
        pnl,
        entry_k,
    )

  for e in range(entry_k + 1, n):
    e_low = float(lows[e])
    e_high = float(highs[e])

    if e_low <= effective_sl:
      pnl = round(((effective_sl - fill_price) / fill_price) * 100.0, 2)
      return (
          entry_dt,
          dates[e].strftime("%Y-%m-%d"),
          fill_price,
          effective_sl,
          effective_tp,
          "LOSS",
          pnl,
          e,
      )

    if e_high >= effective_tp:
      pnl = round(((effective_tp - fill_price) / fill_price) * 100.0, 2)
      return (
          entry_dt,
          dates[e].strftime("%Y-%m-%d"),
          fill_price,
          effective_sl,
          effective_tp,
          "WIN",
          pnl,
          e,
      )

  return None


def backtest_ema20_cons_ema10_turn(symbol):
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
    df_w = yf.download(
        ticker,
        start="2015-01-01",
        interval="1wk",
        auto_adjust=False,
        progress=False,
        threads=False,
    )

    if df_d is None or df_d.empty or df_w is None or df_w.empty:
      return rows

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

    min_bars = LOOKBACK_20D + CONS_SEARCH_DAYS + 8
    if len(df_d) < min_bars or len(df_w) < (WK_SWING_LEFT + WK_SWING_RIGHT + 3):
      return rows

    df_d["EMA_10"] = df_d["Close"].ewm(span=EMA_FAST, adjust=False).mean()
    df_d["EMA_20"] = df_d["Close"].ewm(span=EMA_SLOW, adjust=False).mean()
    df_d["Turnover"] = df_d["Close"] * df_d["Volume"]
    df_d["Avg_Turnover_20D"] = df_d["Turnover"].rolling(window=LOOKBACK_20D).mean()

    opens = df_d["Open"].values.astype(float)
    highs = df_d["High"].values.astype(float)
    lows = df_d["Low"].values.astype(float)
    closes = df_d["Close"].values.astype(float)
    ema10s = df_d["EMA_10"].values.astype(float)
    ema20s = df_d["EMA_20"].values.astype(float)
    avg_to = df_d["Avg_Turnover_20D"].values.astype(float)
    dates = df_d.index

    last_exit_idx = -1
    k = LOOKBACK_20D

    while k < len(df_d) - CONS_MIN_BARS - 3:
      if k <= last_exit_idx:
        k += 1
        continue

      d_avg_to = float(avg_to[k])
      if np.isnan(d_avg_to) or d_avg_to < MIN_TURNOVER:
        k += 1
        continue

      choch_lvl, choch_wk_dt = get_weekly_choch_level(df_w, dates[k])
      if choch_lvl is None or dates[k] < choch_wk_dt:
        k += 1
        continue

      # 1. Daily close break above Weekly CHoCH level
      if not (closes[k - 1] <= choch_lvl and closes[k] > choch_lvl):
        k += 1
        continue

      break_dt_str = dates[k].strftime("%Y-%m-%d")
      trade_found = False
      search_end = min(len(df_d) - 2, k + 1 + CONS_SEARCH_DAYS)

      # 2. Scan post-breakout bars for 20-EMA consolidation + 10-EMA cross down + 10-EMA turn up + 20-EMA close
      for r in range(k + CONS_MIN_BARS, search_end):
        if r <= last_exit_idx:
          continue
        r_avg_to = float(avg_to[r])
        if np.isnan(r_avg_to) or r_avg_to < MIN_TURNOVER:
          continue

        # Consolidation window [r - CONS_MIN_BARS : r]
        win_closes = closes[r - CONS_MIN_BARS : r]
        win_ema10 = ema10s[r - CONS_MIN_BARS : r]
        win_ema20 = ema20s[r - CONS_MIN_BARS : r]

        # Price consolidated near 20-EMA
        near_ema20 = np.all(
            np.abs(win_closes - win_ema20) / win_ema20 <= EMA20_PROX_PCT
        )
        if not near_ema20:
          continue

        # 10-EMA had crossed below 20-EMA during pullback/consolidation
        had_bearish_ema_cross = np.any(win_ema10 < win_ema20)
        if not had_bearish_ema_cross:
          continue

        # Now on bar `r`: 10-EMA has turned upward (rising slope)
        ema10_turning_up = (ema10s[r] > ema10s[r - 1]) and (
            (ema10s[r] - ema10s[r - 1]) > (ema10s[r - 1] - ema10s[r - 2])
        )
        if not ema10_turning_up:
          continue

        # Price crosses above 20-EMA and closes above 20-EMA (and above 10-EMA)
        crossed_above_ema20 = (closes[r - 1] <= ema20s[r - 1]) and (
            closes[r] > ema20s[r]
        )
        closed_strong = (closes[r] > ema20s[r]) and (closes[r] > ema10s[r]) and (
            closes[r] > opens[r]
        )
        if not (crossed_above_ema20 and closed_strong):
          continue

        # SL below consolidation swing low
        cons_low = float(np.min(lows[r - CONS_MIN_BARS : r + 1]))
        base_sl = round(cons_low * 0.998, 2)

        outcome = simulate_next_open_trade(
            opens, highs, lows, closes, dates, r, base_sl
        )
        if outcome is not None:
          (
              entry_dt,
              exit_dt,
              fill_px,
              eff_sl,
              eff_tp,
              res,
              pnl,
              ex_idx,
          ) = outcome
          last_exit_idx = ex_idx
          rows.append([
              sym_clean,
              entry_dt[:4],
              choch_lvl,
              round(float(ema10s[r]), 2),
              round(float(ema20s[r]), 2),
              break_dt_str,
              dates[r].strftime("%Y-%m-%d"),
              round(float(closes[r]), 2),
              fill_px,
              entry_dt,
              exit_dt,
              eff_sl,
              eff_tp,
              res,
              pnl,
          ])
          k = ex_idx + 1
          trade_found = True
          break

      if not trade_found:
        k += 1

    return rows
  except Exception:
    return []


# -------------------------------------------------------------
# 2. RUN BACKTEST, PRINT SUMMARY & SAVE TO GOOGLE SHEET
# -------------------------------------------------------------
all_rows = []
for sym in STOCKS:
  all_rows.extend(backtest_ema20_cons_ema10_turn(sym))

if all_rows:
  cols = [
      "Symbol",
      "Year",
      "Wk_CHoCH_Lvl",
      "EMA_10",
      "EMA_20",
      "Daily_Break_Date",
      "Signal_Close_Date",
      "Signal_Close",
      "NextOpen_Fill",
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
      " LIVE-FEEL: WK CHoCH -> 20-EMA CONS + 10-EMA TURN UP -> NEXT OPEN"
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
        else sh.add_worksheet(TAB_NAME, max(3000, tot + 20), 16)
    )
    ws.clear()
    ws.append_row([
        "LIVE-FEEL: WK CHoCH -> 20-EMA CONS + 10-EMA TURN UP -> NEXT OPEN |"
        f" {datetime.now(IST).strftime('%d-%b-%Y')}"
    ])
    ws.append_row(cols)
    ws.append_rows(all_rows, value_input_option="USER_ENTERED")
    print(f"✅ Saved backtest log to '{TAB_NAME}'!")
  except Exception as e:
    print(f"❌ Sheet update error: {e}")
else:
  print("⚠️ Koi trade nahi mili.")
    
