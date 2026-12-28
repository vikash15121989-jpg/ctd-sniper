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
OUTPUT_TAB = "Backtest_Weekly_PP"

PERIOD = "5y"
MIN_WEEKLY_AVG_TO = 300_000_000     # ~₹6 Cr/day * 5 days
MIN_WEEKLY_TO = 300_000_000

PP_DOWN_LOOKBACK = 8               # Pichhle 8 weeks ke down-volume se compare
EMA_W_FAST = 10
EMA_W_SLOW = 30

MAX_GAP_UP_PCT = 0.05              # Next week open close[t] se >5% upar ho to skip
SLIPPAGE_PCT = 0.005               # 0.5% round-trip slippage/chase penalty
MAX_SL_PCT = 0.08                  # Weekly noise ke hisaab se max 8% SL cap
SL_BUFFER_PCT = 0.02               # Signal week low se 2% neeche

TRAIL_AFTER_R = 1.5
TRAIL_FROM_PEAK_PCT = 0.12         # Weekly swing ke liye 12% trailing from peak
MAX_HOLD_WEEKS = 12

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


def to_weekly(df_d: pd.DataFrame) -> pd.DataFrame:
  agg = {
      "Open": "first",
      "High": "max",
      "Low": "min",
      "Close": "last",
      "Volume": "sum",
  }
  df_w = df_d.resample("W-FRI").agg(agg).dropna(subset=["Open", "High", "Low", "Close", "Volume"])
  df_w = df_w[df_w["Volume"] > 0].copy()
  return df_w


def extract_weekly_pp_trades(df_w: pd.DataFrame, sym: str) -> tuple[list[dict], int]:
  o = df_w["Open"].to_numpy(dtype=float)
  h = df_w["High"].to_numpy(dtype=float)
  l = df_w["Low"].to_numpy(dtype=float)
  c = df_w["Close"].to_numpy(dtype=float)
  v = df_w["Volume"].to_numpy(dtype=float)
  to_w = df_w["TO_W"].to_numpy(dtype=float)
  avg_to_w = df_w["AvgTO_W8"].to_numpy(dtype=float)
  ema10 = df_w["EMA10_W"].to_numpy(dtype=float)
  ema30 = df_w["EMA30_W"].to_numpy(dtype=float)

  trades: list[dict] = []
  skipped_gaps = 0
  cooldown_until = -1
  n = len(df_w)

  for i in range(max(EMA_W_SLOW, PP_DOWN_LOOKBACK + 2), n - 2):
    if i <= cooldown_until:
      continue
    if np.isnan(avg_to_w[i]) or avg_to_w[i] < MIN_WEEKLY_AVG_TO:
      continue
    if np.isnan(to_w[i]) or to_w[i] < MIN_WEEKLY_TO:
      continue
    if np.isnan(ema10[i]) or np.isnan(ema30[i]):
      continue

    # Trend + green weekly candle
    if not (c[i] > o[i] and c[i] >= ema10[i] and ema10[i] >= ema30[i]):
      continue

    # Down-week volume lookback (strictly prior weeks)
    prev_o = o[i - PP_DOWN_LOOKBACK : i]
    prev_c = c[i - PP_DOWN_LOOKBACK : i]
    prev_v = v[i - PP_DOWN_LOOKBACK : i]
    down_vols = prev_v[prev_c < prev_o]
    if len(down_vols) == 0:
      continue

    max_down_vol = float(np.max(down_vols))
    if not (v[i] > max_down_vol):
      continue

    # Next-week Open entry (zero lookahead)
    entry_i = i + 1
    entry_px = float(o[entry_i])
    if entry_px > c[i] * (1.0 + MAX_GAP_UP_PCT):
      skipped_gaps += 1
      continue

    raw_sl = round(float(l[i]) * (1.0 - SL_BUFFER_PCT), 2)
    sl_px = max(raw_sl, round(entry_px * (1.0 - MAX_SL_PCT), 2))
    risk = entry_px - sl_px
    if risk <= 0:
      continue

    qty = (CAPITAL_PER_TRADE * RISK_BUDGET_PCT) / risk
    peak = entry_px
    active_sl = sl_px
    end_j = min(n - 1, entry_i + MAX_HOLD_WEEKS)
    exit_px = float(c[end_j])

    for j in range(entry_i, end_j + 1):
      peak = max(peak, float(h[j]))
      if peak >= entry_px + TRAIL_AFTER_R * risk:
        active_sl = max(active_sl, peak * (1.0 - TRAIL_FROM_PEAK_PCT))
      if l[j] <= active_sl:
        exit_px = active_sl
        break
      exit_px = float(c[j])

    gross = (exit_px - entry_px) * qty
    fee = (entry_px + exit_px) * qty * (SLIPPAGE_PCT / 2.0)
    trades.append({
        "sym": sym,
        "sl_pct": round((risk / entry_px) * 100.0, 2),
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
      df_d = normalize_ohlcv(
          yf.download(
              f"{sym}.NS", period=PERIOD, interval="1d",
              auto_adjust=False, progress=False, threads=False, timeout=15,
          )
      )
      if not df_d.empty and len(df_d) >= 260:
        df_w = to_weekly(df_d)
        if len(df_w) >= 45:
          df_w["TO_W"] = df_w["Close"] * df_w["Volume"]
          df_w["AvgTO_W8"] = df_w["TO_W"].rolling(8).mean()
          df_w["EMA10_W"] = df_w["Close"].ewm(span=EMA_W_FAST, adjust=False).mean()
          df_w["EMA30_W"] = df_w["Close"].ewm(span=EMA_W_SLOW, adjust=False).mean()
          t_list, sk = extract_weekly_pp_trades(df_w, sym)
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
