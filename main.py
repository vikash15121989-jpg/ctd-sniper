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
OUTPUT_TAB = "Backtest_Darvas_Realistic"

PERIOD = "5y"
LOOKBACK_20D = 20
WINDOW_52W = 252
MIN_AVG_TO_20D = 60_000_000        # ₹6 Cr minimum 20D avg turnover
MIN_DAILY_TURNOVER = 60_000_000    # Breakout din bhi >= ₹6 Cr turnover

# Darvas Box Rules
BOX_LOOKBACK = 20
BOX_CONFIRM_DAYS = 3
MAX_BOX_HEIGHT_PCT = 0.10          # Tight box <= 10%
MAX_BELOW_52W_PCT = 0.15           # 52W high se 15% ke andar
VOL_BREAKOUT_MULT = 1.5            # Breakout day vol >= 1.5x 20D avg vol

# Live-Execution Realism
MAX_GAP_UP_PCT = 0.05              # Next-day open box_top se >5% upar ho to skip
SLIPPAGE_PCT = 0.005               # 0.5% round-trip slippage/chase penalty

# Risk & Trailing Exit
MAX_SL_PCT = 0.06                  # Max 6% initial SL cap
TRAIL_AFTER_R = 1.5                # 1.5R profit ke baad trailing start
TRAIL_FROM_PEAK_PCT = 0.08         # Peak se 8% neeche trailing SL
MAX_HOLD_DAYS = 45

CAPITAL_PER_TRADE = 100_000.0
RISK_BUDGET_PCT = 0.01             # ₹1,000 max risk per trade

PROGRESS_EVERY = 50
SLEEP_BETWEEN_STOCKS = 0.06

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


def extract_realistic_darvas(df: pd.DataFrame, sym: str) -> tuple[list[dict], int]:
  o = df["Open"].to_numpy(dtype=float)
  h = df["High"].to_numpy(dtype=float)
  l = df["Low"].to_numpy(dtype=float)
  c = df["Close"].to_numpy(dtype=float)
  v = df["Volume"].to_numpy(dtype=float)
  to_d = df["TO_D"].to_numpy(dtype=float)
  avg_to = df["AvgTO_20D"].to_numpy(dtype=float)
  avg_vol = df["AvgVol_20D"].to_numpy(dtype=float)
  high_52w = df["High_52W"].to_numpy(dtype=float)
  ema50 = df["EMA_50"].to_numpy(dtype=float)
  ema200 = df["EMA_200"].to_numpy(dtype=float)

  trades: list[dict] = []
  skipped_gaps = 0
  cooldown_until = -1
  n = len(df)

  for i in range(max(WINDOW_52W, BOX_LOOKBACK + BOX_CONFIRM_DAYS), n - 2):
    if i <= cooldown_until:
      continue
    if np.isnan(avg_to[i]) or avg_to[i] < MIN_AVG_TO_20D:
      continue
    if np.isnan(to_d[i]) or to_d[i] < MIN_DAILY_TURNOVER:
      continue
    if np.isnan(ema50[i]) or np.isnan(ema200[i]) or np.isnan(high_52w[i]) or avg_vol[i] <= 0:
      continue

    # 1) Strong Uptrend + near 52W high
    if not (c[i] > ema50[i] > ema200[i]):
      continue
    if c[i] < high_52w[i] * (1.0 - MAX_BELOW_52W_PCT):
      continue

    # 2) Tight Darvas Box before breakout day i
    box_highs = h[i - BOX_LOOKBACK : i]
    box_lows = l[i - BOX_LOOKBACK : i]
    box_closes = c[i - BOX_LOOKBACK : i]
    box_top = float(np.max(box_highs))
    box_bottom = float(np.min(box_lows))
    if box_bottom <= 0 or (box_top - box_bottom) / box_bottom > MAX_BOX_HEIGHT_PCT:
      continue
    if np.any(box_closes[-BOX_CONFIRM_DAYS:] >= box_top):
      continue

    # 3) Breakout on day i (EOD close > box_top + Volume surge)
    if not (c[i] > box_top and v[i] >= VOL_BREAKOUT_MULT * avg_vol[i]):
      continue

    # 4) Next-day Open entry with gap-up filter
    entry_i = i + 1
    next_open = float(o[entry_i])
    if next_open > box_top * (1.0 + MAX_GAP_UP_PCT):
      skipped_gaps += 1
      continue

    # SL: Box bottom - 1% ya max 6% cap
    raw_sl = round(box_bottom * 0.99, 2)
    sl_px = max(raw_sl, round(next_open * (1.0 - MAX_SL_PCT), 2))
    risk = next_open - sl_px
    if risk <= 0:
      continue

    qty = (CAPITAL_PER_TRADE * RISK_BUDGET_PCT) / risk
    peak = next_open
    active_sl = sl_px
    end_j = min(n - 1, entry_i + MAX_HOLD_DAYS)
    exit_px = float(c[end_j])

    for j in range(entry_i, end_j + 1):
      peak = max(peak, float(h[j]))
      if peak >= next_open + TRAIL_AFTER_R * risk:
        active_sl = max(active_sl, peak * (1.0 - TRAIL_FROM_PEAK_PCT))
      if l[j] <= active_sl:
        exit_px = active_sl
        break
      exit_px = float(c[j])

    gross = (exit_px - next_open) * qty
    fee = (next_open + exit_px) * qty * (SLIPPAGE_PCT / 2.0)
    trades.append({
        "sym": sym,
        "sl_pct": round((risk / next_open) * 100.0, 2),
        "gross": gross,
        "net": gross - fee,
    })
    cooldown_until = end_j

  return trades, skipped_gaps


