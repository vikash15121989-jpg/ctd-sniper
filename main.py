from __future__ import annotations

import json
import os
import time
import gspread
import numpy as np
import pandas as pd
import yfinance as yf

SHEET_NAME = "CTD_Sniper"
WATCHLIST_TAB = "Watchlist"
OUTPUT_TAB = "Backtest_W3L3R_SH_Vol"

PERIOD = "5y"
LOOKBACK_20D = 20
MIN_DAILY_TO = 60_000_000
WEEKLY_PIVOT_N = 3
MAX_CROSS_WAIT_DAYS = 65
PRE_CROSS_MIN_LAG = 5
PRE_CROSS_MAX_LAG = 10
VOL_SPIKE_LOOKBACK = 10
MAX_RETEST_WAIT_DAYS = 25
RETEST_TOLERANCE_PCT = 0.015
MAX_RETEST_VOL_MULT = 0.90
MAX_GAP_UP_PCT = 0.05
SLIPPAGE_PCT = 0.005
MAX_SL_PCT = 0.06
SL_BUFFER_PCT = 0.015
MAX_HOLD_DAYS = 45
TARGET_R = 2.0
MAX_DROP_FROM_SH = 0.25

CAPITAL_PER_TRADE = 100_000.0
RISK_BUDGET_PCT = 0.01
SLEEP_BETWEEN_STOCKS = 0.06

NON_STOCK_KEYWORDS = (
    "BEES", "ETF", "GOLD", "SILVER", "NIFTY", "LIQUID",
    "SENSEX", "FINNIFTY", "MIDCPNIFTY", "NEXT50", "MON100", "MAFANG",
)


def clean_symbol(symbol: str) -> str:
  return (
      symbol.strip().upper()
      .replace(".NS", "").replace(".BO", "").replace("&", "_").replace("-", "_")
  )


def is_equity_stock(symbol: str) -> bool:
  s = symbol.strip().upper()
  if not s or len(s) <= 2 or s in {"STOCK", "SYMBOL"} or s.startswith(("^", "$")):
    return False
  return not any(kw in clean_symbol(s) for kw in NON_STOCK_KEYWORDS)


def normalize_ohlcv(df: pd.DataFrame) -> pd.DataFrame:
  if df is None or df.empty:
    return pd.DataFrame()
  if isinstance(df.columns, pd.MultiIndex):
    df.columns = df.columns.get_level_values(0)
  df = df.dropna(subset=["Open", "High", "Low", "Close", "Volume"]).copy()
  if df.index.tz is not None:
    df.index = df.index.tz_localize(None)
  return df


def build_weekly(df_d: pd.DataFrame) -> pd.DataFrame:
  df_w = (
      df_d.resample("W-FRI")
      .agg({"Open": "first", "High": "max", "Low": "min", "Close": "last", "Volume": "sum"})
      .dropna(subset=["Open", "High", "Low", "Close", "Volume"])
  )
  df_w = df_w[df_w["Volume"] > 0].copy()
  df_w["EMA20_W"] = df_w["Close"].ewm(span=20, adjust=False).mean()
  return df_w


def find_pivots(highs: np.ndarray, lows: np.ndarray, n: int = 3) -> tuple[list[int], list[int]]:
  sl, sh = [], []
  for i in range(n, len(lows) - n):
    if lows[i] < np.min(lows[i - n : i]) and lows[i] <= np.min(lows[i + 1 : i + n + 1]):
      sl.append(i)
    if highs[i] > np.max(highs[i - n : i]) and highs[i] >= np.max(highs[i + 1 : i + n + 1]):
      sh.append(i)
  return sl, sh


def has_pre_cross_volume_spike(v: np.ndarray, cross_idx: int) -> bool:
  start_k = cross_idx - PRE_CROSS_MAX_LAG
  end_k = cross_idx - PRE_CROSS_MIN_LAG
  if start_k < VOL_SPIKE_LOOKBACK:
    return False
  for k in range(start_k, end_k + 1):
    prev_max = float(np.max(v[k - VOL_SPIKE_LOOKBACK : k]))
    if prev_max > 0 and v[k] > prev_max:
      return True
  return False


def passes_sh_volume_filter(
    wv: np.ndarray,
    p_idx: int,
    mode: str,
    lookback_w: int,
    mult: float = 1.0,
) -> bool:
  if mode == "none":
    return True
  if p_idx < lookback_w + 1:
    return False

  if mode == "candle_max":
    prior = wv[p_idx - lookback_w : p_idx]
    return len(prior) > 0 and float(np.max(prior)) > 0 and wv[p_idx] > float(np.max(prior)) * mult

  weeks_to_check = [p_idx - 1, p_idx, p_idx + 1]
  for w_i in weeks_to_check:
    if w_i < lookback_w or w_i >= len(wv):
      continue
    prior = wv[w_i - lookback_w : w_i]
    if len(prior) == 0:
      continue
    if mode == "win_max" and float(np.max(prior)) > 0 and wv[w_i] > float(np.max(prior)) * mult:
      return True
    if mode == "win_avg" and float(np.mean(prior)) > 0 and wv[w_i] >= float(np.mean(prior)) * mult:
      return True
  return False


