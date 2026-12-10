from datetime import datetime
import json
import os
import time
import gspread
import numpy as np
import pandas as pd
import pytz
import yfinance as yf

IST = pytz.timezone("Asia/Kolkata")
LOOKBACK_20D = 20
MAX_RISK_PCT = 0.12          # Max 12% risk cap from actual fill to SL
MIN_TURNOVER = 40_000_000    # ₹4 Cr minimum 20D avg turnover
MAX_GAP_UP_PCT = 0.015       # Skip if next trading day opens >1.5% above sh_price
BREAK_MODE = "close"         # "close" or "high" for breaking confirmed weekly swing high
FIXED_TARGET_PCTS = [4.0, 6.0, 8.0, 10.0, 12.0]

TAB_NAME = "WK_LLLH_FILL_GUARD_SWEEP_BT"

print(
    "=== CTD_SNIPER BACKTEST: WEEKLY LL/LH -> SH CROSS (REALISTIC FILL GUARD"
    f" SWEEP: {FIXED_TARGET_PCTS}) ==="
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
  print(f"✅ Loaded {len(STOCKS)} equity stocks.", flush=True)
except Exception as e:
  print(f"❌ Google Sheet Connection Error: {e}", flush=True)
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


def simulate_fixed_pct_daily(
    d_highs, d_lows, d_dates, start_d_idx, entry_price, sl_price, target_pct
):
  """
    Simulates fixed % target (`target_pct`) vs structural `sl_price` on daily
    candles starting from `start_d_idx`.
    """
  tp_price = round(entry_price * (1.0 + (target_pct / 100.0)), 2)
  n_d = len(d_highs)

  for e in range(start_d_idx, n_d):
    e_low = float(d_lows[e])
    e_high = float(d_highs[e])

    if e_low <= sl_price:
      pnl = round(((sl_price - entry_price) / entry_price) * 100.0, 2)
      return "LOSS", pnl, d_dates[e].strftime("%Y-%m-%d"), e

    if e_high >= tp_price:
      pnl = round(((tp_price - entry_price) / entry_price) * 100.0, 2)
      return "WIN", pnl, d_dates[e].strftime("%Y-%m-%d"), e

  return None


def backtest_fixed_pct_fill_guard_sweep(symbol):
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

    d_opens = df_d["Open"].values.astype(float)
    d_highs = df_d["High"].values.astype(float)
    d_lows = df_d["Low"].values.astype(float)
    d_dates = df_d.index

    w_highs = df_w["High"].values.astype(float)
    w_lows = df_w["Low"].values.astype(float)
    w_closes = df_w["Close"].values.astype(float)
    w_dates = df_w.index

    n_w = len(df_w)
    w_idx = 6

    while w_idx < n_w - 2:
      sh_price, sh_dt, conf_dt, sell_low = get_confirmed_weekly_swing_high(
          df_w, w_dates[w_idx]
      )
      if sh_price is None or conf_dt is None or w_dates[w_idx] <= conf_dt:
        w_idx += 1
        continue

      crossed = (
          (
              float(w_closes[w_idx - 1]) <= sh_price
              and float(w_closes[w_idx]) > sh_price
          )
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

      start_d_idx = int(np.searchsorted(d_dates, entry_dt_obj, side="right"))
      if start_d_idx >= len(d_highs):
        w_idx += 1
        continue

      # Realistic Fill Guard on next trading day after weekly close
      next_open = float(d_opens[start_d_idx])
      max_allowed_fill = sh_price * (1.0 + MAX_GAP_UP_PCT)
      if next_open > max_allowed_fill:
        w_idx += 1
        continue

      entry_price = round(max(sh_price, next_open), 2)

      conf_pos = int(np.searchsorted(w_dates, conf_dt))
      sl_ref_low = float(np.min(w_lows[conf_pos : w_idx + 1]))
      sl_price = round(min(sl_ref_low, float(w_lows[w_idx])) * 0.995, 2)
      if sl_price >= entry_price:
        sl_price = round(entry_price * 0.95, 2)

      if next_open <= sl_price:
        w_idx += 1
        continue

      risk_pts = entry_price - sl_price
      if risk_pts <= 0 or (risk_pts / entry_price) > MAX_RISK_PCT:
        w_idx += 1
        continue

      entry_dt_str = entry_dt_obj.strftime("%Y-%m-%d")
      exec_dt_str = d_dates[start_d_idx].strftime("%Y-%m-%d")
      max_exit_d_idx = start_d_idx - 1

      for tgt_pct in FIXED_TARGET_PCTS:
        sim = simulate_fixed_pct_daily(
            d_highs,
            d_lows,
            d_dates,
            start_d_idx,
            entry_price,
            sl_price,
            tgt_pct,
        )
        if sim is not None:
          res, pnl, exit_dt_str, ex_d_idx = sim
          tp_price = round(entry_price * (1.0 + (tgt_pct / 100.0)), 2)
          rows.append([
              sym_clean,
              entry_dt_str[:4],
              f"{tgt_pct:.1f}%",
              sh_price,
              sh_dt.strftime("%Y-%m-%d"),
              conf_dt.strftime("%Y-%m-%d"),
              entry_price,
              exec_dt_str,
              exit_dt_str,
              sl_price,
              tp_price,
              res,
              pnl,
          ])
          if ex_d_idx > max_exit_d_idx:
            max_exit_d_idx = ex_d_idx

      if max_exit_d_idx >= start_d_idx:
        exit_dt_obj = d_dates[max_exit_d_idx]
        next_w_idx = int(np.searchsorted(w_dates, exit_dt_obj, side="right"))
        w_idx = max(w_idx + 1, next_w_idx)
      else:
        w_idx += 1

    return rows
  except Exception:
    return []


# -------------------------------------------------------------
# 2. RUN FIXED-% TARGET SWEEP WITH FILL GUARD & SAVE TO SHEET
# -------------------------------------------------------------
all_rows = []
t0 = time.time()
total_stocks = len(STOCKS)

for i, sym in enumerate(STOCKS, start=1):
  all_rows.extend(backtest_fixed_pct_fill_guard_sweep(sym))
  if i % 50 == 0 or i == total_stocks:
    elapsed = round(time.time() - t0, 1)
    print(
        f"⏳ Progress: {i}/{total_stocks} stocks | Rows found: {len(all_rows)}"
        f" | Elapsed: {elapsed}s",
        flush=True,
    )

if all_rows:
  cols = [
      "Symbol",
      "Year",
      "Target_Pct",
      "Conf_Wk_Swing_High",
      "Swing_High_Date",
      "Pullback_Conf_Date",
      "Actual_Entry_Price",
      "Exec_Start_Date",
      "Exit_Date",
      "SL_Price",
      "TP_Price",
      "Result",
      "PnL_%",
  ]
  df_all = pd.DataFrame(all_rows, columns=cols)

  print("\n===========================================================")
  print(" FIXED % TARGET COMPARISON (WITH REALISTIC FILL GUARD)")
  print("===========================================================")
  for tgt_pct in FIXED_TARGET_PCTS:
    label = f"{tgt_pct:.1f}%"
    grp = df_all[df_all["Target_Pct"] == label]
    if grp.empty:
      print(f" TARGET {label:>5} | Trades:    0 | Win Rate:    0.00% | PnL:     0.00%")
      continue
    g_tot = len(grp)
    g_w = len(grp[grp["Result"] == "WIN"])
    g_l = len(grp[grp["Result"] == "LOSS"])
    g_wr = round((g_w / g_tot) * 100, 2)
    g_pnl = round(grp["PnL_%"].sum(), 2)
    num_years = max(1, grp["Year"].nunique())
    avg_yr = round(g_tot / num_years, 1)
    print(
        f" TARGET {label:>5} | Trades: {g_tot:<4} (~{avg_yr}/yr) | Wins: {g_w:<4}"
        f" | Losses: {g_l:<4} | Win Rate: {g_wr:>6}% | PnL: {g_pnl:>8}%"
    )
  print("===========================================================")

  try:
    titles = [x.title for x in sh.worksheets()]
    ws = (
        sh.worksheet(TAB_NAME)
        if TAB_NAME in titles
        else sh.add_worksheet(TAB_NAME, max(4000, len(all_rows) + 20), 14)
    )
    ws.clear()
    ws.append_row([
        "WEEKLY LL/LH -> SH CROSS (FILL GUARD SWEEP"
        f" {FIXED_TARGET_PCTS}) | {datetime.now(IST).strftime('%d-%b-%Y')}"
    ])
    ws.append_row(cols)
    ws.append_rows(all_rows, value_input_option="USER_ENTERED")
    print(f"✅ Saved fill-guard sweep log to '{TAB_NAME}'!")
  except Exception as e:
    print(f"❌ Sheet update error: {e}")
else:
  print("⚠️ Koi trade nahi mili.")
    
