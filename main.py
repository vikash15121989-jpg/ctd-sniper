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
PIVOT_LR_WEEKLY = 3              # 3L + 3R on weekly candles
RECENT_CHOCH_DAYS = 30           # Show active weekly CHoCH + 10D vol setups from last 30 trading days
PROGRESS_EVERY = 10              # Print progress every 10 stocks

SHEET_NAME = "CTD_Sniper"
WATCHLIST_TAB = "Watchlist"
TAB_1_NAME = "LOWEST_DT_SH_VOL_ENTRY_BT"
TAB_2_NAME = "WK_3L3R_CHOCH_10D_VOL"

print(
    "=== CTD_SNIPER DUAL-TAB RUNNER: [1] LOWEST DT SH BACKTEST +"
    " [2] WEEKLY 3L+3R CHOCH & 10D MAX VOL SCANNER ===",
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


def run_tab1_backtest(
    sym_clean: str,
    highs: np.ndarray,
    lows: np.ndarray,
    closes: np.ndarray,
    vols: np.ndarray,
    avg_to_arr: np.ndarray,
    dates: pd.DatetimeIndex,
):
  """Logic 1: Daily Lowest Downtrend SH -> 10D Vol Cross -> 2% Close Hold -> Vol Entry."""
  rows = []
  n = len(highs)
  if n < 35:
    return rows

  lowest_sh_by_idx = precompute_lowest_dt_sh_array(highs, lows)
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


def scan_tab2_weekly_3l3r_choch_10d_vol(
    sym_clean: str,
    df_d: pd.DataFrame,
    highs: np.ndarray,
    lows: np.ndarray,
    closes: np.ndarray,
    vols: np.ndarray,
    avg_to_arr: np.ndarray,
    dates: pd.DatetimeIndex,
):
  """
    Logic 2: Finds stocks where Weekly 3L+3R Downtrend CHoCH has formed AND
    volume > last 10 trading days max volume has occurred.
    """
  n_d = len(df_d)
  if n_d < 60:
    return None

  latest_avg_to = float(avg_to_arr[-1])
  if np.isnan(latest_avg_to) or latest_avg_to < MIN_TURNOVER:
    return None

  # Resample daily OHLCV into weekly bars (Monday-Friday week ending Friday)
  df_w = (
      df_d.resample("W-FRI")
      .agg({
          "Open": "first",
          "High": "max",
          "Low": "min",
          "Close": "last",
          "Volume": "sum",
      })
      .dropna(subset=["Open", "High", "Low", "Close"])
  )

  n_w = len(df_w)
  lr = PIVOT_LR_WEEKLY
  if n_w < (lr * 2 + 4):
    return None

  w_highs = df_w["High"].values.astype(float)
  w_lows = df_w["Low"].values.astype(float)
  w_dates = df_w.index

  wk_sh_list = []
  wk_sl_list = []

  for i in range(lr, n_w - lr):
    if w_highs[i] > np.max(w_highs[i - lr : i]) and w_highs[i] >= np.max(
        w_highs[i + 1 : i + lr + 1]
    ):
      wk_sh_list.append((i, i + lr, float(w_highs[i])))
    if w_lows[i] < np.min(w_lows[i - lr : i]) and w_lows[i] <= np.min(
        w_lows[i + 1 : i + lr + 1]
    ):
      wk_sl_list.append((i, i + lr, float(w_lows[i])))

  # Find latest confirmed Weekly 3L+3R swing high formed in a downtrend (LL + LH)
  latest_dt_wk_sh = None
  for h_idx, h_conf_idx, sh_price in wk_sh_list:
    prior_hs = [val for (idx_h, _, val) in wk_sh_list if idx_h < h_idx]
    prior_ls = [val for (idx_l, _, val) in wk_sl_list if idx_l < h_idx]
    if len(prior_hs) < 2 or len(prior_ls) < 2:
      continue
    if prior_hs[-1] < prior_hs[-2] and prior_ls[-1] < prior_ls[-2]:
      latest_dt_wk_sh = (h_idx, h_conf_idx, sh_price)

  if latest_dt_wk_sh is None:
    return None

  h_idx, h_conf_idx, wk_sh_price = latest_dt_wk_sh
  wk_sh_dt = w_dates[h_idx]
  wk_conf_dt = w_dates[h_conf_idx]

  # Map confirmation date onto daily index
  conf_d_idx = int(np.searchsorted(dates, wk_conf_dt, side="left"))
  if conf_d_idx >= n_d - 1:
    return None

  # Check when Weekly 3L+3R CHoCH happened (daily close > wk_sh_price)
  choch_d_idx = None
  for d in range(max(conf_d_idx, 1), n_d):
    if closes[d - 1] <= wk_sh_price and closes[d] > wk_sh_price:
      choch_d_idx = d
      break

  if choch_d_idx is None:
    return None

  # Check if current price is still holding above CHoCH zone (not broken down deeply)
  cmp_price = round(float(closes[-1]), 2)
  if cmp_price < wk_sh_price * (1.0 - MAX_CLOSE_BELOW_SH_PCT):
    return None

  # Find latest day on or after CHoCH where volume > last 10 trading days max volume
  vol_10d_bo_idx = None
  search_vol_start = max(choch_d_idx, VOL_LOOKBACK)
  for b in range(n_d - 1, search_vol_start - 1, -1):
    max_10d_vol = float(np.max(vols[b - VOL_LOOKBACK : b]))
    if vols[b] > max_10d_vol and vols[b] > 0:
      vol_10d_bo_idx = b
      break

  if vol_10d_bo_idx is None:
    return None

  # Keep setups where the 10D volume breakout occurred recently (within RECENT_CHOCH_DAYS)
  days_since_vol_bo = (n_d - 1) - vol_10d_bo_idx
  if days_since_vol_bo > RECENT_CHOCH_DAYS:
    return None

  max_10d_prev = float(np.max(vols[vol_10d_bo_idx - VOL_LOOKBACK : vol_10d_bo_idx]))
  vol_multiple = round(float(vols[vol_10d_bo_idx]) / max(1.0, max_10d_prev), 2)
  bo_candle_high = round(float(highs[vol_10d_bo_idx]), 2)
  avg_to_cr = round(latest_avg_to / 10_000_000.0, 2)
  tv_url = f"https://in.tradingview.com/chart/?symbol=NSE:{sym_clean}"

  status = (
      "TODAY_10D_VOL_BO"
      if days_since_vol_bo == 0
      else f"ACTIVE_{days_since_vol_bo}D_AGO"
  )

  return [
      sym_clean,
      status,
      cmp_price,
      round(wk_sh_price, 2),
      wk_sh_dt.strftime("%Y-%m-%d"),
      dates[choch_d_idx].strftime("%Y-%m-%d"),
      dates[vol_10d_bo_idx].strftime("%Y-%m-%d"),
      vol_multiple,
      bo_candle_high,
      avg_to_cr,
      tv_url,
  ]


def process_symbol(symbol: str):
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
      return [], None

    if isinstance(df.columns, pd.MultiIndex):
      df.columns = df.columns.get_level_values(0)

    df.dropna(subset=["Open", "High", "Low", "Close", "Volume"], inplace=True)
    if df.index.tz is not None:
      df.index = df.index.tz_localize(None)

    if len(df) < 35:
      return [], None

    df["Turnover"] = df["Close"] * df["Volume"]
    df["Avg_Turnover_20D"] = df["Turnover"].rolling(window=LOOKBACK_20D).mean()

    highs = df["High"].values.astype(float)
    lows = df["Low"].values.astype(float)
    closes = df["Close"].values.astype(float)
    vols = df["Volume"].values.astype(float)
    avg_to_arr = df["Avg_Turnover_20D"].values.astype(float)
    dates = df.index

    tab1_rows = run_tab1_backtest(
        sym_clean, highs, lows, closes, vols, avg_to_arr, dates
    )
    tab2_row = scan_tab2_weekly_3l3r_choch_10d_vol(
        sym_clean, df, highs, lows, closes, vols, avg_to_arr, dates
    )
    return tab1_rows, tab2_row
  except Exception:
    return [], None


# -------------------------------------------------------------
# 2. RUN BOTH LOGICS & WRITE BOTH TABS TO GOOGLE SHEETS
# -------------------------------------------------------------
all_tab1_rows = []
all_tab2_rows = []
t0 = time.time()
total_stocks = len(STOCKS)

for i, sym in enumerate(STOCKS, start=1):
  t1_rows, t2_row = process_symbol(sym)
  if t1_rows:
    all_tab1_rows.extend(t1_rows)
  if t2_row is not None:
    all_tab2_rows.append(t2_row)

  if i % PROGRESS_EVERY == 0 or i == total_stocks:
    elapsed = round(time.time() - t0, 1)
    print(
        f"⏳ Progress: {i}/{total_stocks} stocks | Tab1 Rows: {len(all_tab1_rows)}"
        f" | Tab2 Weekly CHoCH+10DVol: {len(all_tab2_rows)} | Elapsed: {elapsed}s",
        flush=True,
    )

# --- SAVE TAB 1: LOWEST_DT_SH_VOL_ENTRY_BT ---
if all_tab1_rows:
  cols_1 = [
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
  df_all = pd.DataFrame(all_tab1_rows, columns=cols_1)

  print("\n===========================================================")
  print(" TAB 1 SUMMARY: LOWEST DT SH -> 10D VOL -> VOL ENTRY")
  print("===========================================================")
  for tgt_pct in FIXED_TARGET_PCTS:
    label = f"{tgt_pct:.1f}%"
    grp = df_all[df_all["Target_Pct"] == label]
    if grp.empty:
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
    ws1 = (
        sh.worksheet(TAB_1_NAME)
        if TAB_1_NAME in titles
        else sh.add_worksheet(
            TAB_1_NAME, max(4000, len(all_tab1_rows) + 20), len(cols_1)
        )
    )
    ws1.clear()
    ws1.append_row([
        "LOWEST DOWNTREND SH -> 10D VOL CROSS -> 2% CLOSE HOLD -> VOL ENTRY"
        f" ({FIXED_TARGET_PCTS}) | {datetime.now(IST).strftime('%d-%b-%Y')}"
    ])
    ws1.append_row(cols_1)
    ws1.append_rows(all_tab1_rows, value_input_option="USER_ENTERED")
    print(f"✅ Saved Tab 1 to '{TAB_1_NAME}'!", flush=True)
  except Exception as e:
    print(f"❌ Tab 1 update error: {e}", flush=True)

# --- SAVE TAB 2: WK_3L3R_CHOCH_10D_VOL ---
cols_2 = [
    "Symbol",
    "Status",
    "CMP",
    "Wk_3L3R_CHoCH_SH",
    "Wk_SH_Date",
    "CHoCH_Cross_Date",
    "10D_MaxVol_Date",
    "Vol_vs_10DMax_X",
    "Vol_BO_Candle_High",
    "Avg_Turnover_Cr",
    "TradingView",
]

all_tab2_rows.sort(key=lambda r: (r[6], r[7]), reverse=True)
print(
    f"\n✅ Tab 2 ('{TAB_2_NAME}') Matches Found: {len(all_tab2_rows)}",
    flush=True,
)
for r in all_tab2_rows[:20]:
  print(
      f"  {r[0]:<12} | {r[1]:<18} | CMP: {r[2]:<8} | Wk_SH: {r[3]:<8}"
      f" | CHoCH: {r[5]} | 10DVol: {r[6]} ({r[7]}x) | BO_High: {r[8]}",
      flush=True,
  )

try:
  titles = [x.title for x in sh.worksheets()]
  ws2 = (
      sh.worksheet(TAB_2_NAME)
      if TAB_2_NAME in titles
      else sh.add_worksheet(
          TAB_2_NAME, max(1000, len(all_tab2_rows) + 20), len(cols_2)
      )
  )
  ws2.clear()
  ws2.append_row([
      "WEEKLY 3L+3R DOWNTREND CHoCH + >10D MAX VOLUME STOCKS |"
      f" {datetime.now(IST).strftime('%d-%b-%Y %I:%M %p IST')}"
  ])
  ws2.append_row(cols_2)
  if all_tab2_rows:
    ws2.append_rows(all_tab2_rows, value_input_option="USER_ENTERED")
  print(f"✅ Saved Tab 2 to '{TAB_2_NAME}'!", flush=True)
except Exception as e:
  print(f"❌ Tab 2 update error: {e}", flush=True)
    
