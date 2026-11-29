from datetime import datetime
import json
import os
import gspread
import numpy as np
import pandas as pd
import pytz
import yfinance as yf

IST = pytz.timezone("Asia/Kolkata")
print(
    "=== CTD_SNIPER BACKTEST: TIME-SYMMETRY SWING — DIRECT BREAKOUT VS"
    " RETEST ==="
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
  """Returns bullish reversal candle signal."""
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


def get_first_recent_monthly_swing_time_symmetry(df_m, lookback=3):
  """
    1. Right-to-left scan for first monthly swing high (`j`) with `lookback` bars on both sides.
    2. Finds minimum monthly low (`m`) after `j`.
    3. `fall_months = m - j`.
    4. Finds first monthly breakout (`break_idx > m`) with `recovery_months = break_idx - m >= fall_months`.
    """
  highs = df_m["High"].values
  lows = df_m["Low"].values
  closes = df_m["Close"].values
  dates = df_m.index
  n = len(df_m)

  start_idx = n - 2 - lookback
  if start_idx < lookback:
    return None

  for j in range(start_idx, lookback - 1, -1):
    val = float(highs[j])
    left_ok = all(val > float(highs[k]) for k in range(j - lookback, j))
    right_ok = all(
        val > float(highs[k]) for k in range(j + 1, j + lookback + 1)
    )
    if not (left_ok and right_ok):
      continue

    if j + 2 >= n:
      continue

    post_lows = [float(lows[k]) for k in range(j + 1, n)]
    min_low_val = min(post_lows)
    m = next(k for k in range(j + 1, n) if float(lows[k]) == min_low_val)
    fall_months = m - j

    break_idx = None
    for k in range(m + 1, n):
      if float(closes[k]) > val or float(highs[k]) > val:
        break_idx = k
        break

    if break_idx is None:
      continue

    recovery_months = break_idx - m
    if recovery_months >= fall_months:
      return {
          "swing_date": dates[j],
          "level": val,
          "min_low_date": dates[m],
          "min_low": min_low_val,
          "fall_months": fall_months,
          "recovery_months": recovery_months,
          "break_month_start": dates[break_idx],
      }

  return None


def simulate_exit(
    sub, start_k, entry_price, sl_price, tp_price, sym_clean, mode, sw, signal_name
):
  opens = sub["Open"].values
  highs = sub["High"].values
  lows = sub["Low"].values
  closes = sub["Close"].values
  dates = sub.index

  for k in range(start_k + 1, len(sub)):
    d_low = float(lows[k])
    d_high = float(highs[k])
    curr_dt = dates[k]

    if d_low <= sl_price:
      pnl = ((sl_price - entry_price) / entry_price) * 100.0
      return {
          "Mode": mode,
          "Symbol": sym_clean,
          "Signal": signal_name,
          "Swing_Date": sw["swing_date"].strftime("%Y-%m"),
          "Fall_M": sw["fall_months"],
          "Rec_M": sw["recovery_months"],
          "Swing_Lvl": round(sw["level"], 2),
          "Entry_Date": dates[start_k].strftime("%Y-%m-%d"),
          "Exit_Date": curr_dt.strftime("%Y-%m-%d"),
          "Entry_Price": round(entry_price, 2),
          "SL_Price": round(sl_price, 2),
          "TP_Price": round(tp_price, 2),
          "Result": "LOSS",
          "PnL_%": round(pnl, 2),
      }

    if d_high >= tp_price:
      pnl = ((tp_price - entry_price) / entry_price) * 100.0
      return {
          "Mode": mode,
          "Symbol": sym_clean,
          "Signal": signal_name,
          "Swing_Date": sw["swing_date"].strftime("%Y-%m"),
          "Fall_M": sw["fall_months"],
          "Rec_M": sw["recovery_months"],
          "Swing_Lvl": round(sw["level"], 2),
          "Entry_Date": dates[start_k].strftime("%Y-%m-%d"),
          "Exit_Date": curr_dt.strftime("%Y-%m-%d"),
          "Entry_Price": round(entry_price, 2),
          "SL_Price": round(sl_price, 2),
          "TP_Price": round(tp_price, 2),
          "Result": "WIN",
          "PnL_%": round(pnl, 2),
      }
  return None


def backtest_both_modes(
    symbol,
    lookback=3,
    rr_ratio=2.0,
    min_turnover=20_000_000,
    min_run_pct=3.0,
    zone_tol_pct=1.5,
):
  results = []
  try:
    sym_clean = clean_symbol(symbol)
    ticker = f"{sym_clean}.NS"
    df_m = yf.download(
        ticker,
        start="2018-01-01",
        interval="1mo",
        auto_adjust=False,
        progress=False,
        threads=False,
    )
    df_d = yf.download(
        ticker,
        start="2018-01-01",
        interval="1d",
        auto_adjust=False,
        progress=False,
        threads=False,
    )

    if df_m is None or df_d is None or df_m.empty or df_d.empty:
      return results
    if isinstance(df_m.columns, pd.MultiIndex):
      df_m.columns = df_m.columns.get_level_values(0)
    if isinstance(df_d.columns, pd.MultiIndex):
      df_d.columns = df_d.columns.get_level_values(0)

    df_m.dropna(subset=["Open", "High", "Low", "Close"], inplace=True)
    df_d.dropna(subset=["Open", "High", "Low", "Close", "Volume"], inplace=True)
    if len(df_d) < 205 or len(df_m) < (lookback * 2 + 3):
      return results

    sw = get_first_recent_monthly_swing_time_symmetry(df_m, lookback=lookback)
    if sw is None:
      return results

    df_d["EMA200"] = df_d["Close"].ewm(span=200, adjust=False).mean()
    df_d["Turnover"] = df_d["Close"] * df_d["Volume"]
    df_d["Avg_Turnover_20D"] = df_d["Turnover"].rolling(window=20).mean()

    sw_lvl = sw["level"]
    run_target_lvl = sw_lvl * (1.0 + min_run_pct / 100.0)
    dz_high = sw_lvl * (1.0 + zone_tol_pct / 100.0)
    dz_low = sw_lvl * (1.0 - zone_tol_pct / 100.0)

    sub = df_d[df_d.index >= sw["break_month_start"]]
    if len(sub) < 3:
      return results

    opens = sub["Open"].values
    highs = sub["High"].values
    lows = sub["Low"].values
    closes = sub["Close"].values
    ema200 = sub["EMA200"].values
    avg_to = sub["Avg_Turnover_20D"].values

    # --- MODE 1: DIRECT SWING HIGH BREAKOUT ---
    for k in range(1, len(sub)):
      d_open = float(opens[k])
      d_high = float(highs[k])
      d_low = float(lows[k])
      d_close = float(closes[k])
      d_ema200 = float(ema200[k])
      d_avg_to = float(avg_to[k])

      if np.isnan(d_avg_to) or d_avg_to < min_turnover or d_close <= d_ema200:
        continue

      # Direct breakout above swing high with bullish candle
      if d_close > sw_lvl and d_low <= sw_lvl * 1.02:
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
        if bull_sig:
          sl_price = min(d_low, sw_lvl) * 0.99
          risk_pts = d_close - sl_price
          if risk_pts > 0:
            tp_price = d_close + (rr_ratio * risk_pts)
            tr = simulate_exit(
                sub,
                k,
                d_close,
                sl_price,
                tp_price,
                sym_clean,
                "DIRECT_BREAKOUT",
                sw,
                bull_sig,
            )
            if tr:
              results.append(tr)
            break

    # --- MODE 2: RETEST OF SWING ZONE AFTER RUN-UP ---
    running_max_high = float(highs[0])
    for k in range(1, len(sub)):
      d_open = float(opens[k])
      d_high = float(highs[k])
      d_low = float(lows[k])
      d_close = float(closes[k])
      d_ema200 = float(ema200[k])
      d_avg_to = float(avg_to[k])

      prior_max = running_max_high
      running_max_high = max(running_max_high, d_high)

      if np.isnan(d_avg_to) or d_avg_to < min_turnover or d_close <= d_ema200:
        continue
      if prior_max < run_target_lvl or d_close >= prior_max:
        continue

      in_or_near_dz = (d_low <= dz_high) and (d_close >= dz_low)
      if in_or_near_dz:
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
        if bull_sig:
          sl_price = min(d_low, sw_lvl) * 0.99
          risk_pts = d_close - sl_price
          if risk_pts > 0:
            tp_price = d_close + (rr_ratio * risk_pts)
            tr = simulate_exit(
                sub,
                k,
                d_close,
                sl_price,
                tp_price,
                sym_clean,
                "RETEST_SWING_DZ",
                sw,
                bull_sig,
            )
            if tr:
              results.append(tr)
            break

    return results
  except Exception:
    return []


# -------------------------------------------------------------
# 2. RUN BOTH MODES, PRINT SUMMARY & SAVE TO GOOGLE SHEET
# -------------------------------------------------------------
all_rows = []
for sym in STOCKS:
  all_rows.extend(
      backtest_both_modes(
          sym,
          lookback=3,
          rr_ratio=2.0,
          min_turnover=20_000_000,
          min_run_pct=3.0,
          zone_tol_pct=1.5,
      )
  )

if all_rows:
  df_all = pd.DataFrame(all_rows)
  for m_name in ["DIRECT_BREAKOUT", "RETEST_SWING_DZ"]:
    sub_df = df_all[df_all["Mode"] == m_name]
    tot = len(sub_df)
    w = len(sub_df[sub_df["Result"] == "WIN"])
    l = len(sub_df[sub_df["Result"] == "LOSS"])
    wr = round((w / tot) * 100, 2) if tot > 0 else 0.0
    pnl = round(sub_df["PnL_%"].sum(), 2) if tot > 0 else 0.0
    print(
        f"[{m_name}] Trades: {tot} | Wins: {w} | Losses: {l} | Win Rate:"
        f" {wr}% | PnL: {pnl}%"
    )

  tab_name = "M_SWING_SYM_DIRECT_VS_RETEST"
  try:
    ws = (
        sh.worksheet(tab_name)
        if tab_name in [x.title for x in sh.worksheets()]
        else sh.add_worksheet(tab_name, 4000, 16)
    )
    ws.clear()
    ws.append_row([
        "BACKTEST COMPARISON: DIRECT BREAKOUT VS RETEST (TIME SYMMETRY) |"
        f" {datetime.now(IST).strftime('%d-%b-%Y')}"
    ])
    ws.append_row([
        "Mode",
        "Symbol",
        "Signal",
        "Swing Date",
        "Fall Months",
        "Recovery Months",
        "Swing Level",
        "Entry Date",
        "Exit Date",
        "Entry Price",
        "SL Price",
        "TP Price",
        "Result",
        "PnL %",
    ])
    ws.append_rows(df_all.values.tolist(), value_input_option="USER_ENTERED")
    print(f"✅ Saved comparison log to '{tab_name}'!")
  except Exception as e:
    print(f"❌ Sheet update error: {e}")
else:
  print("⚠️ Koi trade nahi mili.")
      
