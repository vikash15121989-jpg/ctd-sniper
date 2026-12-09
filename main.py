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
VOL_HIGH_LOOKBACK = 10       # 10-day max volume & 10-day high reference
CONS_LOOKBACK = 8            # Window to measure sideways box
BOX_MAX_RANGE_PCT = 0.14     # Sideways box range cap (<= 14%)
WAIT_BREAKOUT_BARS = 8       # Max days after signal candle to wait for 10D high break
MAX_GAP_SHIFT_PCT = 0.04     # Skip if entry bar gaps > 4% above 10D high
MAX_RISK_PCT = 0.08          # Max 8% risk cap from entry to SL
SLIPPAGE_PCT = 0.0015        # Live feel: 0.15% conservative execution slippage
MIN_TURNOVER = 40_000_000    # ₹4 Cr minimum 20D avg turnover
RR_RATIO = 2.0

TAB_NAME = "D_10D_MAXVOL_HIGH_INTACT_BREAKOUT_LIVEFEEL_BT"

print(
    "=== CTD_SNIPER LIVE-FEEL BACKTEST: HH + SIDEWAYS -> 10D MAX VOL WITH 10D"
    " HIGH INTACT -> 10D HIGH BREAKOUT ==="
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


def has_confirmed_prior_hh(highs, lows, idx, left=2, right=2, lookback=35):
  """
    Confirms a prior Higher High (HH) without look-ahead bias using only pivots
    whose `right` confirmation bars have completed on or before `idx - 1`.
    """
  start_i = max(left, idx - lookback)
  end_i = idx - right
  if end_i <= start_i:
    return False

  swing_highs = []
  swing_lows = []

  for p in range(start_i, end_i):
    h_val = float(highs[p])
    l_val = float(lows[p])

    if all(h_val > highs[p - l] for l in range(1, left + 1)) and all(
        h_val > highs[p + r] for r in range(1, right + 1)
    ):
      swing_highs.append(h_val)

    if all(l_val < lows[p - l] for l in range(1, left + 1)) and all(
        l_val < lows[p + r] for r in range(1, right + 1)
    ):
      swing_lows.append(l_val)

  if len(swing_highs) < 2 or len(swing_lows) < 2:
    return False

  return bool(
      swing_highs[-1] > swing_highs[-2]
      and swing_lows[-1] >= swing_lows[-2] * 0.96
  )


def simulate_live_feel_10d_breakout(
    opens, highs, lows, dates, s_idx, entry_price, base_sl
):
  """
    Live-feel execution for breakout above `entry_price` (`ten_day_high`):
    - If entry candle opens above `entry_price`, shifts SL up proportionally by gap %.
    - Applies 0.15% conservative slippage on entry, SL, and TP.
    - Checks same-day SL on entry candle before evaluating subsequent bars for 1:2 RR.
    """
  n = len(highs)
  max_m = min(n - 1, s_idx + 1 + WAIT_BREAKOUT_BARS)

  for m in range(s_idx + 1, max_m):
    m_open = float(opens[m])
    m_high = float(highs[m])
    m_low = float(lows[m])

    if m_open > entry_price:
      gap_pct = (m_open - entry_price) / entry_price
      if gap_pct > MAX_GAP_SHIFT_PCT:
        return None
      shifted_sl = base_sl * (1.0 + gap_pct)
      raw_entry = m_open
    else:
      if m_open <= base_sl:
        return None
      if m_high < entry_price:
        continue
      gap_pct = 0.0
      shifted_sl = base_sl
      raw_entry = entry_price

    fill_price = round(raw_entry * (1.0 + SLIPPAGE_PCT), 2)
    effective_sl = round(shifted_sl * (1.0 - SLIPPAGE_PCT), 2)

    if effective_sl >= fill_price:
      return None

    risk_pts = fill_price - effective_sl
    if risk_pts <= 0 or (risk_pts / fill_price) > MAX_RISK_PCT:
      return None

    effective_tp = round(
        (fill_price + (RR_RATIO * risk_pts)) * (1.0 - SLIPPAGE_PCT), 2
    )
    if effective_tp <= fill_price:
      return None

    entry_dt = dates[m].strftime("%Y-%m-%d")

    # Same-day SL check on entry bar
    if m_low <= effective_sl:
      pnl = round(((effective_sl - fill_price) / fill_price) * 100.0, 2)
      return (
          entry_dt,
          entry_dt,
          fill_price,
          effective_sl,
          effective_tp,
          round(gap_pct * 100.0, 2),
          "LOSS",
          pnl,
          m,
      )

    for e in range(m + 1, n):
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
            round(gap_pct * 100.0, 2),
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
            round(gap_pct * 100.0, 2),
            "WIN",
            pnl,
            e,
        )

    return None

  return None