def simulate_variant(
    stock_frames: list[tuple[str, pd.DataFrame, pd.DataFrame]],
    *,
    name: str,
    mode: str,
    lookback_w: int = 0,
    mult: float = 1.0,
) -> dict:
  trades: list[dict] = []
  skipped_gaps = 0

  for _, df_d, df_w in stock_frames:
    wh = df_w["High"].to_numpy(dtype=float)
    wl = df_w["Low"].to_numpy(dtype=float)
    wc = df_w["Close"].to_numpy(dtype=float)
    wv = df_w["Volume"].to_numpy(dtype=float)
    w_ema20 = df_w["EMA20_W"].to_numpy(dtype=float)
    w_dates = df_w.index

    o = df_d["Open"].to_numpy(dtype=float)
    h = df_d["High"].to_numpy(dtype=float)
    l = df_d["Low"].to_numpy(dtype=float)
    c = df_d["Close"].to_numpy(dtype=float)
    v = df_d["Volume"].to_numpy(dtype=float)
    to_d = df_d["TO_D"].to_numpy(dtype=float)
    avg_to_d = df_d["TO_20D"].to_numpy(dtype=float)
    avg_vol_d = df_d["Vol_20D"].to_numpy(dtype=float)
    d_dates = df_d.index

    sl_w, sh_w = find_pivots(wh, wl, WEEKLY_PIVOT_N)
    cooldown_until = -1
    n_d = len(df_d)

    for idx_pos in range(1, len(sh_w)):
      p_idx = sh_w[idx_pos]
      prev_sh_idx = sh_w[idx_pos - 1]
      if p_idx < 10 or p_idx + WEEKLY_PIVOT_N >= len(df_w):
        continue

      prev_sl = [x for x in sl_w if x < p_idx]
      if len(prev_sl) < 2:
        continue
      prev_low_idx, older_low_idx = prev_sl[-1], prev_sl[-2]
      if not (wh[p_idx] < wh[prev_sh_idx] and wl[prev_low_idx] < wl[older_low_idx]):
        continue
      if not (wc[p_idx] < w_ema20[p_idx] * 1.05):
        continue

      if not passes_sh_volume_filter(wv, p_idx, mode, lookback_w, mult):
        continue

      post_sl = [x for x in sl_w if x > p_idx and x + WEEKLY_PIVOT_N < len(df_w)]
      if not post_sl:
        continue
      sweep_low_idx = post_sl[0]
      if not (wl[sweep_low_idx] < wl[prev_low_idx] and wc[sweep_low_idx] > wl[prev_low_idx]):
        continue

      ref_high = float(wh[p_idx])
      sweep_low = float(wl[sweep_low_idx])
      if ref_high <= 0 or (ref_high - sweep_low) / ref_high > MAX_DROP_FROM_SH:
        continue

      confirm_w_idx = max(p_idx, sweep_low_idx) + WEEKLY_PIVOT_N
      start_d = int(np.searchsorted(d_dates, w_dates[confirm_w_idx], side="right"))
      if start_d <= cooldown_until or start_d >= n_d - 8:
        continue

      cross_idx = None
      for d in range(start_d, min(n_d - 5, start_d + MAX_CROSS_WAIT_DAYS)):
        if np.isnan(avg_to_d[d]) or avg_to_d[d] < MIN_DAILY_TO or to_d[d] < MIN_DAILY_TO:
          continue
        if c[d] > ref_high and has_pre_cross_volume_spike(v, d):
          cross_idx = d
          break
      if cross_idx is None:
        continue

      entry_i, entry_px = None, None
      for r in range(cross_idx + 1, min(n_d - 2, cross_idx + MAX_RETEST_WAIT_DAYS + 1)):
        if np.isnan(avg_vol_d[r]) or avg_vol_d[r] <= 0:
          continue
        touched = (l[r] <= ref_high * (1.0 + RETEST_TOLERANCE_PCT)) and (c[r] >= ref_high * 0.95)
        dry_vol = (v[r] < v[cross_idx]) and (v[r] <= MAX_RETEST_VOL_MULT * avg_vol_d[r])
        if not (touched and dry_vol):
          continue

        nxt = r + 1
        if o[nxt] > ref_high * (1.0 + MAX_GAP_UP_PCT):
          skipped_gaps += 1
          entry_i = -1
          break
        if o[nxt] <= ref_high:
          entry_i, entry_px = nxt, float(o[nxt])
          break
        if l[nxt] <= ref_high:
          entry_i, entry_px = nxt, ref_high
          break

      if entry_i is None or entry_i < 0 or entry_px is None or entry_i >= n_d - 1:
        continue

      raw_sl = min(sweep_low * (1.0 - SL_BUFFER_PCT), ref_high * (1.0 - SL_BUFFER_PCT))
      sl_px = max(raw_sl, entry_px * (1.0 - MAX_SL_PCT))
      risk = entry_px - sl_px
      if risk <= 0:
        continue

      qty = (CAPITAL_PER_TRADE * RISK_BUDGET_PCT) / risk
      tgt_px = entry_px + TARGET_R * risk
      end_j = min(n_d - 1, entry_i + MAX_HOLD_DAYS)
      exit_px = float(c[end_j])

      for j in range(entry_i, end_j + 1):
        if l[j] <= sl_px:
          exit_px = sl_px
          break
        if h[j] >= tgt_px:
          exit_px = tgt_px
          break
        exit_px = float(c[j])

      gross = (exit_px - entry_px) * qty
      fee = (entry_px + exit_px) * qty * (SLIPPAGE_PCT / 2.0)
      trades.append({
          "sl_pct": round((risk / entry_px) * 100.0, 2),
          "gross": gross,
          "net": gross - fee,
      })
      cooldown_until = end_j

  if not trades:
    return {
        "Variant": name, "Trades": 0, "Skipped_Gaps": skipped_gaps, "Avg_SL_%": 0.0,
        "Win_%": 0.0, "Gross_PnL_Rs": 0.0, "Net_PnL_Rs": 0.0, "PF": 0.0, "Max_DD_Rs": 0.0,
    }

  n_arr = np.array([t["net"] for t in trades], dtype=float)
  g_arr = np.array([t["gross"] for t in trades], dtype=float)
  wins = int(np.sum(n_arr > 0))
  gp = float(np.sum(n_arr[n_arr > 0])) if np.any(n_arr > 0) else 0.0
  gl = abs(float(np.sum(n_arr[n_arr < 0]))) if np.any(n_arr < 0) else 0.0
  cum = np.cumsum(n_arr)
  max_dd = float(np.min(cum - np.maximum.accumulate(cum)))

  return {
      "Variant": name,
      "Trades": len(trades),
      "Skipped_Gaps": skipped_gaps,
      "Avg_SL_%": round(float(np.mean([t["sl_pct"] for t in trades])), 2),
      "Win_%": round((wins / len(trades)) * 100.0, 1),
      "Gross_PnL_Rs": round(float(np.sum(g_arr)), 0),
      "Net_PnL_Rs": round(float(np.sum(n_arr)), 0),
      "PF": round(gp / gl, 2) if gl > 0 else np.inf,
      "Max_DD_Rs": round(max_dd, 0),
  }


