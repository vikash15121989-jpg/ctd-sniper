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
OUTPUT_TAB = "Backtest_Retest_PnL"

PERIOD = "3y"
LOOKBACK_20D = 20
MIN_TURNOVER = 40_000_000          # ₹4 Cr minimum 20D avg turnover

PIVOT_LR_WEEKLY = 3                # 3L + 3R weekly swing high
PREV_VOL_WEEKS = 5                 # Swing week vol > previous 5 weeks
POST_VOL_MIN_WEEKS = 3             # Swing week vol > post min 3 weeks
VOL_LOOKBACK_10D = 10              # Breakout vol > previous 10 trading days max vol
MAX_RETEST_WAIT_DAYS = 20          # Breakout ke baad retest window
RETEST_TOLERANCE_PCT = 0.015       # SH + 1.5% zone
LOW_VOL_RATIO = 0.65               # Retest vol < 65% of breakout vol
SL_PCT_FROM_SH = 0.02              # Exact 2% neeche SL
MAX_HOLD_DAYS = 15                 # Forward trading days after retest entry

CAPITAL_PER_TRADE = 100_000.0
RISK_BUDGET_PCT = 0.01             # 1% capital risk per trade
SLIPPAGE_PCT = 0.001               # 0.1% round-trip estimate

TARGET_PCT_LADDER = [2.0, 3.0, 4.0, 5.0, 6.0, 8.0, 10.0]

PROGRESS_EVERY = 50
SLEEP_BETWEEN_STOCKS = 0.10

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


def normalize_ohlcv(df: pd.DataFrame, require_volume: bool = True) -> pd.DataFrame:
  if df is None or df.empty:
    return pd.DataFrame()
  if isinstance(df.columns, pd.MultiIndex):
    df.columns = df.columns.get_level_values(0)
  req = ["Open", "High", "Low", "Close"] + (["Volume"] if require_volume else [])
  df = df.dropna(subset=req).copy()
  if df.index.tz is not None:
    df.index = df.index.tz_localize(None)
  return df


def find_weekly_pivots(df_w: pd.DataFrame) -> list[dict]:
  highs = df_w["High"].to_numpy(dtype=float)
  vols = df_w["Volume"].to_numpy(dtype=float)
  dates = df_w.index
  n = len(df_w)

  start_i = max(PIVOT_LR_WEEKLY, PREV_VOL_WEEKS)
  end_i = n - max(PIVOT_LR_WEEKLY, POST_VOL_MIN_WEEKS)
  pivots = []

  for i in range(start_i, end_i):
    is_3l3r = (
        highs[i] > float(np.max(highs[i - PIVOT_LR_WEEKLY : i]))
        and highs[i] >= float(np.max(highs[i + 1 : i + PIVOT_LR_WEEKLY + 1]))
    )
    if not is_3l3r:
      continue

    prev_max = float(np.max(vols[i - PREV_VOL_WEEKS : i]))
    post_end = min(n, i + max(POST_VOL_MIN_WEEKS, PIVOT_LR_WEEKLY) + 1)
    post_max = float(np.max(vols[i + 1 : post_end]))

    if vols[i] <= 0 or vols[i] <= prev_max or vols[i] <= post_max:
      continue

    conf_idx = min(n - 1, i + max(PIVOT_LR_WEEKLY, POST_VOL_MIN_WEEKS))
    pivots.append({
        "sh_price": float(highs[i]),
        "sh_vol": float(vols[i]),
        "conf_date": dates[conf_idx],
    })

  return pivots


def extract_first_retest_trades(df_d: pd.DataFrame, df_w: pd.DataFrame) -> list[dict]:
  pivots = find_weekly_pivots(df_w)
  if not pivots:
    return []

  highs = df_d["High"].to_numpy(dtype=float)
  lows = df_d["Low"].to_numpy(dtype=float)
  closes = df_d["Close"].to_numpy(dtype=float)
  vols = df_d["Volume"].to_numpy(dtype=float)
  avg_to = df_d["AvgTO_20D"].to_numpy(dtype=float)
  dates = df_d.index
  n_d = len(df_d)

  trades = []
  last_trade_end_idx = -1

  for p in pivots:
    sh = p["sh_price"]
    sl = round(sh * (1.0 - SL_PCT_FROM_SH), 2)
    if sl <= 0 or sl >= sh:
      continue

    start_idx = max(
        int(np.searchsorted(dates, p["conf_date"], side="right")),
        VOL_LOOKBACK_10D,
        last_trade_end_idx + 1,
    )
    if start_idx >= n_d - 4:
      continue

    # 1) Sirf PEHLA swing high cross (with >10D max volume + min turnover)
    bo_idx = None
    for d_i in range(start_idx, n_d - 2):
      if highs[d_i] > sh:
        if np.isnan(avg_to[d_i]) or avg_to[d_i] < MIN_TURNOVER:
          bo_idx = None
          break
        prev_10d_max = float(np.max(vols[d_i - VOL_LOOKBACK_10D : d_i]))
        if prev_10d_max > 0 and vols[d_i] > prev_10d_max:
          bo_idx = d_i
        break

    if bo_idx is None:
      continue

    bo_vol = float(vols[bo_idx])
    retest_top = sh * (1.0 + RETEST_TOLERANCE_PCT)

    # 2) Cross ke baad PEHLA pullback/retest (2% SL tootne se pehle)
    retest_idx = None
    retest_end = min(n_d - 2, bo_idx + MAX_RETEST_WAIT_DAYS)
    for r_i in range(bo_idx + 1, retest_end + 1):
      if lows[r_i] <= sl:
        break
      if lows[r_i] <= retest_top and vols[r_i] < (bo_vol * LOW_VOL_RATIO):
        retest_idx = r_i
        break

    if retest_idx is None:
      continue

    # 3) Entry at SH -> hold window -> lock pivot (no repeat trade)
    end_i = min(n_d - 1, retest_idx + MAX_HOLD_DAYS)
    if end_i > retest_idx:
      trades.append({
          "entry": sh,
          "sl": sl,
          "fwd_highs": highs[retest_idx + 1 : end_i + 1],
          "fwd_lows": lows[retest_idx + 1 : end_i + 1],
          "fwd_closes": closes[retest_idx + 1 : end_i + 1],
      })
      last_trade_end_idx = end_i

  return trades


