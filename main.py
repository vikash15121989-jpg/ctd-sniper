from __future__ import annotations

import json
import os
import time
import gspread
import numpy as np
import pandas as pd
import yfinance as yf

# ---------------- SETTINGS ----------------
SHEET_NAME = "CTD_Sniper"
WATCHLIST_TAB = "Watchlist"
OUTPUT_TAB = "Backtest_CHoCH_PP"

PERIOD = "3y"
LOOKBACK_20D = 20
MIN_TURNOVER = 40_000_000          # ₹4 Cr minimum 20D avg turnover

PIVOT_LR_WEEKLY = 3                # 3L + 3R weekly swing high
DOWN_DAYS_LOOKBACK = 10            # Pocket Pivot: last 10 down-days max vol
MAX_PP_WAIT_DAYS = 20              # CHoCH ke baad Pocket Pivot window
MAX_ENTRY_WAIT_DAYS = 5            # PP ke baad PP_High trigger window
SL_PCT = 0.02                      # Fixed 2% SL below entry
MAX_HOLD_DAYS = 15

CAPITAL_PER_TRADE = 100_000.0
RISK_BUDGET_PCT = 0.01
SLIPPAGE_PCT = 0.001
TARGET_PCT_LADDER = [2.0, 3.0, 4.0, 5.0, 6.0, 8.0, 10.0]

PROGRESS_EVERY = 50
SLEEP_BETWEEN_STOCKS = 0.08

