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
FVG_SEARCH_BARS = 20
RETEST_WAIT_DAYS = 25
MAX_RISK_PCT = 0.12
SLIPPAGE_PCT = 0.0015       # Live feel: 0.15% conservative execution slippage
MIN_TURNOVER = 40_000_000  # ₹4 Cr minimum 20D avg turnover
RR_RATIO = 2.0

TAB_NAME = "WK_STRUCT_CHOCH_OB_FVG_MID_LIVEFEEL_BT"

print(
    "=== CTD_SNIPER LIVE-FEEL BACKTEST: VALID WK SWING CHoCH + OB + FVG 50%"
    " MID ==="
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


def get_valid_weekly_choch(
    df_w: pd.DataFrame, target_dt, break_mode: str = "close"
):
  """
    Finds the latest confirmed Weekly Swing High using:
    1. Candidate swing high `h_idx` formed on an impulse move.
    2. Last buying candle (`Close > Open`) around/before `h_idx` has its high broken into the impulse.
    3. Subsequent retracement breaks last buying candle low and breaks below prior Lower Low (`prev_LL`).
    Returns (valid_high_level, swing_high_date, confirmed_date) only using data up to `target_dt`.
    """
  if df_w is None or df_w.empty:
    return None, None, None

  past_w = df_w[df_w.index <= target_dt]
  if len(past_w) < 8:
    return None, None, None

  opens = past_w["Open"].values.astype(float)
  highs = past_w["High"].values.astype(float)
  lows = past_w["Low"].values.astype(float)
  closes = past_w["Close"].values.astype(float)
  dates = past_w.index

  swing_lows = []
  for j in range(1, len(past_w) - 1):
    if lows[j] < lows[j - 1] and lows[j] <= lows[j + 1]:
      swing_lows.append((j, float(lows[j])))

  last_confirmed = (None, None, None)

  for h_idx in range(2, len(past_w) - 1):
    cand_high = float(highs[h_idx])
    if not (cand_high > highs[h_idx - 1] and cand_high >= highs[h_idx + 1]):
      continue

    last_buy_idx = None
    for b in range(h_idx, max(-1, h_idx - 6), -1):
      if closes[b] > opens[b]:
        last_buy_idx = b
        break
    if last_buy_idx is None:
      continue

    buy_candle_high = float(highs[last_buy_idx])
    buy_candle_low = float(lows[last_buy_idx])

    had_buy_high_break = any(
        float(highs[m]) > buy_candle_high
        for m in range(last_buy_idx + 1, h_idx + 1)
    )
    if last_buy_idx == h_idx:
      had_buy_high_break = cand_high > float(highs[h_idx - 1])

    if not had_buy_high_break:
      continue

    prior_lls = [ll_val for (ll_idx, ll_val) in swing_lows if ll_idx < h_idx]
    if not prior_lls:
      continue
    prev_ll = prior_lls[-1]

    ret_broke_buy_low = False
    confirmed_idx = None

    for r in range(h_idx + 1, len(past_w)):
      if float(lows[r]) < buy_candle_low:
        ret_broke_buy_low = True

      broke_prev_ll = (
          (float(closes[r]) < prev_ll)
          if break_mode == "close"
          else (float(lows[r]) < prev_ll)
      )
      if ret_broke_buy_low and broke_prev_ll:
        confirmed_idx = r
        break

    if confirmed_idx is not None:
      last_confirmed = (
          round(cand_high, 2),
          dates[h_idx],
          dates[confirmed_idx],
      )

  return last_confirmed


def simulate_live_feel_fvg_mid(
    opens,
    highs,
    lows,
    dates,
    start_idx,
    planned_mid,
    sl_price,
    wait_days=RETEST_WAIT_DAYS,
):
  """
    Live-feel execution for FVG 50% midpoint entry:
    - Waits up to `wait_days` after FVG confirmation bar `start_idx` for price to reach `planned_mid`.
    - Skips if open is already below `sl_price`.
    - Applies 0.15% conservative slippage on entry, SL, and TP.
    - Checks same-day SL on entry bar before evaluating subsequent bars for 1:2 RR.
    """
  n = len(highs)
  max_wait = min(n, start_idx + 1 + wait_days)

  for m in range(start_idx + 1, max_wait):
    m_open = float(opens[m])
    m_high = float(highs[m])
    m_low = float(lows[m])

    if m_open <= sl_price:
      return None

    # Pullback reaches FVG 50% midpoint from above
    if m_low <= planned_mid and m_high >= planned_mid:
      raw_fill = max(planned_mid, m_open)
      fill_price = round(raw_fill * (1.0 + SLIPPAGE_PCT), 2)
      effective_sl = round(sl_price * (1.0 - SLIPPAGE_PCT), 2)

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

      # Same-day SL check on entry candle
      if m_low <= effective_sl:
        pnl = round(((effective_sl - fill_price) / fill_price) * 100.0, 2)
        return (
            entry_dt,
            entry_dt,
            fill_price,
            effective_sl,
            effective_tp,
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

  return None


def backtest_valid_swing_choch_fvg_mid_livefeel(symbol):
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

    if len(df_d) < LOOKBACK_20D + FVG_SEARCH_BARS + 8 or len(df_w) < 8:
      return rows

    df_d["Turnover"] = df_d["Close"] * df_d["Volume"]
    df_d["Avg_Turnover_20D"] = df_d["Turnover"].rolling(window=LOOKBACK_20D).mean()

    opens = df_d["Open"].values.astype(float)
    highs = df_d["High"].values.astype(float)
    lows = df_d["Low"].values.astype(float)
    closes = df_d["Close"].values.astype(float)
    avg_to = df_d["Avg_Turnover_20D"].values.astype(float)
    dates = df_d.index

    last_exit_idx = -1
    k = LOOKBACK_20D

    while k < len(df_d) - 4:
      if k <= last_exit_idx:
        k += 1
        continue

      d_avg_to = float(avg_to[k])
      if np.isnan(d_avg_to) or d_avg_to < MIN_TURNOVER:
        k += 1
        continue

      choch_lvl, swing_h_dt, conf_dt = get_valid_weekly_choch(df_w, dates[k])
      if choch_lvl is None or conf_dt is None or dates[k] <= conf_dt:
        k += 1
        continue

      if not (closes[k - 1] <= choch_lvl and closes[k] > choch_lvl):
        k += 1
        continue

      break_dt_str = dates[k].strftime("%Y-%m-%d")
      trade_found = False
      fvg_limit = min(len(df_d) - 3, k + 1 + FVG_SEARCH_BARS)

      for i in range(max(1, k), fvg_limit):
        if i <= last_exit_idx:
          continue
        if np.isnan(float(avg_to[i])) or float(avg_to[i]) < MIN_TURNOVER:
          continue

        is_bull_candle = float(closes[i]) > float(opens[i])
        has_bull_fvg = float(lows[i + 1]) > float(highs[i - 1])
        if not (is_bull_candle and has_bull_fvg):
          continue

        fvg_high = float(highs[i])
        fvg_low = float(lows[i])
        if fvg_high <= fvg_low:
          continue

        planned_mid = round(0.5 * (fvg_high + fvg_low), 2)
        ob_low = float(np.min(lows[max(0, i - 2) : i + 1]))
        sl_price = round(min(fvg_low, ob_low) * 0.995, 2)
        if sl_price >= planned_mid:
          sl_price = round(planned_mid * 0.97, 2)

        outcome = simulate_live_feel_fvg_mid(
            opens, highs, lows, dates, i + 1, planned_mid, sl_price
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
              swing_h_dt.strftime("%Y-%m-%d"),
              conf_dt.strftime("%Y-%m-%d"),
              break_dt_str,
              dates[i].strftime("%Y-%m-%d"),
              planned_mid,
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
# 2. RUN LIVE-FEEL BACKTEST, PRINT SUMMARY & SAVE TO GOOGLE SHEET
# -------------------------------------------------------------
all_rows = []
for sym in STOCKS:
  all_rows.extend(backtest_valid_swing_choch_fvg_mid_livefeel(sym))

if all_rows:
  cols = [
      "Symbol",
      "Year",
      "Valid_Wk_CHoCH_Lvl",
      "Swing_High_Date",
      "Swing_Conf_Date",
      "Daily_Break_Date",
      "FVG_Candle_Date",
      "Planned_FVG_50Pct",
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
  print(" LIVE-FEEL: VALID WK SWING CHoCH + OB + FVG 50% MIDPOINT ENTRY")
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
        "LIVE-FEEL: VALID WK SWING CHoCH + OB + FVG 50% MIDPOINT ENTRY |"
        f" {datetime.now(IST).strftime('%d-%b-%Y')}"
    ])
    ws.append_row(cols)
    ws.append_rows(all_rows, value_input_option="USER_ENTERED")
    print(f"✅ Saved live-feel backtest log to '{TAB_NAME}'!")
  except Exception as e:
    print(f"❌ Sheet update error: {e}")
else:
  print("⚠️ Koi trade nahi mili.")
    