def compute_pnl_table(trades: list[dict], mode: str = "risk_sized") -> pd.DataFrame:
  total = len(trades)
  rows = []

  for tgt_pct in TARGET_PCT_LADDER:
    mult = 1.0 + (tgt_pct / 100.0)
    raw_hits = 0
    before_sl_hits = 0
    days_list = []
    gross_pnls, net_pnls, wins, losses = [], [], [], []

    for t in trades:
      entry = float(t["entry"])
      sl = float(t["sl"])
      highs = list(t["fwd_highs"])
      lows = list(t["fwd_lows"])
      closes = list(t["fwd_closes"])
      tp = entry * mult

      for d_off, h_val in enumerate(highs, start=1):
        if h_val >= tp:
          raw_hits += 1
          days_list.append(d_off)
          break

      exit_px = closes[-1]
      hit_tp = False
      for h_val, l_val in zip(highs, lows):
        if l_val <= sl:
          exit_px = sl
          break
        if h_val >= tp:
          exit_px = tp
          hit_tp = True
          break

      if hit_tp:
        before_sl_hits += 1

      qty = (
          (CAPITAL_PER_TRADE * RISK_BUDGET_PCT) / max(entry - sl, 1e-4)
          if mode == "risk_sized"
          else CAPITAL_PER_TRADE / entry
      )

      gross = (exit_px - entry) * qty
      fee = (entry + exit_px) * qty * (SLIPPAGE_PCT / 2.0)
      net = gross - fee

      gross_pnls.append(gross)
      net_pnls.append(net)
      (wins if net > 0 else losses).append(net)

    g_arr = np.array(gross_pnls, dtype=float)
    n_arr = np.array(net_pnls, dtype=float)
    cum_pnl = np.cumsum(n_arr)
    max_dd = float(np.min(cum_pnl - np.maximum.accumulate(cum_pnl))) if len(cum_pnl) else 0.0

    gp = float(np.sum(n_arr[n_arr > 0])) if np.any(n_arr > 0) else 0.0
    gl = abs(float(np.sum(n_arr[n_arr < 0]))) if np.any(n_arr < 0) else 0.0
    pf = round(gp / gl, 2) if gl > 0 else np.inf

    rows.append({
        "Target_%": f"{tgt_pct:.1f}%",
        "Trades": total,
        "Raw_Win_%": f"{(raw_hits / total) * 100:.1f}%",
        "Win_Before_SL_%": f"{(before_sl_hits / total) * 100:.1f}%",
        "Avg_Days": round(float(np.mean(days_list)), 1) if days_list else 0.0,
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
  print(f"Loaded {len(stocks)} equity stocks from {SHEET_NAME} -> {WATCHLIST_TAB}", flush=True)

  all_trades = []
  t0 = time.time()

  for i, sym_clean in enumerate(stocks, start=1):
    try:
      ticker = f"{sym_clean}.NS"
      df_d = normalize_ohlcv(
          yf.download(
              ticker, period=PERIOD, interval="1d",
              auto_adjust=False, progress=False, threads=False, timeout=15,
          ),
          require_volume=True,
      )
      df_w = normalize_ohlcv(
          yf.download(
              ticker, period=PERIOD, interval="1wk",
              auto_adjust=False, progress=False, threads=False, timeout=15,
          ),
          require_volume=True,
      )
      if not df_d.empty and not df_w.empty and len(df_d) >= LOOKBACK_20D + 5:
        df_d["Turnover"] = df_d["Close"] * df_d["Volume"]
        df_d["AvgTO_20D"] = df_d["Turnover"].rolling(LOOKBACK_20D).mean()
        all_trades.extend(extract_first_retest_trades(df_d, df_w))
    except Exception:
      pass

    if i % PROGRESS_EVERY == 0 or i == len(stocks):
      print(
          f"Progress: {i}/{len(stocks)} | Trades: {len(all_trades)}"
          f" | Elapsed: {round(time.time() - t0, 1)}s",
          flush=True,
      )
    time.sleep(SLEEP_BETWEEN_STOCKS)

  if not all_trades:
    print("No trades matched.")
    return

  df_res = compute_pnl_table(all_trades, mode="risk_sized")
  print("\n" + df_res.to_string(index=False), flush=True)

  titles = [w.title for w in sh.worksheets()]
  ws_bt = (
      sh.worksheet(OUTPUT_TAB)
      if OUTPUT_TAB in titles
      else sh.add_worksheet(OUTPUT_TAB, 100, 15)
  )
  ws_bt.clear()
  payload = [df_res.columns.tolist()] + df_res.astype(str).values.tolist()
  ws_bt.update(range_name="A1", values=payload, value_input_option="USER_ENTERED")
  print(f"Updated tab: {OUTPUT_TAB}", flush=True)


if __name__ == "__main__":
  main()