NON_STOCK_KEYWORDS = (
    "BEES", "ETF", "GOLD", "SILVER", "NIFTY", "LIQUID",
    "SENSEX", "FINNIFTY", "MIDCPNIFTY", "NEXT50", "MON100", "MAFANG",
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
  return not any(kw in c for kw in NON_STOCK_KEYWORDS)


def normalize_ohlcv(df: pd.DataFrame) -> pd.DataFrame:
  if df is None or df.empty:
    return pd.DataFrame()
  if isinstance(df.columns, pd.MultiIndex):
    df.columns = df.columns.get_level_values(0)
  df = df.dropna(subset=["Open", "High", "Low", "Close", "Volume"]).copy()
  if df.index.tz is not None:
    df.index = df.index.tz_localize(None)
  return df


def find_weekly_swings(df_w: pd.DataFrame, lr: int = PIVOT_LR_WEEKLY) -> tuple[list[dict], list[dict]]:
  highs = df_w["High"].to_numpy(dtype=float)
  lows = df_w["Low"].to_numpy(dtype=float)
  dates = df_w.index
  n = len(df_w)

  sh_list, sl_list = [], []
  for i in range(lr, n - lr):
    if highs[i] > float(np.max(highs[i - lr : i])) and highs[i] >= float(np.max(highs[i + 1 : i + lr + 1])):
      sh_list.append({"idx": i, "price": float(highs[i]), "date": dates[i]})
    if lows[i] < float(np.min(lows[i - lr : i])) and lows[i] <= float(np.min(lows[i + 1 : i + lr + 1])):
      sl_list.append({"idx": i, "price": float(lows[i]), "date": dates[i]})
  return sh_list, sl_list


def is_pocket_pivot(closes: np.ndarray, vols: np.ndarray, idx: int, lookback: int = DOWN_DAYS_LOOKBACK) -> bool:
  if idx <= 0:
    return False
  if closes[idx] <= closes[idx - 1]:
    return False

  down_vols: list[float] = []
  for j in range(idx - 1, -1, -1):
    if closes[j] < closes[j - 1] if j > 0 else False:
      down_vols.append(float(vols[j]))
      if len(down_vols) >= lookback:
        break

  if not down_vols:
    return False
  return float(vols[idx]) > max(down_vols)


def extract_trades(df_d: pd.DataFrame, df_w: pd.DataFrame) -> list[dict]:
  sh_list, sl_list = find_weekly_swings(df_w, PIVOT_LR_WEEKLY)
  if len(sh_list) < 2:
    return []

  closes = df_d["Close"].to_numpy(dtype=float)
  highs = df_d["High"].to_numpy(dtype=float)
  lows = df_d["Low"].to_numpy(dtype=float)
  vols = df_d["Volume"].to_numpy(dtype=float)
  avg_to = df_d["AvgTO_20D"].to_numpy(dtype=float)
  dates = df_d.index
  n_d = len(df_d)

  trades: list[dict] = []
  used_sh_dates: set[str] = set()

  for pos in range(1, len(sh_list)):
    sh = sh_list[pos]
    prev_sh = sh_list[pos - 1]
    sh_key = sh["date"].strftime("%Y-%m-%d")
    if sh_key in used_sh_dates:
      continue

    # Downtrend context: LH + prior LL
    if not (sh["price"] < prev_sh["price"]):
      continue
    prior_lows = [sl for sl in sl_list if sl["idx"] < sh["idx"]]
    if len(prior_lows) < 2 or not (prior_lows[-1]["price"] < prior_lows[-2]["price"]):
      continue

    conf_idx = min(len(df_w) - 1, sh["idx"] + PIVOT_LR_WEEKLY)
    conf_date = df_w.index[conf_idx]
    start_i = int(np.searchsorted(dates, conf_date, side="right"))
    if start_i >= n_d - 3:
      continue

    # 1) CHoCH: 3L+3R Swing High ke upar daily close
    choch_i = None
    for i in range(start_i, n_d - 2):
      if closes[i] > sh["price"]:
        choch_i = i
        break
    if choch_i is None:
      continue

    # 2) CHoCH ke baad Pocket Pivot
    pp_i = None
    pp_end = min(n_d - 2, choch_i + MAX_PP_WAIT_DAYS)
    for i in range(choch_i + 1, pp_end + 1):
      if np.isnan(avg_to[i]) or avg_to[i] < MIN_TURNOVER:
        continue
      if is_pocket_pivot(closes, vols, i, DOWN_DAYS_LOOKBACK):
        pp_i = i
        break
    if pp_i is None:
      continue

    # 3) Entry Pocket Pivot ke High par
    pp_high = float(highs[pp_i])
    entry_i = None
    trig_end = min(n_d - 2, pp_i + MAX_ENTRY_WAIT_DAYS)
    for i in range(pp_i + 1, trig_end + 1):
      if highs[i] >= pp_high:
        entry_i = i
        break
    if entry_i is None:
      continue

    used_sh_dates.add(sh_key)
    entry_px = pp_high
    sl_px = round(entry_px * (1.0 - SL_PCT), 2)
    end_i = min(n_d - 1, entry_i + MAX_HOLD_DAYS)
    if end_i <= entry_i:
      continue

    trades.append({
        "entry": entry_px,
        "sl": sl_px,
        "fwd_highs": highs[entry_i + 1 : end_i + 1],
        "fwd_lows": lows[entry_i + 1 : end_i + 1],
        "fwd_closes": closes[entry_i + 1 : end_i + 1],
    })

  return trades


def evaluate(trades: list[dict]) -> pd.DataFrame:
  total = len(trades)
  rows = []
  for tgt in TARGET_PCT_LADDER:
    tp_mult = 1.0 + tgt / 100.0
    hits_before_sl = 0
    gross_list, net_list = [], []

    for t in trades:
      entry, sl = t["entry"], t["sl"]
      tp = entry * tp_mult
      qty = (CAPITAL_PER_TRADE * RISK_BUDGET_PCT) / max(entry - sl, 1e-4)

      exit_px = t["fwd_closes"][-1]
      hit_tp = False
      for h_val, l_val in zip(t["fwd_highs"], t["fwd_lows"]):
        if l_val <= sl:
          exit_px = sl
          break
        if h_val >= tp:
          exit_px = tp
          hit_tp = True
          break

      if hit_tp:
        hits_before_sl += 1

      gross = (exit_px - entry) * qty
      fee = (entry + exit_px) * qty * (SLIPPAGE_PCT / 2.0)
      gross_list.append(gross)
      net_list.append(gross - fee)

    g_arr = np.array(gross_list, dtype=float)
    n_arr = np.array(net_list, dtype=float)
    cum = np.cumsum(n_arr)
    max_dd = float(np.min(cum - np.maximum.accumulate(cum))) if len(cum) else 0.0
    gp = float(np.sum(n_arr[n_arr > 0])) if np.any(n_arr > 0) else 0.0
    gl = abs(float(np.sum(n_arr[n_arr < 0]))) if np.any(n_arr < 0) else 0.0
    pf = round(gp / gl, 2) if gl > 0 else np.inf

    rows.append({
        "Target_%": f"{tgt:.1f}%",
        "Trades": total,
        "Win_Before_SL_%": round((hits_before_sl / max(total, 1)) * 100, 1),
        "Gross_PnL_Rs": round(float(np.sum(g_arr)), 0),
        "Net_PnL_Rs": round(float(np.sum(n_arr)), 0),
        "Expectancy_Rs": round(float(np.mean(n_arr)), 0),
        "PF": pf,
        "Max_DD_Rs": round(max_dd, 0),
    })
  return pd.DataFrame(rows)


def main():
  gc = gspread.service_account_from_dict(json.loads(os.environ["GSHEET_KEY"]))
  sh = gc.open(SHEET_NAME)
  raw = sh.worksheet(WATCHLIST_TAB).col_values(1)
  stocks = list(dict.fromkeys([clean_symbol(s) for s in raw if is_equity_stock(s)]))
  print(f"Loaded {len(stocks)} stocks", flush=True)

  all_trades = []
  t0 = time.time()
  for i, sym in enumerate(stocks, start=1):
    try:
      df_d = normalize_ohlcv(
          yf.download(f"{sym}.NS", period=PERIOD, interval="1d", auto_adjust=False, progress=False, threads=False, timeout=15)
      )
      df_w = normalize_ohlcv(
          yf.download(f"{sym}.NS", period=PERIOD, interval="1wk", auto_adjust=False, progress=False, threads=False, timeout=15)
      )
      if not df_d.empty and not df_w.empty and len(df_d) >= LOOKBACK_20D + 5:
        df_d["AvgTO_20D"] = (df_d["Close"] * df_d["Volume"]).rolling(LOOKBACK_20D).mean()
        all_trades.extend(extract_trades(df_d, df_w))
    except Exception:
      pass
    if i % PROGRESS_EVERY == 0 or i == len(stocks):
      print(f"Progress: {i}/{len(stocks)} | Trades: {len(all_trades)} | {round(time.time()-t0, 1)}s", flush=True)
    time.sleep(SLEEP_BETWEEN_STOCKS)

  if not all_trades:
    print("No trades matched.")
    return

  df_res = evaluate(all_trades)
  print("\n" + df_res.to_string(index=False), flush=True)

  titles = [w.title for w in sh.worksheets()]
  ws = sh.worksheet(OUTPUT_TAB) if OUTPUT_TAB in titles else sh.add_worksheet(OUTPUT_TAB, 50, 12)
  ws.clear()
  ws.update(
      range_name="A1",
      values=[df_res.columns.tolist()] + df_res.astype(str).values.tolist(),
      value_input_option="USER_ENTERED",
  )
  print(f"Updated tab: {OUTPUT_TAB}", flush=True)


if __name__ == "__main__":
  main()