def main():
  gc = gspread.service_account_from_dict(json.loads(os.environ["GSHEET_KEY"]))
  sh = gc.open(SHEET_NAME)
  raw = sh.worksheet(WATCHLIST_TAB).col_values(1)
  stocks = list(dict.fromkeys([clean_symbol(s) for s in raw if is_equity_stock(s)]))
  print(f"Loaded {len(stocks)} stocks", flush=True)

  all_trades: list[dict] = []
  total_skipped_gaps = 0
  t0 = time.time()

  for i, sym in enumerate(stocks, start=1):
    try:
      df = normalize_ohlcv(
          yf.download(
              f"{sym}.NS", period=PERIOD, interval="1d",
              auto_adjust=False, progress=False, threads=False, timeout=15,
          )
      )
      if not df.empty and len(df) >= WINDOW_52W + 20:
        df["TO_D"] = df["Close"] * df["Volume"]
        df["AvgTO_20D"] = df["TO_D"].rolling(LOOKBACK_20D).mean()
        df["AvgVol_20D"] = df["Volume"].rolling(LOOKBACK_20D).mean()
        df["High_52W"] = df["High"].rolling(WINDOW_52W).max()
        df["EMA_50"] = df["Close"].ewm(span=50, adjust=False).mean()
        df["EMA_200"] = df["Close"].ewm(span=200, adjust=False).mean()
        t_list, sk = extract_realistic_darvas(df, sym)
        all_trades.extend(t_list)
        total_skipped_gaps += sk
    except Exception:
      pass

    if i % PROGRESS_EVERY == 0 or i == len(stocks):
      print(
          f"Progress: {i}/{len(stocks)} | Trades: {len(all_trades)} | Skipped_Gaps: {total_skipped_gaps}"
          f" | {round(time.time() - t0, 1)}s",
          flush=True,
      )
    time.sleep(SLEEP_BETWEEN_STOCKS)

  if not all_trades:
    print("No trades matched.")
    return

  n_arr = np.array([t["net"] for t in all_trades], dtype=float)
  g_arr = np.array([t["gross"] for t in all_trades], dtype=float)
  sl_avg = round(float(np.mean([t["sl_pct"] for t in all_trades])), 2)
  wins = int(np.sum(n_arr > 0))
  gp = float(np.sum(n_arr[n_arr > 0])) if np.any(n_arr > 0) else 0.0
  gl = abs(float(np.sum(n_arr[n_arr < 0]))) if np.any(n_arr < 0) else 0.0
  pf = round(gp / gl, 2) if gl > 0 else np.inf
  cum = np.cumsum(n_arr)
  max_dd = float(np.min(cum - np.maximum.accumulate(cum)))

  summary = pd.DataFrame([{
      "Trades": len(all_trades),
      "Skipped_Gaps": total_skipped_gaps,
      "Avg_SL_%": sl_avg,
      "Win_%": round((wins / len(all_trades)) * 100.0, 1),
      "Gross_PnL_Rs": round(float(np.sum(g_arr)), 0),
      "Net_PnL_Rs": round(float(np.sum(n_arr)), 0),
      "Expectancy_Rs": round(float(np.mean(n_arr)), 0),
      "PF": pf,
      "Max_DD_Rs": round(max_dd, 0),
  }])

  print("\n" + summary.to_string(index=False), flush=True)

  titles = [w.title for w in sh.worksheets()]
  ws = sh.worksheet(OUTPUT_TAB) if OUTPUT_TAB in titles else sh.add_worksheet(OUTPUT_TAB, 20, 12)
  ws.clear()
  ws.update(
      range_name="A1",
      values=[summary.columns.tolist()] + summary.astype(str).values.tolist(),
      value_input_option="USER_ENTERED",
  )
  print(f"Updated tab: {OUTPUT_TAB}", flush=True)


if __name__ == "__main__":
  main()
