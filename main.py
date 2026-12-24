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

PERIOD = "3y"
LOOKBACK_20D = 20
MIN_TURNOVER = 40_000_000        # ₹4 Cr minimum 20D avg turnover
PIVOT_LR_WEEKLY = 3              # 3L + 3R weekly swing high
PREV_VOL_WEEKS = 5               # Swing week vol > previous 5 weeks
POST_VOL_MIN_WEEKS = 3           # Swing week vol > post min 3 weeks
VOL_LOOKBACK_10D = 10            # Daily vol > previous 10 trading days max vol
PRE_CROSS_VOL_WINDOW = 10        # Cross se pehle kitne days mein >10D vol spike check karna hai
MAX_HOLD_DAYS = 15               # Forward trading days after entry
MAX_RISK_PCT = 0.12              # Max 12% risk cap from entry to SL
CAPITAL_PER_TRADE = 100_000.0
RISK_BUDGET_PCT = 0.01
SLIPPAGE_PCT = 0.001
PROGRESS_EVERY = 50
SLEEP_BETWEEN_STOCKS = 0.10

TARGET_PCT_LADDER = [2.0, 3.0, 4.0, 5.0, 6.0, 8.0, 10.0]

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


def load_watchlist() -> list[str]:
  gc = gspread.service_account_from_dict(json.loads(os.environ["GSHEET_KEY"]))
  sh = gc.open(SHEET_NAME)
  raw = sh.worksheet(WATCHLIST_TAB).col_values(1)
  return list(dict.fromkeys([clean_symbol(s) for s in raw if is_equity_stock(s)]))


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


def find_weekly_3l3r_vol_pivots(df_w: pd.DataFrame) -> list[dict]:
  highs = df_w["High"].values.astype(float)
  lows = df_w["Low"].values.astype(float)
  vols = df_w["Volume"].values.astype(float)
  dates = df_w.index

  lr = PIVOT_LR_WEEKLY
  start_i = max(lr, PREV_VOL_WEEKS)
  end_i = len(df_w) - max(lr, POST_VOL_MIN_WEEKS)
  pivots = []

  for i in range(start_i, end_i):
    # 1) Weekly 3L + 3R swing high
    if not (
        highs[i] > float(np.max(highs[i - lr : i]))
        and highs[i] >= float(np.max(highs[i + 1 : i + lr + 1]))
    ):
      continue

    # 2) Swing week vol > previous 5 weeks
    if vols[i] <= 0 or vols[i] <= float(np.max(vols[i - PREV_VOL_WEEKS : i])):
      continue

    # 3) Swing week vol > post min 3 weeks (and any extra available weeks up to confirmation)
    post_end = min(len(df_w), i + max(POST_VOL_MIN_WEEKS, lr) + 1)
    if vols[i] <= float(np.max(vols[i + 1 : post_end])):
      continue

    pivots.append({
        "sh_price": float(highs[i]),
        "sh_low": float(lows[i]),
        "conf_date": dates[i + max(lr, POST_VOL_MIN_WEEKS)],
    })

  return pivots


def has_pre_cross_10d_vol_spike(vols: np.ndarray, cross_idx: int) -> bool:
  """Cross se pehle ki window mein koi candle jiska volume > uske previous 10 days max volume."""
  start_k = max(VOL_LOOKBACK_10D, cross_idx - PRE_CROSS_VOL_WINDOW)
  for k in range(start_k, cross_idx):
    prev_10d_max = float(np.max(vols[k - VOL_LOOKBACK_10D : k]))
    if prev_10d_max > 0 and vols[k] > prev_10d_max:
      return True
  return False


def backtest_symbol(df_d: pd.DataFrame, df_w: pd.DataFrame) -> list[dict]:
  pivots = find_weekly_3l3r_vol_pivots(df_w)
  if not pivots:
    return []

  d_highs = df_d["High"].values.astype(float)
  d_lows = df_d["Low"].values.astype(float)
  d_closes = df_d["Close"].values.astype(float)
  d_vols = df_d["Volume"].values.astype(float)
  d_avg_to = df_d["AvgTO_20D"].values.astype(float)
  d_dates = df_d.index

  trades = []
  for p in pivots:
    sh_price = p["sh_price"]
    start_idx = int(np.searchsorted(d_dates, p["conf_date"], side="right"))
    if start_idx >= len(df_d) - 2:
      continue

    entry_idx = None
    for d_i in range(start_idx, len(df_d) - 1):
      if d_highs[d_i] >= sh_price:
        if np.isnan(d_avg_to[d_i]) or d_avg_to[d_i] < MIN_TURNOVER:
          break
        # Pehle check karo ki cross se pehle >10D max volume candle aayi thi ya nahi
        if has_pre_cross_10d_vol_spike(d_vols, d_i):
          entry_idx = d_i
        break

    if entry_idx is None:
      continue

    sl_price = round(p["sh_low"] * 0.995, 2)
    risk_pct = (sh_price - sl_price) / sh_price
    if risk_pct <= 0 or risk_pct > MAX_RISK_PCT:
      continue

    exit_bound = min(len(df_d) - 1, entry_idx + MAX_HOLD_DAYS)
    fwd_highs = d_highs[entry_idx + 1 : exit_bound + 1]
    fwd_lows = d_lows[entry_idx + 1 : exit_bound + 1]
    fwd_closes = d_closes[entry_idx + 1 : exit_bound + 1]
    if len(fwd_highs) > 0:
      trades.append({
          "entry": sh_price,
          "sl": sl_price,
          "fwd_highs": fwd_highs,
          "fwd_lows": fwd_lows,
          "fwd_closes": fwd_closes,
      })

  return trades


