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
POC_BINS = 16
CHOCH_ZONE_PCT = 0.020      # ±2.0% around CHoCH level to find CHoCH PoC
RETEST_POC_BAND = 0.015     # Retest within ±1.5% of CHoCH PoC
RETEST_SEARCH_DAYS = 20
ENTRY_WAIT_DAYS = 5
MAX_GAP_SHIFT_PCT = 0.04    # Safety cap: skip if gap-up > 4% above planned PoC entry
MAX_RISK_PCT = 0.08         # Max risk cap from shifted SL to fill entry
SLIPPAGE_PCT = 0.0015       # 0.15% conservative execution slippage
WK_SWING_LEFT = 3
WK_SWING_RIGHT = 3
MIN_TURNOVER = 40_000_000  # ₹4 Cr minimum 20D avg turnover
RR_RATIO = 2.0

TAB_NAME = "WK_CHOCH3_RETEST_POC_GAPSHIFT_SL_BT"

print(
    "=== CTD_SNIPER LIVE-FILL BACKTEST: GAP-UP ENTRY + PROPORTIONAL SL SHIFT"
    " + SAME-DAY SL ==="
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


def compute_choch_zone_poc(
    highs,
    lows,
    vols,
    end_idx,
    choch_lvl,
    lookback=60,
    zone_pct=CHOCH_ZONE_PCT,
    bins=POC_BINS,
):
  start_idx = max(0, end_idx - lookback)
  zone_low = choch_lvl * (1.0 - zone_pct)
  zone_high = choch_lvl * (1.0 + zone_pct)

  bin_edges = np.linspace(zone_low, zone_high, bins + 1)
  bin_vols = np.zeros(bins, dtype=float)

  for i in range(start_idx, end_idx + 1):
    h_val = float(highs[i])
    l_val = float(lows[i])
    v_val = float(vols[i])
    if np.isnan(v_val) or v_val <= 0 or h_val < zone_low or l_val > zone_high:
      continue

    c_range = max(1e-6, h_val - l_val)
    for b in range(bins):
      b_l, b_h = bin_edges[b], bin_edges[b + 1]
      overlap = max(0.0, min(h_val, b_h) - max(l_val, b_l))
      if overlap > 0:
        bin_vols[b] += v_val * (overlap / c_range)

  if float(np.max(bin_vols)) <= 0:
    return round(float(choch_lvl), 2)

  best_b = int(np.argmax(bin_vols))
  poc_val = 0.5 * (bin_edges[best_b] + bin_edges[best_b + 1])
  return round(float(poc_val), 2)


def simulate_gap_shifted_sl_trade(
    opens,
    highs,
    lows,
    dates,
    sig_idx,
    planned_entry,
    base_sl,
    wait_days=ENTRY_WAIT_DAYS,
):
  """
    Live fill with proportional SL shift on gap-up:
    - If entry candle opens at `m_open > planned_entry`, `gap_up_pct = (m_open - planned_entry) / planned_entry`.
    - `shifted_sl = base_sl * (1.0 + gap_up_pct)` so SL shifts up by the exact same % as gap-up.
    - Enters at `m_open` (if gapped up) or `planned_entry` (if `high >= planned_entry`), plus slippage.
    - Checks same-day SL on entry bar and subsequent bars for 1:2 RR exit.
    """
  n = len(highs)
  max_wait = min(n, sig_idx + 1 + wait_days)

  for m in range(sig_idx + 1, max_wait):
    m_open = float(opens[m])
    m_high = float(highs[m])

    if m_open > planned_entry:
      gap_up_pct = (m_open - planned_entry) / planned_entry
      if gap_up_pct > MAX_GAP_SHIFT_PCT:
        return None
      shifted_sl = base_sl * (1.0 + gap_up_pct)
      raw_entry = m_open
    else:
      if m_open <= base_sl:
        return None
      if m_high < planned_entry:
        continue
      gap_up_pct = 0.0
      shifted_sl = base_sl
      raw_entry = planned_entry

    fill_price = round(raw_entry * (1.0 + SLIPPAGE_PCT), 2)
    effective_sl = round(shifted_sl * (1.0 - SLIPPAGE_PCT), 2)

    if effective_sl >= fill_price:
      return None

    risk_pts = fill_price - effective_sl
    if risk_pts <= 0 or (risk_pts / fill_price) > MAX_RISK_PCT:
      return None

    effective_tp = round(fill_price + (RR_RATIO * risk_pts), 2)
    entry_dt = dates[m].strftime("%Y-%m-%d")

    # Same-day SL check on entry bar
    if float(lows[m]) <= effective_sl:
      pnl = round(((effective_sl - fill_price) / fill_price) * 100.0, 2)
      return (
          entry_dt,
          entry_dt,
          fill_price,
          effective_sl,
          effective_tp,
          round(gap_up_pct * 100.0, 2),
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
            round(gap_up_pct * 100.0, 2),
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
            round(gap_up_pct * 100.0, 2),
            "WIN",
            pnl,
            e,
        )

    return None

  return None


def backtest_gap_shifted_sl(symbol):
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

    min_bars = LOOKBACK_20D + RETEST_SEARCH_DAYS + 6
    if len(df_d) < min_bars or len(df_w) < (WK_SWING_LEFT + WK_SWING_RIGHT + 3):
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

    last_exit_idx = -1
    k = LOOKBACK_20D

    while k < len(df_d) - 3:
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

      if not (closes[k - 1] <= choch_lvl and closes[k] > choch_lvl):
        k += 1
        continue

      choch_poc = compute_choch_zone_poc(highs, lows, vols, k, choch_lvl)
      if choch_poc is None or choch_poc <= 0:
        k += 1
        continue

      break_dt_str = dates[k].strftime("%Y-%m-%d")
      trade_found = False
      retest_limit = min(len(df_d) - 2, k + 1 + RETEST_SEARCH_DAYS)

      for r in range(k + 1, retest_limit):
        if r <= last_exit_idx:
          continue
        r_avg_to = float(avg_to[r])
        r_avg_vol = float(avg_vol[r])
        if (
            np.isnan(r_avg_to)
            or r_avg_to < MIN_TURNOVER
            or np.isnan(r_avg_vol)
            or r_avg_vol <= 0
        ):
          continue

        r_low = float(lows[r])
        r_high = float(highs[r])
        r_open = float(opens[r])
        r_close = float(closes[r])
        r_vol = float(vols[r])

        reached_poc = (r_low <= choch_poc * (1.0 + RETEST_POC_BAND)) and (
            r_high >= choch_poc * (1.0 - RETEST_POC_BAND)
        )
        low_vol_retest = r_vol < r_avg_vol
        bullish_candle = r_close > r_open

        if not (reached_poc and low_vol_retest and bullish_candle):
          continue

        retest_low = float(np.min(lows[k : r + 1]))
        base_sl = round(min(r_low, retest_low, choch_poc * 0.985), 2)
        if base_sl >= choch_poc:
          base_sl = round(choch_poc * 0.98, 2)

        outcome = simulate_gap_shifted_sl_trade(
            opens, highs, lows, dates, r, choch_poc, base_sl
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
          vol_ratio = round(r_vol / r_avg_vol, 2)
          rows.append([
              sym_clean,
              entry_dt[:4],
              choch_lvl,
              choch_poc,
              gap_pct,
              fill_px,
              break_dt_str,
              dates[r].strftime("%Y-%m-%d"),
              vol_ratio,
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
  all_rows.extend(backtest_gap_shifted_sl(sym))

if all_rows:
  cols = [
      "Symbol",
      "Year",
      "Wk_CHoCH_Lvl",
      "Planned_CHoCH_PoC",
      "Gap_Up_%",
      "Fill_Entry",
      "Daily_Break_Date",
      "Retest_Bull_Date",
      "Retest_Vol_vs_20D",
      "Entry_Date",
      "Exit_Date",
      "Shifted_SL",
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
  print(" LIVE-FILL: GAP-UP ENTRY + PROPORTIONAL SL SHIFT + SAME-DAY SL")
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
        "LIVE-FILL: GAP-UP ENTRY + PROPORTIONAL SL SHIFT + SAME-DAY SL |"
        f" {datetime.now(IST).strftime('%d-%b-%Y')}"
    ])
    ws.append_row(cols)
    ws.append_rows(all_rows, value_input_option="USER_ENTERED")
    print(f"✅ Saved live-fill backtest log to '{TAB_NAME}'!")
  except Exception as e:
    print(f"❌ Sheet update error: {e}")
else:
  print("⚠️ Koi trade nahi mili.")
    
