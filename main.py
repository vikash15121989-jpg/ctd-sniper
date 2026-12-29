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
OUTPUT_TAB = "Exit_Tune_2R"

PERIOD = "5y"
LOOKBACK_20D = 20
WEEKLY_PIVOT_N = 3
MAX_CROSS_WAIT_DAYS = 60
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
CAPITAL_PER_TRADE = 100_000.0
RISK_BUDGET_PCT = 0.01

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


def run_variant(
    stock_frames: list[tuple[str, pd.DataFrame, pd.DataFrame]],
    *,
    min_daily_to: float,
    target_r: float,
    be_trigger_r: float | None = None,
    partial_1_5r: bool = False,
) -> dict:
  trades: list[dict] = []

  for sym, df_d, df_w in stock_frames:
    wh = df_w["High"].to_numpy(dtype=float)
    wl = df_w["Low"].to_numpy(dtype=float)
    wc = df_w["Close"].to_numpy(dtype=float)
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

    for p_idx in sh_w:
      if p_idx < 10 or p_idx + WEEKLY_PIVOT_N >= len(df_w):
        continue
      prev_sh = [x for x in sh_w if x < p_idx]
      prev_sl = [x for x in sl_w if x < p_idx]
      if len(prev_sh) < 2 or len(prev_sl) < 2:
        continue
      if not (wh[prev_sh[-1]] < wh[prev_sh[-2]] and wl[prev_sl[-1]] < wl[prev_sl[-2]]):
        continue
      if not (wc[p_idx] < w_ema20[p_idx] * 1.05):
        continue

      ref_high = float(wh[p_idx])
      base_low = float(np.min(wl[max(0, prev_sl[-1]) : p_idx + 1]))

      confirm_date = w_dates[p_idx + WEEKLY_PIVOT_N]
      start_d = int(np.searchsorted(d_dates, confirm_date, side="right"))
      if start_d <= cooldown_until or start_d >= n_d - 8:
        continue

      cross_idx = None
      for d in range(start_d, min(n_d - 5, start_d + MAX_CROSS_WAIT_DAYS)):
        if np.isnan(avg_to_d[d]) or avg_to_d[d] < min_daily_to or to_d[d] < min_daily_to:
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

      raw_sl = min(base_low * (1.0 - SL_BUFFER_PCT), ref_high * (1.0 - SL_BUFFER_PCT))
      sl_px = max(raw_sl, entry_px * (1.0 - MAX_SL_PCT))
      risk = entry_px - sl_px
      if risk <= 0:
        continue

      qty_total = (CAPITAL_PER_TRADE * RISK_BUDGET_PCT) / risk
      qty_rem = qty_total
      active_sl = sl_px
      realized_gross = 0.0
      realized_fee = 0.0
      took_partial = False
      tgt_px = entry_px + target_r * risk
      be_px = entry_px + (be_trigger_r * risk if be_trigger_r is not None else 0.0)
      end_j = min(n_d - 1, entry_i + MAX_HOLD_DAYS)

      for j in range(entry_i, end_j + 1):
        if l[j] <= active_sl:
          exit_px = active_sl
          realized_gross += (exit_px - entry_px) * qty_rem
          realized_fee += (entry_px + exit_px) * qty_rem * (SLIPPAGE_PCT / 2.0)
          qty_rem = 0.0
          break

        if partial_1_5r and (not took_partial) and h[j] >= entry_px + 1.5 * risk:
          p_px = entry_px + 1.5 * risk
          p_qty = qty_total * 0.5
          realized_gross += (p_px - entry_px) * p_qty
          realized_fee += (entry_px + p_px) * p_qty * (SLIPPAGE_PCT / 2.0)
          qty_rem -= p_qty
          took_partial = True
          active_sl = max(active_sl, entry_px)

        if be_trigger_r is not None and h[j] >= be_px:
          active_sl = max(active_sl, entry_px)

        if h[j] >= tgt_px:
          realized_gross += (tgt_px - entry_px) * qty_rem
          realized_fee += (entry_px + tgt_px) * qty_rem * (SLIPPAGE_PCT / 2.0)
          qty_rem = 0.0
          break

      if qty_rem > 0:
        exit_px = float(c[end_j])
        realized_gross += (exit_px - entry_px) * qty_rem
        realized_fee += (entry_px + exit_px) * qty_rem * (SLIPPAGE_PCT / 2.0)

      trades.append({"gross": realized_gross, "net": realized_gross - realized_fee})
      cooldown_until = end_j

  if not trades:
    return {"Trades": 0, "Win_%": 0.0, "Gross_PnL_Rs": 0.0, "Net_PnL_Rs": 0.0, "PF": 0.0}
  g_arr = np.array([t["gross"] for t in trades], dtype=float)
  n_arr = np.array([t["net"] for t in trades], dtype=float)
  gp = float(np.sum(n_arr[n_arr > 0])) if np.any(n_arr > 0) else 0.0
  gl = abs(float(np.sum(n_arr[n_arr < 0]))) if np.any(n_arr < 0) else 0.0
  return {
      "Trades": len(trades),
      "Win_%": round(float(np.mean(n_arr > 0) * 100.0), 1),
      "Gross_PnL_Rs": round(float(np.sum(g_arr)), 0),
      "Net_PnL_Rs": round(float(np.sum(n_arr)), 0),
      "PF": round(gp / gl, 2) if gl > 0 else np.inf,
  }