def compute_pnl_rows(trades: list[dict], mode: str = "risk_sized") -> pd.DataFrame:
  total = len(trades)
  rows = []

  for tgt_pct in TARGET_PCT_LADDER:
    tgt_mult = 1.0 + (tgt_pct / 100.0)
    raw_hits = 0
    before_sl_hits = 0
    days_list = []
    pnls, wins, losses = [], [], []

    for t in trades:
      entry = float(t["entry"])
      sl = float(t["sl"])
      highs = list(t["fwd_highs"])
      lows = list(t["fwd_lows"])
      closes = list(t["fwd_closes"])
      tp = entry * tgt_mult

      for d_off, h_val in enumerate(highs, start=1):
        if h_val >= tp:
          raw_hits += 1
          days_list.append(d_off)
          break

      exit_px = closes[-1]
      hit_before_sl = False
      for h_val, l_val in zip(highs, lows):
        if l_val <= sl:
          exit_px = sl
          break
        if h_val >= tp:
          exit_px = tp
          hit_before_sl = True
          break

      if hit_before_sl:
        before_sl_hits += 1

      if mode == "risk_sized":
        qty = (CAPITAL_PER_TRADE * RISK_BUDGET_PCT) / max(entry - sl, 1e-4)
      else:
        qty = CAPITAL_PER_TRADE / entry

      gross_pnl = (exit_px - entry) * qty
      cost = (entry + exit_px) * qty * (SLIPPAGE_PCT / 2.0)
      net_pnl = gross_pnl - cost

      pnls.append(net_pnl)
      (wins if net_pnl > 0 else losses).append(net_pnl)

    pnl_arr = np.array(pnls, dtype=float)
    cum_pnl = np.cumsum(pnl_arr)
    max_dd = float(np.min(cum_pnl - np.maximum.accumulate(cum_pnl))) if len(cum_pnl) else 0.0
    gp = float(np.sum(wins)) if wins else 0.0
    gl = abs(float(np.sum(losses))) if losses else 0.0
    pf = round(gp / gl, 2) if gl > 0 else np.inf

    rows.append({
        "Target_%": f"{tgt_pct:.1f}%",
        "Trades": total,
        "Raw_Win_%": f"{(raw_hits / total) * 100:.1f}%",
        "Win_Before_SL_%": f"{(before_sl_hits / total) * 100:.1f}%",
        "Avg_Days": round(float(np.mean(days_list)), 1) if days_list else 0.0,
        "Net_PnL_Rs": round(float(np.sum(pnl_arr)), 0),
        "Expectancy_Rs": round(float(np.mean(pnl_arr)), 0),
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
          yf.download(ticker, period=PERIOD, interval="1d", auto_adjust=False, progress=False, threads=False, timeout=15),
          require_volume=True,
      )
      df_w = normalize_ohlcv(
          yf.download(ticker, period=PERIOD, interval="1wk", auto_adjust=False, progress=False, threads=False, timeout=15),
          require_volume=True,
      )
      if not df_d.empty and not df_w.empty and len(df_d) >= LOOKBACK_20D + 5:
        df_d["Turnover"] = df_d["Close"] * df_d["Volume"]
        df_d["AvgTO_20D"] = df_d["Turnover"].rolling(LOOKBACK_20D).mean()
        all_trades.extend(backtest_symbol(df_d, df_w))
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

  df_res = compute_pnl_rows(all_trades, mode="risk_sized")
  print("\n" + df_res.to_string(index=False), flush=True)

  tab_name = "Backtest_PnL"
  titles = [w.title for w in sh.worksheets()]
  ws_bt = sh.worksheet(tab_name) if tab_name in titles else sh.add_worksheet(tab_name, 100, 15)
  ws_bt.clear()
  payload = [df_res.columns.tolist()] + df_res.astype(str).values.tolist()
  ws_bt.update(range_name="A1", values=payload, value_input_option="USER_ENTERED")
  print(f"Updated tab: {tab_name}", flush=True)


if __name__ == "__main__":
  main()
