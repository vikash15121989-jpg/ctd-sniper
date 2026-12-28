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
OUTPUT_TAB = "Backtest_Darvas_Box"

PERIOD = "3y"
LOOKBACK_20D = 20
MIN_TURNOVER = 40_000_000          # ₹4 Cr minimum 20D avg turnover

BOX_LOOKBACK = 20                  # Box high/low window
BOX_CONFIRM_DAYS = 3               # Last N days stay inside box before breakout
MAX_BOX_HEIGHT_PCT = 0.15          # Box height <= 15%
MAX_ENTRY_WAIT_DAYS = 5
SL_BUFFER_PCT = 0.01               # Box bottom se 1% neeche SL
MAX_HOLD_DAYS = 15

CAPITAL_PER_TRADE = 100_000.0
RISK_BUDGET_PCT = 0.01             # ₹1,000 max risk per trade
SLIPPAGE_PCT = 0.001
TARGET_PCT_LADDER = [3.0, 5.0, 8.0, 10.0]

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


def extract_darvas_trades(df_d: pd.DataFrame, sym: str) -> list[dict]:
  closes = df_d["Close"].to_numpy(dtype=float)
  highs = df_d["High"].to_numpy(dtype=float)
  lows = df_d["Low"].to_numpy(dtype=float)
  avg_to = df_d["AvgTO_20D"].to_numpy(dtype=float)
  dates = df_d.index
  n_d = len(df_d)

  trades: list[dict] = []
  cooldown_until = -1

  start_i = BOX_LOOKBACK + BOX_CONFIRM_DAYS
  for i in range(start_i, n_d - 2):
    if i <= cooldown_until:
      continue
    if np.isnan(avg_to[i]) or avg_to[i] < MIN_TURNOVER:
      continue

    box_highs = highs[i - BOX_LOOKBACK : i]
    box_lows = lows[i - BOX_LOOKBACK : i]
    box_closes = closes[i - BOX_LOOKBACK : i]
    if np.any(np.isnan(box_highs)) or np.any(np.isnan(box_lows)):
      continue

    box_top = float(np.max(box_highs))
    box_bottom = float(np.min(box_lows))
    if box_bottom <= 0:
      continue

    # Box height filter
    if (box_top - box_bottom) / box_bottom > MAX_BOX_HEIGHT_PCT:
      continue

    # Confirm box held for last BOX_CONFIRM_DAYS closes
    if np.any(box_closes[-BOX_CONFIRM_DAYS:] >= box_top):
      continue

    sl_px = round(box_bottom * (1.0 - SL_BUFFER_PCT), 2)
    if sl_px >= box_top:
      continue

    # Breakout entry within next MAX_ENTRY_WAIT_DAYS
    entry_i = None
    trig_end = min(n_d - 2, i + MAX_ENTRY_WAIT_DAYS)
    for j in range(i + 1, trig_end + 1):
      if highs[j] > box_top:
        entry_i = j
        break
    if entry_i is None:
      continue

    end_i = min(n_d - 1, entry_i + MAX_HOLD_DAYS)
    if end_i <= entry_i:
      continue

    trades.append({
        "sym": sym,
        "date": dates[i],
        "entry": box_top,
        "sl": sl_px,
        "sl_pct": round(((box_top - sl_px) / box_top) * 100.0, 2),
        "fwd_highs": highs[entry_i + 1 : end_i + 1],
        "fwd_lows": lows[entry_i + 1 : end_i + 1],
        "fwd_closes": closes[entry_i + 1 : end_i + 1],
    })
    cooldown_until = end_i

  return trades


def evaluate(trades: list[dict]) -> pd.DataFrame:
  total = len(trades)
  avg_sl_pct = round(float(np.mean([t["sl_pct"] for t in trades])), 2) if trades else 0.0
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
        "Avg_SL_%": avg_sl_pct,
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

  all_trades: list[dict] = []
  t0 = time.time()

  for i, sym in enumerate(stocks, start=1):
    try:
      df_d = normalize_ohlcv(
          yf.download(
              f"{sym}.NS", period=PERIOD, interval="1d",
              auto_adjust=False, progress=False, threads=False, timeout=15,
          )
      )
      if not df_d.empty and len(df_d) >= BOX_LOOKBACK + 30:
        df_d["AvgTO_20D"] = (df_d["Close"] * df_d["Volume"]).rolling(LOOKBACK_20D).mean()
        all_trades.extend(extract_darvas_trades(df_d, sym))
    except Exception:
      pass

    if i % PROGRESS_EVERY == 0 or i == len(stocks):
      print(
          f"Progress: {i}/{len(stocks)} | Darvas Trades: {len(all_trades)}"
          f" | {round(time.time() - t0, 1)}s",
          flush=True,
      )
    time.sleep(SLEEP_BETWEEN_STOCKS)

  print(f"Total Darvas Trades: {len(all_trades)}", flush=True)
  if not all_trades:
    print("No trades matched.")
    return

  df_res = evaluate(all_trades)
  print("\n" + df_res.to_string(index=False), flush=True)

  titles = [w.title for w in sh.worksheets()]
  ws = sh.worksheet(OUTPUT_TAB) if OUTPUT_TAB in titles else sh.add_worksheet(OUTPUT_TAB, 40, 12)
  ws.clear()
  ws.update(
      range_name="A1",
      values=[df_res.columns.tolist()] + df_res.astype(str).values.tolist(),
      value_input_option="USER_ENTERED",
  )
  print(f"Updated tab: {OUTPUT_TAB}", flush=True)


if __name__ == "__main__":
  main()
