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
OUTPUT_TAB = "Backtest_SH_Vol10D"

PERIOD = "3y"
LOOKBACK_20D = 20
MIN_TURNOVER = 40_000_000          # ₹4 Cr minimum 20D avg turnover

PIVOT_LR_WEEKLY = 3                # 3L + 3R weekly swing
PREV_VOL_WEEKS = 5                 # Swing week vol > previous 5 weeks
POST_VOL_MIN_WEEKS = 3             # Swing week vol > post min 3 weeks
VOL_LOOKBACK_10D = 10              # Approach/breakout vol > previous 10D max

APPROACH_LOW_PCT = 0.97            # SH ke 3% neeche tak "paas"
APPROACH_HIGH_PCT = 1.015          # SH ke +1.5% tak
SL_PCT_FROM_SH = 0.02              # Fixed 2% SL below SH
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
  vols = df_w["Volume"].to_numpy(dtype=float)
  dates = df_w.index
  n = len(df_w)

  sh_list, sl_list = [], []
  for i in range(lr, n - lr):
    if highs[i] > float(np.max(highs[i - lr : i])) and highs[i] >= float(np.max(highs[i + 1 : i + lr + 1])):
      sh_list.append({"idx": i, "price": float(highs[i]), "vol": float(vols[i]), "date": dates[i]})
    if lows[i] < float(np.min(lows[i - lr : i])) and lows[i] <= float(np.min(lows[i + 1 : i + lr + 1])):
      sl_list.append({"idx": i, "price": float(lows[i]), "vol": float(vols[i]), "date": dates[i]})
  return sh_list, sl_list


def is_downtrend_at_sh(sh_list: list[dict], sl_list: list[dict], sh_pos: int) -> bool:
  if sh_pos < 1:
    return False
  curr_sh = sh_list[sh_pos]
  prev_sh = sh_list[sh_pos - 1]
  if not (curr_sh["price"] < prev_sh["price"]):
    return False

  prior_lows = [sl for sl in sl_list if sl["idx"] < curr_sh["idx"]]
  if len(prior_lows) < 2:
    return False
  return prior_lows[-1]["price"] < prior_lows[-2]["price"]


def get_valid_downtrend_sh(df_w: pd.DataFrame) -> dict | None:
  sh_list, sl_list = find_weekly_swings(df_w, PIVOT_LR_WEEKLY)
  vols = df_w["Volume"].to_numpy(dtype=float)
  n = len(df_w)

  for pos in range(len(sh_list) - 1, -1, -1):
    sh = sh_list[pos]
    idx = sh["idx"]
    if idx < PREV_VOL_WEEKS or (n - 1 - idx) < POST_VOL_MIN_WEEKS:
      continue
    if not is_downtrend_at_sh(sh_list, sl_list, pos):
      continue

    prev_vol_max = float(np.max(vols[idx - PREV_VOL_WEEKS : idx]))
    post_vol_max = float(np.max(vols[idx + 1 : n]))
    if vols[idx] <= 0 or vols[idx] <= prev_vol_max or vols[idx] <= post_vol_max:
      continue

    conf_idx = min(n - 1, idx + max(PIVOT_LR_WEEKLY, POST_VOL_MIN_WEEKS))
    return {
        "sh_price": sh["price"],
        "conf_date": df_w.index[conf_idx],
    }
  return None


def extract_trades(df_d: pd.DataFrame, df_w: pd.DataFrame) -> list[dict]:
  piv = get_valid_downtrend_sh(df_w)
  if piv is None:
    return []

  sh = piv["sh_price"]
  sl = round(sh * (1.0 - SL_PCT_FROM_SH), 2)
  highs = df_d["High"].to_numpy(dtype=float)
  lows = df_d["Low"].to_numpy(dtype=float)
  closes = df_d["Close"].to_numpy(dtype=float)
  vols = df_d["Volume"].to_numpy(dtype=float)
  avg_to = df_d["AvgTO_20D"].to_numpy(dtype=float)
  dates = df_d.index
  n_d = len(df_d)

  start_idx = max(int(np.searchsorted(dates, piv["conf_date"], side="right")), VOL_LOOKBACK_10D)
  if start_idx >= n_d - 2:
    return []

  # Jab price SH ke paas aaye aur daily vol > 10D max ho (pehla trigger = one-shot)
  trigger_idx = None
  for i in range(start_idx, n_d - 1):
    if lows[i] <= sl:
      break
    near_sh = (highs[i] >= sh * APPROACH_LOW_PCT) and (lows[i] <= sh * APPROACH_HIGH_PCT)
    if not near_sh:
      continue
    if np.isnan(avg_to[i]) or avg_to[i] < MIN_TURNOVER:
      continue
    prev_10d_max = float(np.max(vols[i - VOL_LOOKBACK_10D : i]))
    if prev_10d_max > 0 and vols[i] > prev_10d_max:
      trigger_idx = i
      break

  if trigger_idx is None:
    return []

  end_i = min(n_d - 1, trigger_idx + MAX_HOLD_DAYS)
  if end_i <= trigger_idx:
    return []

  return [{
      "entry": sh,
      "sl": sl,
      "fwd_highs": highs[trigger_idx + 1 : end_i + 1],
      "fwd_lows": lows[trigger_idx + 1 : end_i + 1],
      "fwd_closes": closes[trigger_idx + 1 : end_i + 1],
  }]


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
      df_d = normalize_ohlcv(yf.download(f"{sym}.NS", period=PERIOD, interval="1d", auto_adjust=False, progress=False, threads=False, timeout=15))
      df_w = normalize_ohlcv(yf.download(f"{sym}.NS", period=PERIOD, interval="1wk", auto_adjust=False, progress=False, threads=False, timeout=15))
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
  ws.update(range_name="A1", values=[df_res.columns.tolist()] + df_res.astype(str).values.tolist(), value_input_option="USER_ENTERED")
  print(f"Updated tab: {OUTPUT_TAB}", flush=True)


if __name__ == "__main__":
  main()
