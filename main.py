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
MIN_TURNOVER = 40_000_000        # ₹4 Cr minimum 20D avg turnover
VOL_LOOKBACK = 10                # Volume > last 10 trading days max volume
MAX_CLOSE_BELOW_SH_PCT = 0.02    # Valid while daily close >= sh_price * (1 - 0.02)
MAX_WAIT_DAYS = 20               # Max days after 10D vol breakout to wait for vol breakout entry
MAX_RISK_PCT = 0.12              # Max 12% risk cap from entry to SL
FIXED_TARGET_PCTS = [4.0, 6.0, 8.0, 10.0, 12.0]
PROGRESS_EVERY = 10              # Print progress every 10 stocks

SHEET_NAME = "CTD_Sniper"
WATCHLIST_TAB = "Watchlist"
TAB_NAME = "LOWEST_DT_SH_VOL_ENTRY_BT"

print(
    "=== CTD_SNIPER FAST BACKTEST: LOWEST DOWNTREND SH -> 10D VOL CROSS ->"
    f" 2% CLOSE HOLD -> VOL BREAKOUT @ BO_HIGH ({FIXED_TARGET_PCTS}) ===",
    flush=True,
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
  sh = gc.open(SHEET_NAME)
  raw = sh.worksheet(WATCHLIST_TAB).col_values(1)
  STOCKS = list(
      dict.fromkeys([s.strip().upper() for s in raw if is_equity_stock(s)])
  )
  print(f"✅ Loaded {len(STOCKS)} equity stocks.", flush=True)
except Exception as e:
  print(f"❌ Google Sheet Connection Error: {e}", flush=True)
  STOCKS = []


def precompute_lowest_dt_sh_array(highs: np.ndarray, lows: np.ndarray):
  """
    Precomputes for every bar `idx` the lowest confirmed downtrend (LL + LH)
    swing high whose confirmation index `j + 1 < idx`.
    Returns a list of length `n` with `(sh_idx, sh_conf_idx, sh_price)` or None.
    """
  n = len(highs)
  sh_list = []
  sl_list = []

  for j in range(1, n - 1):
    if highs[j] > highs[j - 1] and highs[j] >= highs[j + 1]:
      sh_list.append((j, j + 1, float(highs[j])))
    if lows[j] < lows[j - 1] and lows[j] <= lows[j + 1]:
      sl_list.append((j, j + 1, float(lows[j])))

  dt_candidates = []
  for h_idx, conf_idx, sh_price in sh_list:
    prior_hs = [val for (idx_h, _, val) in sh_list if idx_h < h_idx]
    prior_ls = [val for (idx_l, _, val) in sl_list if idx_l < h_idx]
    if len(prior_hs) < 2 or len(prior_ls) < 2:
      continue
    if prior_hs[-1] < prior_hs[-2] and prior_ls[-1] < prior_ls[-2]:
      dt_candidates.append((conf_idx, h_idx, sh_price))

  dt_candidates.sort(key=lambda x: x[0])

  result_by_idx = [None] * n
  cand_ptr = 0
  best_lowest = None

  for idx in range(n):
    while cand_ptr < len(dt_candidates) and dt_candidates[cand_ptr][0] < idx:
      conf_idx, h_idx, sh_price = dt_candidates[cand_ptr]
      cand = (h_idx, conf_idx, sh_price)
      if best_lowest is None or sh_price < best_lowest[2]:
        best_lowest = cand
      cand_ptr += 1
    result_by_idx[idx] = best_lowest

  return result_by_idx


def simulate_from_entry_level(
    highs, lows, dates, start_idx, entry_price, sl_price, target_pct
):
  """
    Waits for price to reach/cross `entry_price` (high of the high-volume breakout
    candle), then checks fixed `target_pct` vs structural `sl_price` on
    subsequent daily candles without look-ahead.
    """
  tp_price = round(entry_price * (1.0 + (target_pct / 100.0)), 2)
  n = len(highs)
  filled = False

  for idx in range(start_idx, n):
    if not filled:
      if float(lows[idx]) <= sl_price:
        return None
      if float(highs[idx]) >= entry_price:
        filled = True
        if float(lows[idx]) <= sl_price:
          pnl = round(((sl_price - entry_price) / entry_price) * 100.0, 2)
          return "LOSS", pnl, dates[idx].strftime("%Y-%m-%d"), idx
        if float(highs[idx]) >= tp_price:
          pnl = round(((tp_price - entry_price) / entry_price) * 100.0, 2)
          return "WIN", pnl, dates[idx].strftime("%Y-%m-%d"), idx
    else:
      if float(lows[idx]) <= sl_price:
        pnl = round(((sl_price - entry_price) / entry_price) * 100.0, 2)
        return "LOSS", pnl, dates[idx].strftime("%Y-%m-%d"), idx
      if float(highs[idx]) >= tp_price:
        pnl = round(((tp_price - entry_price) / entry_price) * 100.0, 2)
        return "WIN", pnl, dates[idx].strftime("%Y-%m-%d"), idx

  return None


def backtest_lowest_dt_sh_vol_entry(symbol: str):
  rows = []
  try:
    sym_clean = clean_symbol(symbol)
    ticker = f"{sym_clean}.NS"

    df = yf.download(
        ticker,
        start="2014-01-01",
        interval="1d",
        auto_adjust=False,
        progress=False,
        threads=False,
        timeout=15,
    )
    if df is None or df.empty:
      return rows

    if isinstance(df.columns, pd.MultiIndex):
      df.columns = df.columns.get_level_values(0)

    df.dropna(subset=["Open", "High", "Low", "Close", "Volume"], inplace=True)
    if df.index.tz is not None:
      df.index = df.index.tz_localize(None)

    if len(df) < 35:
      return rows

    df["Turnover"] = df["Close"] * df["Volume"]
    df["Avg_Turnover_20D"] = df["Turnover"].rolling(window=LOOKBACK_20D).mean()

    highs = df["High"].values.astype(float)
    lows = df["Low"].values.astype(float)
    closes = df["Close"].values.astype(float)
    vols = df["Volume"].values.astype(float)
    avg_to_arr = df["Avg_Turnover_20D"].values.astype(float)
    dates = df.index

    lowest_sh_by_idx = precompute_lowest_dt_sh_array(highs, lows)

    n = len(df)
    idx = VOL_LOOKBACK + 5

    while idx < n - 3:
      lowest_sh = lowest_sh_by_idx[idx]
      if lowest_sh is None:
        idx += 1
        continue

      sh_idx, sh_conf_idx, sh_price = lowest_sh
      start_bo = max(sh_conf_idx + 1, VOL_LOOKBACK, idx)

      bo_idx = None
      for b in range(start_bo, n - 2):
        crossed_sh = closes[b - 1] <= sh_price and closes[b] > sh_price
        max_10d_vol = float(np.max(vols[b - VOL_LOOKBACK : b]))
        if crossed_sh and vols[b] > max_10d_vol and vols[b] > 0:
          bo_idx = b
          break

      if bo_idx is None:
        break

      bo_high_entry = round(float(highs[bo_idx]), 2)
      min_close_allowed = sh_price * (1.0 - MAX_CLOSE_BELOW_SH_PCT)

      trigger_idx = None
      pullback_lows = []
      saw_pullback = False

      max_k = min(bo_idx + MAX_WAIT_DAYS, n - 2)
      for k in range(bo_idx + 1, max_k + 1):
        if closes[k] < min_close_allowed:
          break

        if closes[k] < closes[k - 1] or closes[k] < closes[bo_idx]:
          saw_pullback = True
          pullback_lows.append(float(lows[k]))

        if vols[k] > vols[k - 1] and (
            saw_pullback or closes[k] <= bo_high_entry
        ):
          trigger_idx = k
          pullback_lows.append(float(lows[k]))
          break

      if trigger_idx is None:
        idx = bo_idx + 1
        continue

      if np.isnan(avg_to_arr[trigger_idx]) or avg_to_arr[trigger_idx] < MIN_TURNOVER:
        idx = trigger_idx + 1
        continue

      ref_low = min(pullback_lows) if pullback_lows else float(lows[trigger_idx])
      sl_price = round(min(ref_low, min_close_allowed) * 0.995, 2)
      if sl_price >= bo_high_entry:
        sl_price = round(bo_high_entry * 0.96, 2)

      risk_pct = (bo_high_entry - sl_price) / bo_high_entry
      if risk_pct <= 0 or risk_pct > MAX_RISK_PCT:
        idx = trigger_idx + 1
        continue

      start_sim_idx = trigger_idx
      entry_dt_str = dates[trigger_idx].strftime("%Y-%m-%d")
      bo_dt_str = dates[bo_idx].strftime("%Y-%m-%d")
      sh_dt_str = dates[sh_idx].strftime("%Y-%m-%d")
      max_ex_idx = start_sim_idx

      for tgt_pct in FIXED_TARGET_PCTS:
        sim = simulate_from_entry_level(
            highs, lows, dates, start_sim_idx, bo_high_entry, sl_price, tgt_pct
        )
        if sim is not None:
          res, pnl, exit_dt_str, ex_idx = sim
          tp_price = round(bo_high_entry * (1.0 + (tgt_pct / 100.0)), 2)
          rows.append([
              sym_clean,
              entry_dt_str[:4],
              f"{tgt_pct:.1f}%",
              round(sh_price, 2),
              sh_dt_str,
              bo_dt_str,
              bo_high_entry,
              entry_dt_str,
              exit_dt_str,
              sl_price,
              tp_price,
              res,
              pnl,
          ])
          if ex_idx > max_ex_idx:
            max_ex_idx = ex_idx

      idx = max_ex_idx + 1

    return rows
  except Exception:
    return []


# -------------------------------------------------------------
# 2. RUN BACKTEST, PRINT ACCURACY BY % TARGET & SAVE TO SHEET
# -------------------------------------------------------------
all_rows = []
t0 = time.time()
total_stocks = len(STOCKS)

for i, sym in enumerate(STOCKS, start=1):
  all_rows.extend(backtest_lowest_dt_sh_vol_entry(sym))
  if i % PROGRESS_EVERY == 0 or i == total_stocks:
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
      "Lowest_DT_SH",
      "SH_Date",
      "10D_Vol_BO_Date",
      "BO_High_Entry",
      "Vol_BO_Trigger_Date",
      "Exit_Date",
      "SL_Price",
      "TP_Price",
      "Result",
      "PnL_%",
  ]
  df_all = pd.DataFrame(all_rows, columns=cols)

  print("\n===========================================================")
  print(" ACCURACY BY % TARGET (LOWEST DT SH -> 10D VOL -> VOL ENTRY)")
  print("===========================================================")
  for tgt_pct in FIXED_TARGET_PCTS:
    label = f"{tgt_pct:.1f}%"
    grp = df_all[df_all["Target_Pct"] == label]
    if grp.empty:
      print(f" TARGET {label:>5} | Trades:    0 | Accuracy:    0.00% | PnL:     0.00%")
      continue
    g_tot = len(grp)
    g_w = len(grp[grp["Result"] == "WIN"])
    g_l = len(grp[grp["Result"] == "LOSS"])
    g_acc = round((g_w / g_tot) * 100, 2)
    g_pnl = round(grp["PnL_%"].sum(), 2)
    num_years = max(1, grp["Year"].nunique())
    avg_yr = round(g_tot / num_years, 1)
    print(
        f" TARGET {label:>5} | Trades: {g_tot:<4} (~{avg_yr}/yr) | Wins: {g_w:<4}"
        f" | Losses: {g_l:<4} | Accuracy: {g_acc:>6}% | PnL: {g_pnl:>8}%"
    )
  print("===========================================================")

  try:
    titles = [x.title for x in sh.worksheets()]
    ws = (
        sh.worksheet(TAB_NAME)
        if TAB_NAME in titles
        else sh.add_worksheet(TAB_NAME, max(4000, len(all_rows) + 20), len(cols))
    )
    ws.clear()
    ws.append_row([
        "LOWEST DOWNTREND SH -> 10D VOL CROSS -> 2% CLOSE HOLD -> VOL ENTRY"
        f" ({FIXED_TARGET_PCTS}) | {datetime.now(IST).strftime('%d-%b-%Y')}"
    ])
    ws.append_row(cols)
    ws.append_rows(all_rows, value_input_option="USER_ENTERED")
    print(f"✅ Saved backtest log to '{TAB_NAME}'!", flush=True)
  except Exception as e:
    print(f"❌ Sheet update error: {e}", flush=True)
else:
  print("⚠️ Koi trade nahi mili.", flush=True)
    