def main():
  gc = gspread.service_account_from_dict(json.loads(os.environ["GSHEET_KEY"]))
  sh = gc.open(SHEET_NAME)
  raw = sh.worksheet(WATCHLIST_TAB).col_values(1)
  stocks = list(dict.fromkeys([clean_symbol(s) for s in raw if is_equity_stock(s)]))

  stock_frames = []
  t0 = time.time()
  for i, sym in enumerate(stocks, start=1):
    try:
      df_d = normalize_ohlcv(
          yf.download(f"{sym}.NS", period=PERIOD, interval="1d", auto_adjust=False, progress=False, threads=False, timeout=15)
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
    time.sleep(0.05)

  variants = [
      ("Base_2R_TO6Cr",      dict(min_daily_to=60_000_000,  target_r=2.0, be_trigger_r=None, partial_1_5r=False)),
      ("BE_1.5R_Tgt2R_6Cr",  dict(min_daily_to=60_000_000,  target_r=2.0, be_trigger_r=1.5,  partial_1_5r=False)),
      ("Part1.5R_Tgt2.5_6Cr",dict(min_daily_to=60_000_000,  target_r=2.5, be_trigger_r=None, partial_1_5r=True)),
      ("Base_2R_TO10Cr",     dict(min_daily_to=100_000_000, target_r=2.0, be_trigger_r=None, partial_1_5r=False)),
      ("BE_1.5R_Tgt2R_10Cr", dict(min_daily_to=100_000_000, target_r=2.0, be_trigger_r=1.5,  partial_1_5r=False)),
      ("Base_2R_TO15Cr",     dict(min_daily_to=150_000_000, target_r=2.0, be_trigger_r=None, partial_1_5r=False)),
  ]

  rows = []
  for name, kw in variants:
    res = run_variant(stock_frames, **kw)
    res["Variant"] = name
    rows.append(res)

  df_out = pd.DataFrame(rows)[["Variant", "Trades", "Win_%", "Gross_PnL_Rs", "Net_PnL_Rs", "PF"]]
  print("\n" + df_out.to_string(index=False), flush=True)

  titles = [w.title for w in sh.worksheets()]
  ws = sh.worksheet(OUTPUT_TAB) if OUTPUT_TAB in titles else sh.add_worksheet(OUTPUT_TAB, 20, 10)
  ws.clear()
  ws.update(range_name="A1", values=[df_out.columns.tolist()] + df_out.astype(str).values.tolist(), value_input_option="USER_ENTERED")
  print(f"Updated tab: {OUTPUT_TAB}", flush=True)


if __name__ == "__main__":
  main()