def main():
  gc = gspread.service_account_from_dict(json.loads(os.environ["GSHEET_KEY"]))
  sh = gc.open(SHEET_NAME)
  raw = sh.worksheet(WATCHLIST_TAB).col_values(1)
  stocks = list(dict.fromkeys([clean_symbol(s) for s in raw if is_equity_stock(s)]))
  print(f"Loaded {len(stocks)} stocks", flush=True)

  stock_frames = []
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
        df_d["TO_D"] = df_d["Close"] * df_d["Volume"]
        df_d["Vol_20D"] = df_d["Volume"].rolling(LOOKBACK_20D).mean()
        df_d["TO_20D"] = df_d["TO_D"].rolling(LOOKBACK_20D).mean()
        df_w = build_weekly(df_d)
        if len(df_w) >= 35:
          stock_frames.append((sym, df_d, df_w))
    except Exception:
      pass
    if i % 100 == 0 or i == len(stocks):
      print(f"Downloaded: {i}/{len(stocks)} ({round(time.time()-t0,1)}s)", flush=True)
    time.sleep(SLEEP_BETWEEN_STOCKS)

  variants = [
      ("Base_Drop25",        dict(mode="none")),
      ("SH_Vol_Max4W",       dict(mode="candle_max", lookback_w=4, mult=1.0)),
      ("SH_Vol_Max8W",       dict(mode="candle_max", lookback_w=8, mult=1.0)),
      ("SH_3W_Max6W",        dict(mode="win_max",    lookback_w=6, mult=1.0)),
      ("SH_3W_Avg8W_1.3x",   dict(mode="win_avg",    lookback_w=8, mult=1.3)),
  ]

  rows = [simulate_variant(stock_frames, name=name, **kw) for name, kw in variants]
  df_out = pd.DataFrame(rows)
  print("\n" + df_out.to_string(index=False), flush=True)

  titles = [w.title for w in sh.worksheets()]
  ws = sh.worksheet(OUTPUT_TAB) if OUTPUT_TAB in titles else sh.add_worksheet(OUTPUT_TAB, 20, 12)
  ws.clear()
  ws.update(
      range_name="A1",
      values=[df_out.columns.tolist()] + df_out.astype(str).values.tolist(),
      value_input_option="USER_ENTERED",
  )
  print(f"Updated tab: {OUTPUT_TAB}", flush=True)


if __name__ == "__main__":
  main()
