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
AUDIT_TAB = "Audit_Sweep_2R"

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


def main():
  gc = gspread.service_account_from_dict(json.loads(os.environ["GSHEET_KEY"]))
  sh = gc.open(SHEET_NAME)
  raw = sh.worksheet(WATCHLIST_TAB).col_values(1)
  stocks = list(dict.fromkeys([clean_symbol(s) for s in raw if is_equity_stock(s)]))

  trades: list[dict] = []
  for sym in stocks:
    try:
      df_d = normalize_ohlcv(
          yf.download(
              f"{sym}.NS", period=PERIOD, interval="1d",
              auto_adjust=False, progress=False, threads=False, timeout=15,
          )
      )
      if df_d.empty or len(df_d) < 260:
        continue
      df_d["TO_D"] = df_d["Close"] * df_d["Volume"]
      df_d["Vol_20D"] = df_d["Volume"].rolling(LOOKBACK_20D).mean()
      df_d["TO_20D"] = df_d["TO_D"].rolling(LOOKBACK_20D).mean()
      df_w = build_weekly(df_d)
      if len(df_w) < 35:
        continue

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

        post_sl = [x for x in sl_w if x > p_idx and x + WEEKLY_PIVOT_N < len(df_w)]
        if not post_sl:
          continue
        sweep_low_idx = post_sl[0]
        if not (wl[sweep_low_idx] < wl[prev_low_idx] and wc[sweep_low_idx] > wl[prev_low_idx]):
          continue

        ref_high = float(wh[p_idx])
        sh_date = str(w_dates[p_idx].date())
        sweep_date = str(w_dates[sweep_low_idx].date())
        sweep_low = float(wl[sweep_low_idx])
        sweep_depth_pct = round(((wl[prev_low_idx] - sweep_low) / wl[prev_low_idx]) * 100.0, 2)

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

        cross_date = str(d_dates[cross_idx].date())
        entry_i, entry_px, retest_vol_ratio = None, None, None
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
          elif l[nxt] <= ref_high:
            entry_i, entry_px = nxt, ref_high
          if entry_i is not None:
            retest_vol_ratio = round(float(v[r] / avg_vol_d[r]), 2)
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
        exit_j = end_j
        exit_px = float(c[end_j])
        reason = "TIME"

        for j in range(entry_i, end_j + 1):
          if l[j] <= sl_px:
            exit_px, exit_j, reason = sl_px, j, "SL"
            break
          if h[j] >= tgt_px:
            exit_px, exit_j, reason = tgt_px, j, "TGT_2R"
            break

        gross = (exit_px - entry_px) * qty
        fee = (entry_px + exit_px) * qty * (SLIPPAGE_PCT / 2.0)
        net = gross - fee

        trades.append({
            "Symbol": sym,
            "SH_Date": sh_date,
            "Sweep_Date": sweep_date,
            "Cross_Date": cross_date,
            "Entry_Date": str(d_dates[entry_i].date()),
            "Exit_Date": str(d_dates[exit_j].date()),
            "Days_Held": int(exit_j - entry_i),
            "Reason": reason,
            "Sweep_%": sweep_depth_pct,
            "Retest_Vol_x": retest_vol_ratio,
            "SL_%": round((risk / entry_px) * 100.0, 2),
            "Ref_High": round(ref_high, 2),
            "Entry_Px": round(entry_px, 2),
            "SL_Px": round(sl_px, 2),
            "Tgt_2R": round(tgt_px, 2),
            "Exit_Px": round(exit_px, 2),
            "Net_PnL_Rs": round(net, 0),
            "R_Mult": round((exit_px - entry_px) / risk, 2),
            "TV_Link": f"https://www.tradingview.com/chart/?symbol=NSE%3A{sym}",
        })
        cooldown_until = end_j
    except Exception:
      pass
    time.sleep(0.05)

  if not trades:
    print("No audit trades.")
    return

  df_t = pd.DataFrame(trades)
  winners = df_t.sort_values("Net_PnL_Rs", ascending=False).head(15)
  losers = df_t.sort_values("Net_PnL_Rs", ascending=True).head(15)
  sample = pd.concat([winners, losers], ignore_index=True)

  titles = [w.title for w in sh.worksheets()]
  ws = sh.worksheet(AUDIT_TAB) if AUDIT_TAB in titles else sh.add_worksheet(AUDIT_TAB, 50, 22)
  ws.clear()
  ws.update(
      range_name="A1",
      values=[sample.columns.tolist()] + sample.astype(str).values.tolist(),
      value_input_option="USER_ENTERED",
  )
  print(f"Exported {len(sample)} rows to {AUDIT_TAB}", flush=True)


if __name__ == "__main__":
  main()