def backtest_10d_maxvol_high_intact_livefeel(symbol):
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

    min_bars = LOOKBACK_20D + VOL_HIGH_LOOKBACK + WAIT_BREAKOUT_BARS + 10
    if len(df_d) < min_bars:
      return rows

    df_d["Turnover"] = df_d["Close"] * df_d["Volume"]
    df_d["Avg_Turnover_20D"] = df_d["Turnover"].rolling(window=LOOKBACK_20D).mean()

    opens = df_d["Open"].values.astype(float)
    highs = df_d["High"].values.astype(float)
    lows = df_d["Low"].values.astype(float)
    closes = df_d["Close"].values.astype(float)
    vols = df_d["Volume"].values.astype(float)
    avg_to = df_d["Avg_Turnover_20D"].values.astype(float)
    dates = df_d.index

    n = len(df_d)
    last_exit_idx = -1
    s = max(LOOKBACK_20D, VOL_HIGH_LOOKBACK)

    while s < n - 4:
      if s <= last_exit_idx:
        s += 1
        continue

      d_avg_to = float(avg_to[s])
      if np.isnan(d_avg_to) or d_avg_to < MIN_TURNOVER:
        s += 1
        continue

      prev_10_vols = vols[s - VOL_HIGH_LOOKBACK : s]
      prev_10_highs = highs[s - VOL_HIGH_LOOKBACK : s]
      if len(prev_10_vols) < VOL_HIGH_LOOKBACK or np.any(np.isnan(prev_10_vols)):
        s += 1
        continue

      max_10d_vol = float(np.max(prev_10_vols))
      ten_day_high = round(float(np.max(prev_10_highs)), 2)

      vol_spike = float(vols[s]) > max_10d_vol and max_10d_vol > 0
      high_intact = (float(highs[s]) <= ten_day_high) and (
          float(closes[s]) <= ten_day_high
      )
      if not (vol_spike and high_intact):
        s += 1
        continue

      if not has_confirmed_prior_hh(highs, lows, s):
        s += 1
        continue

      box_start = max(0, s - CONS_LOOKBACK + 1)
      box_high = float(np.max(highs[box_start : s + 1]))
      box_low = float(np.min(lows[box_start : s + 1]))
      if box_low <= 0 or ((box_high - box_low) / box_low) > BOX_MAX_RANGE_PCT:
        s += 1
        continue

      base_sl = round(box_low * 0.997, 2)
      if base_sl >= ten_day_high:
        base_sl = round(ten_day_high * 0.98, 2)

      outcome = simulate_live_feel_10d_breakout(
          opens, highs, lows, dates, s, ten_day_high, base_sl
      )
      if outcome is not None:
        (
            entry_dt,
            exit_dt,
            fill_px,
            eff_sl,
            eff_tp,
            gap_pct,
            res,
            pnl,
            ex_idx,
        ) = outcome
        last_exit_idx = ex_idx
        rows.append([
            sym_clean,
            entry_dt[:4],
            dates[s].strftime("%Y-%m-%d"),
            round(float(vols[s]) / max_10d_vol, 2),
            ten_day_high,
            gap_pct,
            fill_px,
            entry_dt,
            exit_dt,
            eff_sl,
            eff_tp,
            res,
            pnl,
        ])
        s = ex_idx + 1
      else:
        s += 1

    return rows
  except Exception:
    return []


# -------------------------------------------------------------
# 2. RUN LIVE-FEEL BACKTEST, PRINT SUMMARY & SAVE TO GOOGLE SHEET
# -------------------------------------------------------------
all_rows = []
for sym in STOCKS:
  all_rows.extend(backtest_10d_maxvol_high_intact_livefeel(sym))

if all_rows:
  cols = [
      "Symbol",
      "Year",
      "VolSpike_Date",
      "Vol_vs_10DMax",
      "Planned_10D_High",
      "Gap_Up_%",
      "Fill_Entry",
      "Entry_Date",
      "Exit_Date",
      "Effective_SL",
      "Effective_TP",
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
      " LIVE-FEEL: HH + SIDEWAYS -> 10D MAX VOL WITH 10D HIGH INTACT -> 10D"
      " HIGH BREAKOUT"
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
        "LIVE-FEEL: HH + SIDEWAYS -> 10D MAX VOL WITH 10D HIGH INTACT -> 10D"
        f" HIGH BREAKOUT | {datetime.now(IST).strftime('%d-%b-%Y')}"
    ])
    ws.append_row(cols)
    ws.append_rows(all_rows, value_input_option="USER_ENTERED")
    print(f"✅ Saved live-feel backtest log to '{TAB_NAME}'!")
  except Exception as e:
    print(f"❌ Sheet update error: {e}")
else:
  print("⚠️ Koi trade nahi mili.")
        
