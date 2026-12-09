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
MAX_RISK_PCT = 0.12          # Weekly swing setups can have wider ranges; cap max risk at 12%
MIN_TURNOVER = 40_000_000    # ₹4 Cr minimum 20D avg turnover
RR_RATIO = 2.0
BREAK_MODE = "close"         # "close" or "high" for breaking confirmed weekly swing high

TAB_NAME = "WK_LLLH_SELLLOW_PULLBACK_SH_CROSS_BT"

print(
    "=== CTD_SNIPER BACKTEST: WEEKLY LL/LH -> SELL LOW BREAK PULLBACK ->"
    " CONFIRMED SWING HIGH CROSS ==="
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


def get_confirmed_weekly_swing_high(
    df_w: pd.DataFrame,
    target_dt,
    pullback_break_mode: str = "close",
    require_ll_lh: bool = True,
):
  """
    Finds the latest confirmed Weekly Swing High up to `target_dt` without look-ahead:
    1. Optional prior downtrend context (`LL` + `LH`) on weekly candles.
    2. Candidate weekly swing high `h_idx`.
    3. Last selling candle (`Close < Open`) around `h_idx`; pullback is valid ONLY
       when a subsequent candle breaks `lows[last_sell_idx]`.
    Returns (sh_price, sh_dt, conf_dt, sell_low) or (None, None, None, None).
    """
  if df_w is None or df_w.empty:
    return None, None, None, None

  past_w = df_w[df_w.index <= target_dt]
  if len(past_w) < 6:
    return None, None, None, None

  opens = past_w["Open"].values.astype(float)
  highs = past_w["High"].values.astype(float)
  lows = past_w["Low"].values.astype(float)
  closes = past_w["Close"].values.astype(float)
  dates = past_w.index

  local_highs = []
  local_lows = []
  for j in range(1, len(past_w) - 1):
    if highs[j] > highs[j - 1] and highs[j] >= highs[j + 1]:
      local_highs.append((j, float(highs[j])))
    if lows[j] < lows[j - 1] and lows[j] <= lows[j + 1]:
      local_lows.append((j, float(lows[j])))

  confirmed_result = (None, None, None, None)

  for h_idx in range(2, len(past_w) - 1):
    sh_price = float(highs[h_idx])
    if not (sh_price > highs[h_idx - 1] and sh_price >= highs[h_idx + 1]):
      continue

    if require_ll_lh:
      prior_hs = [val for (idx_h, val) in local_highs if idx_h < h_idx]
      prior_ls = [val for (idx_l, val) in local_lows if idx_l < h_idx]
      if len(prior_hs) < 2 or len(prior_ls) < 2:
        continue
      has_lh = prior_hs[-1] < prior_hs[-2]
      has_ll = prior_ls[-1] < prior_ls[-2]
      if not (has_lh and has_ll):
        continue

    last_sell_idx = None
    for s in range(h_idx, max(-1, h_idx - 5), -1):
      if closes[s] < opens[s]:
        last_sell_idx = s
        break
    if last_sell_idx is None:
      continue

    sell_low = float(lows[last_sell_idx])

    conf_idx = None
    for p in range(h_idx + 1, len(past_w)):
      broke_sell_low = (
          (float(closes[p]) < sell_low)
          if pullback_break_mode == "close"
          else (float(lows[p]) < sell_low)
      )
      if broke_sell_low:
        conf_idx = p
        break

    if conf_idx is not None:
      confirmed_result = (
          round(sh_price, 2),
          dates[h_idx],
          dates[conf_idx],
          round(sell_low, 2),
      )

  return confirmed_result


def get_daily_turnover_on_or_before(df_d: pd.DataFrame, target_dt):
  """Returns 20D average turnover on or before `target_dt` without look-ahead."""
  if df_d is None or df_d.empty:
    return None
  sub = df_d[df_d.index <= target_dt]
  if len(sub) < LOOKBACK_20D:
    return None
  val = float(sub["Avg_Turnover_20D"].iloc[-1])
  return None if np.isnan(val) else val


def backtest_wk_lllh_selllow_pullback_sh_cross(symbol):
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
    df_w = yf.download(
        ticker,
        start="2014-01-01",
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

    if len(df_w) < 8 or len(df_d) < LOOKBACK_20D + 10:
      return rows

    df_d["Turnover"] = df_d["Close"] * df_d["Volume"]
    df_d["Avg_Turnover_20D"] = df_d["Turnover"].rolling(window=LOOKBACK_20D).mean()

    w_highs = df_w["High"].values.astype(float)
    w_lows = df_w["Low"].values.astype(float)
    w_closes = df_w["Close"].values.astype(float)
    w_dates = df_w.index

    n_w = len(df_w)
    last_exit_w_idx = -1
    w_idx = 6

    while w_idx < n_w - 2:
      if w_idx <= last_exit_w_idx:
        w_idx += 1
        continue

      sh_price, sh_dt, conf_dt, sell_low = get_confirmed_weekly_swing_high(
          df_w, w_dates[w_idx]
      )
      if sh_price is None or conf_dt is None or w_dates[w_idx] <= conf_dt:
        w_idx += 1
        continue

      # Cross above confirmed weekly swing high on bar `w_idx`
      crossed = (
          (float(w_closes[w_idx - 1]) <= sh_price and float(w_closes[w_idx]) > sh_price)
          if BREAK_MODE == "close"
          else (float(w_highs[w_idx]) >= sh_price)
      )
      if not crossed:
        w_idx += 1
        continue

      entry_dt_obj = w_dates[w_idx]
      avg_to = get_daily_turnover_on_or_before(df_d, entry_dt_obj)
      if avg_to is None or avg_to < MIN_TURNOVER:
        w_idx += 1
        continue

      entry_price = sh_price
      # Structural SL below pullback/swing low between confirmation and cross
      conf_pos = int(np.searchsorted(w_dates, conf_dt))
      sl_ref_low = float(np.min(w_lows[conf_pos : w_idx + 1]))
      sl_price = round(min(sl_ref_low, float(w_lows[w_idx])) * 0.995, 2)
      if sl_price >= entry_price:
        sl_price = round(entry_price * 0.95, 2)

      risk_pts = entry_price - sl_price
      if risk_pts <= 0 or (risk_pts / entry_price) > MAX_RISK_PCT:
        w_idx += 1
        continue

      tp_price = round(entry_price + (RR_RATIO * risk_pts), 2)
      entry_dt_str = entry_dt_obj.strftime("%Y-%m-%d")

      trade_closed = False
      for e in range(w_idx, n_w):
        e_low = float(w_lows[e])
        e_high = float(w_highs[e])

        if e_low <= sl_price:
          pnl = round(((sl_price - entry_price) / entry_price) * 100.0, 2)
          rows.append([
              sym_clean,
              entry_dt_str[:4],
              sh_price,
              sh_dt.strftime("%Y-%m-%d"),
              conf_dt.strftime("%Y-%m-%d"),
              sell_low,
              entry_price,
              entry_dt_str,
              w_dates[e].strftime("%Y-%m-%d"),
              sl_price,
              tp_price,
              "LOSS",
              pnl,
          ])
          last_exit_w_idx = e
          w_idx = e + 1
          trade_closed = True
          break

        if e_high >= tp_price:
          pnl = round(((tp_price - entry_price) / entry_price) * 100.0, 2)
          rows.append([
              sym_clean,
              entry_dt_str[:4],
              sh_price,
              sh_dt.strftime("%Y-%m-%d"),
              conf_dt.strftime("%Y-%m-%d"),
              sell_low,
              entry_price,
              entry_dt_str,
              w_dates[e].strftime("%Y-%m-%d"),
              sl_price,
              tp_price,
              "WIN",
              pnl,
          ])
          last_exit_w_idx = e
          w_idx = e + 1
          trade_closed = True
          break

      if not trade_closed:
        w_idx += 1

    return rows
  except Exception:
    return []


# -------------------------------------------------------------
# 2. RUN BACKTEST, PRINT SUMMARY & SAVE TO GOOGLE SHEET
# -------------------------------------------------------------
all_rows = []
for sym in STOCKS:
  all_rows.extend(backtest_wk_lllh_selllow_pullback_sh_cross(sym))

if all_rows:
  cols = [
      "Symbol",
      "Year",
      "Conf_Wk_Swing_High",
      "Swing_High_Date",
      "Pullback_Conf_Date",
      "Sell_Candle_Low",
      "Entry_Swing_High",
      "Entry_Week",
      "Exit_Week",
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
      " WEEKLY LL/LH -> SELL LOW BREAK PULLBACK -> CONFIRMED SWING HIGH"
      " CROSS"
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
        "WEEKLY LL/LH -> SELL LOW BREAK PULLBACK -> CONFIRMED SWING HIGH"
        f" CROSS | {datetime.now(IST).strftime('%d-%b-%Y')}"
    ])
    ws.append_row(cols)
    ws.append_rows(all_rows, value_input_option="USER_ENTERED")
    print(f"✅ Saved backtest log to '{TAB_NAME}'!")
  except Exception as e:
    print(f"❌ Sheet update error: {e}")
else:
  print("⚠️ Koi trade nahi mili.")
    
