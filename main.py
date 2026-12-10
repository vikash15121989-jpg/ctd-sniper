from datetime import datetime, timedelta
import json
import os
import gspread
import numpy as np
import pandas as pd
import pytz
import yfinance as yf

IST = pytz.timezone("Asia/Kolkata")
LOOKBACK_20D = 20
EMA_LEN = 20
CONS_MIN_BARS = 4
CONS_LOOKBACK = 8
CONS_MAX_RANGE_PCT = 0.12
VOL_10D_LOOKBACK = 10
VOL_RECENT_WINDOW = 10       # Last 10 trading days window for 10D max volume spike
MAX_RISK_PCT = 0.12
MIN_TURNOVER = 40_000_000    # ₹4 Cr minimum 20D avg turnover
RR_RATIO = 2.0
FIXED_TARGET_PCTS = [4.0, 6.0, 8.0]

LEFT_BARS = 3
RIGHT_BARS = 3

TAB_NAME = "WK_CHOCH_D20EMA_VOL10D_BT"

print(
    "=== CTD_SNIPER BACKTEST: WEEKLY 3L+3R CHOCH -> DAILY 20 EMA CONSOLIDATION"
    " -> 10D MAX VOL SPIKE ==="
)

NON_STOCK_KEYWORDS = (
    "BEES",
    "ETF",
    "GOLD",
    "SILVER",
    "NIFTY",
    "LIQUID",
    "SENSEX",
    "FINNIFTY",
    "MIDCPNIFTY",
    "NEXT50",
    "MON100",
    "MAFANG",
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
  if any(kw in c for kw in NON_STOCK_KEYWORDS):
    return False
  return True


try:
  gc = gspread.service_account_from_dict(json.loads(os.environ["GSHEET_KEY"]))
  sh = gc.open("CTD_Sniper")
  raw = sh.worksheet("Watchlist").col_values(1)
  STOCKS = list(
      dict.fromkeys([s.strip().upper() for s in raw if is_equity_stock(s)])
  )
  print(f"✅ Loaded {len(STOCKS)} equity stocks.")
except Exception as e:
  print(f"❌ Google Sheet Connection Error: {e}")
  STOCKS = []


def extract_3l3r_pivots(highs: np.ndarray, lows: np.ndarray, up_to_idx: int):
  """Extracts strict 3L + 3R swing highs and lows confirmed by `up_to_idx`."""
  pivots = []
  max_pivot_idx = up_to_idx - RIGHT_BARS
  if max_pivot_idx < LEFT_BARS:
    return pivots

  for p in range(LEFT_BARS, max_pivot_idx + 1):
    left_h = highs[p - LEFT_BARS : p]
    right_h = highs[p + 1 : p + RIGHT_BARS + 1]
    if highs[p] > np.max(left_h) and highs[p] > np.max(right_h):
      pivots.append((p, p + RIGHT_BARS, "H", float(highs[p])))

    left_l = lows[p - LEFT_BARS : p]
    right_l = lows[p + 1 : p + RIGHT_BARS + 1]
    if lows[p] < np.min(left_l) and lows[p] < np.min(right_l):
      pivots.append((p, p + RIGHT_BARS, "L", float(lows[p])))

  pivots.sort(key=lambda x: x[0])
  return pivots


def get_weekly_3l3r_bullish_choch_events(df_w: pd.DataFrame):
  """
    Finds confirmed Weekly 3L+3R bullish CHoCH events without look-ahead:
    1. Confirmed 3L+3R LH + LL structure up to `w_idx - 1`.
    2. Last selling candle (`Close < Open`) around LH had its Low broken.
    3. Weekly candle `w_idx` closes above `lh_price` (`closes[w_idx] > lh_price`
       and `closes[w_idx - 1] <= lh_price`).
    Returns list of dicts with `choch_dt`, `lh_price`, `ll_price`, `breakout_lvl`, `w_idx`.
    """
  events = []
  if df_w is None or df_w.empty:
    return events

  n_w = len(df_w)
  if n_w < LEFT_BARS + RIGHT_BARS + 5:
    return events

  opens = df_w["Open"].values.astype(float)
  highs = df_w["High"].values.astype(float)
  lows = df_w["Low"].values.astype(float)
  closes = df_w["Close"].values.astype(float)
  dates = df_w.index

  last_event_lh = None

  for w_idx in range(LEFT_BARS + RIGHT_BARS + 3, n_w - 2):
    pivots = extract_3l3r_pivots(highs, lows, w_idx - 1)
    sh_pivots = [x for x in pivots if x[2] == "H"]
    sl_pivots = [x for x in pivots if x[2] == "L"]

    if len(sh_pivots) < 2 or len(sl_pivots) < 2:
      continue

    prev_sh_idx, _, _, prev_sh = sh_pivots[-2]
    lh_idx, lh_conf_idx, _, lh_price = sh_pivots[-1]

    prev_sl_idx, _, _, prev_sl = sl_pivots[-2]
    ll_idx, ll_conf_idx, _, ll_price = sl_pivots[-1]

    if not (lh_price < prev_sh and ll_price < prev_sl and ll_idx > lh_idx):
      continue

    last_sell_idx = None
    for s in range(lh_idx, max(-1, lh_idx - 5), -1):
      if closes[s] < opens[s]:
        last_sell_idx = s
        break
    if last_sell_idx is None:
      continue

    sell_low = float(lows[last_sell_idx])
    if not any(float(lows[r]) < sell_low for r in range(lh_idx + 1, ll_idx + 1)):
      continue

    if float(closes[w_idx - 1]) <= lh_price and float(closes[w_idx]) > lh_price:
      if last_event_lh == (lh_idx, round(lh_price, 2)):
        continue
      last_event_lh = (lh_idx, round(lh_price, 2))

      # Next resistance swing high above lh_price if available, else lh_price * 1.03
      higher_shs = [x[3] for x in sh_pivots if x[3] > lh_price * 1.01]
      entry_lvl = (
          round(float(min(higher_shs)), 2)
          if higher_shs
          else round(lh_price * 1.02, 2)
      )

      events.append({
          "w_idx": w_idx,
          "choch_dt": dates[w_idx],
          "lh_price": round(lh_price, 2),
          "ll_price": round(ll_price, 2),
          "entry_lvl": entry_lvl,
      })

  return events


def has_20ema_consolidation_and_10d_vol_spike(
    d_highs: np.ndarray,
    d_lows: np.ndarray,
    d_closes: np.ndarray,
    d_vols: np.ndarray,
    d_ema20: np.ndarray,
    d_dates: pd.DatetimeIndex,
    after_dt,
    eval_idx: int,
):
  """
    Checks from `after_dt` up to `eval_idx`:
    1. Daily 20 EMA consolidation: at least CONS_MIN_BARS daily candles within
       CONS_LOOKBACK bars ending at `eval_idx` (after `after_dt`) with range <= CONS_MAX_RANGE_PCT
       and closes anchored around/above 20 EMA.
    2. Within the last VOL_RECENT_WINDOW (10) trading days up to `eval_idx`, at least one
       session has Volume > Max(previous 10 trading days volume).
    """
  # Find start index in daily bars strictly after `after_dt`
  start_pos = int(np.searchsorted(d_dates, after_dt, side="right"))
  if eval_idx - start_pos + 1 < CONS_MIN_BARS:
    return False, None, None, None, None

  win_start = max(start_pos, eval_idx - CONS_LOOKBACK + 1)
  if eval_idx - win_start + 1 < CONS_MIN_BARS:
    return False, None, None, None, None

  seg_h = d_highs[win_start : eval_idx + 1]
  seg_l = d_lows[win_start : eval_idx + 1]
  seg_c = d_closes[win_start : eval_idx + 1]
  seg_e = d_ema20[win_start : eval_idx + 1]

  box_h = float(np.max(seg_h))
  box_l = float(np.min(seg_l))
  if box_l <= 0 or ((box_h - box_l) / box_l) > CONS_MAX_RANGE_PCT:
    return False, None, None, None, None

  ema_ok = np.all(
      (seg_c >= seg_e * 0.95)
      & (np.abs(seg_c - seg_e) / np.maximum(1e-6, seg_e) <= 0.07)
  )
  if not ema_ok:
    return False, None, None, None, None

  # Check 10-day max volume spike strictly within last VOL_RECENT_WINDOW (10) trading days
  vol_scan_start = max(
      max(VOL_10D_LOOKBACK, start_pos), eval_idx - VOL_RECENT_WINDOW + 1
  )
  if vol_scan_start > eval_idx:
    return False, None, None, None, None

  best_ratio = 0.0
  best_vol_dt = None

  for idx in range(vol_scan_start, eval_idx + 1):
    prev_10 = d_vols[idx - VOL_10D_LOOKBACK : idx]
    if len(prev_10) == VOL_10D_LOOKBACK and not np.any(np.isnan(prev_10)):
      m10 = float(np.max(prev_10))
      cur_v = float(d_vols[idx])
      if m10 > 0 and cur_v > m10:
        ratio = round(cur_v / m10, 2)
        if ratio >= best_ratio:
          best_ratio = ratio
          best_vol_dt = d_dates[idx].strftime("%Y-%m-%d")

  if best_vol_dt is None:
    return False, None, None, None, None

  return True, best_vol_dt, best_ratio, round(box_h, 2), round(box_l, 2)


def simulate_rr_trade(w_highs, w_lows, w_dates, start_idx, entry_price, sl_price):
  risk_pts = entry_price - sl_price
  tp_price = round(entry_price + (RR_RATIO * risk_pts), 2)
  for e in range(start_idx, len(w_highs)):
    if float(w_lows[e]) <= sl_price:
      pnl = round(((sl_price - entry_price) / entry_price) * 100.0, 2)
      return "LOSS", pnl, w_dates[e].strftime("%Y-%m-%d"), tp_price, e
    if float(w_highs[e]) >= tp_price:
      pnl = round(((tp_price - entry_price) / entry_price) * 100.0, 2)
      return "WIN", pnl, w_dates[e].strftime("%Y-%m-%d"), tp_price, e
  return None


def simulate_fixed_pct(w_highs, w_lows, start_idx, entry_price, sl_price, tgt_pct):
  tp_price = round(entry_price * (1.0 + (tgt_pct / 100.0)), 2)
  for e in range(start_idx, len(w_highs)):
    if float(w_lows[e]) <= sl_price:
      pnl = round(((sl_price - entry_price) / entry_price) * 100.0, 2)
      return "LOSS", pnl
    if float(w_highs[e]) >= tp_price:
      pnl = round(((tp_price - entry_price) / entry_price) * 100.0, 2)
      return "WIN", pnl
  return None


def backtest_concept_symbol(symbol: str):
  rows = []
  try:
    sym_clean = clean_symbol(symbol)
    ticker = f"{sym_clean}.NS"

    df_d = yf.download(
        ticker,
        start="2014-01-01",
        interval="1d",
        auto_adjust=False,
        progress=False,
        threads=False,
    )
    df_w = yf.download(
        ticker,
        start="2014-01-01",
        interval="1wk",
        auto_adjust=False,
        progress=False,
        threads=False,
    )

    if df_d is None or df_d.empty or df_w is None or df_w.empty:
      return rows

    if isinstance(df_d.columns, pd.MultiIndex):
      df_d.columns = df_d.columns.get_level_values(0)
    if isinstance(df_w.columns, pd.MultiIndex):
      df_w.columns = df_w.columns.get_level_values(0)

    df_d.dropna(subset=["Open", "High", "Low", "Close", "Volume"], inplace=True)
    df_w.dropna(subset=["Open", "High", "Low", "Close"], inplace=True)

    if df_d.index.tz is not None:
      df_d.index = df_d.index.tz_localize(None)
    if df_w.index.tz is not None:
      df_w.index = df_w.index.tz_localize(None)

    if (
        len(df_w) < LEFT_BARS + RIGHT_BARS + 6
        or len(df_d) < max(LOOKBACK_20D, EMA_LEN, VOL_10D_LOOKBACK) + 15
    ):
      return rows

    df_d["Turnover"] = df_d["Close"] * df_d["Volume"]
    df_d["Avg_Turnover_20D"] = df_d["Turnover"].rolling(window=LOOKBACK_20D).mean()
    df_d["EMA_20"] = df_d["Close"].ewm(span=EMA_LEN, adjust=False).mean()

    d_highs = df_d["High"].values.astype(float)
    d_lows = df_d["Low"].values.astype(float)
    d_closes = df_d["Close"].values.astype(float)
    d_vols = df_d["Volume"].values.astype(float)
    d_ema20 = df_d["EMA_20"].values.astype(float)
    d_to20 = df_d["Avg_Turnover_20D"].values.astype(float)
    d_dates = df_d.index

    w_highs = df_w["High"].values.astype(float)
    w_lows = df_w["Low"].values.astype(float)
    w_dates = df_w.index

    choch_events = get_weekly_3l3r_bullish_choch_events(df_w)
    if not choch_events:
      return rows

    last_exit_w_idx = -1

    for ev in choch_events:
      choch_w_idx = ev["w_idx"]
      choch_dt = ev["choch_dt"]
      entry_price = ev["entry_lvl"]

      # Scan daily sessions starting from next week up to 6 weeks after weekly CHoCH
      win_start_dt = choch_dt + timedelta(days=1)
      win_end_dt = choch_dt + timedelta(days=45)

      d_start = int(np.searchsorted(d_dates, win_start_dt, side="left"))
      d_end = int(np.searchsorted(d_dates, win_end_dt, side="right")) - 1

      for d_idx in range(d_start, min(d_end + 1, len(d_dates) - 2)):
        # Corresponding weekly candle index
        w_pos = int(np.searchsorted(w_dates, d_dates[d_idx], side="right")) - 1
        if w_pos <= choch_w_idx or w_pos <= last_exit_w_idx or w_pos >= len(w_dates) - 2:
          continue

        avg_to = d_to20[d_idx]
        if np.isnan(avg_to) or avg_to < MIN_TURNOVER:
          continue

        last_close = float(d_closes[d_idx])
        # GTT validity: Entry_Price > Last_Close and price triggers on next/subsequent week
        if not (entry_price > last_close):
          continue

        ok, vol_dt, vol_ratio, box_h, box_l = (
            has_20ema_consolidation_and_10d_vol_spike(
                d_highs,
                d_lows,
                d_closes,
                d_vols,
                d_ema20,
                d_dates,
                choch_dt,
                d_idx,
            )
        )
        if not ok:
          continue

        # Ensure entry level is crossed in subsequent weekly candles (`w_pos + 1` onward)
        trigger_w_idx = None
        for t_idx in range(w_pos + 1, len(w_highs) - 1):
          if float(w_highs[t_idx]) >= entry_price:
            trigger_w_idx = t_idx
            break

        if trigger_w_idx is None or trigger_w_idx <= last_exit_w_idx:
          continue

        sl_price = round(min(box_l, float(d_ema20[d_idx])) * 0.995, 2)
        if sl_price >= entry_price:
          sl_price = round(entry_price * 0.95, 2)

        risk_pts = entry_price - sl_price
        if risk_pts <= 0 or (risk_pts / entry_price) > MAX_RISK_PCT:
          continue

        rr_sim = simulate_rr_trade(
            w_highs, w_lows, w_dates, trigger_w_idx, entry_price, sl_price
        )
        if rr_sim is None:
          continue

        res_1_2, pnl_1_2, exit_dt_str, tp_1_2, ex_idx = rr_sim

        pct_outcomes = {}
        for pct in FIXED_TARGET_PCTS:
          p_sim = simulate_fixed_pct(
              w_highs, w_lows, trigger_w_idx, entry_price, sl_price, pct
          )
          pct_outcomes[pct] = p_sim[0] if p_sim else "OPEN"

        entry_dt_str = w_dates[trigger_w_idx].strftime("%Y-%m-%d")
        rows.append([
            sym_clean,
            entry_dt_str[:4],
            choch_dt.strftime("%Y-%m-%d"),
            ev["lh_price"],
            ev["ll_price"],
            box_l,
            box_h,
            vol_dt,
            vol_ratio,
            round(last_close, 2),
            entry_price,
            entry_dt_str,
            exit_dt_str,
            sl_price,
            tp_1_2,
            res_1_2,
            pnl_1_2,
            pct_outcomes.get(4.0, "OPEN"),
            pct_outcomes.get(6.0, "OPEN"),
            pct_outcomes.get(8.0, "OPEN"),
        ])

        last_exit_w_idx = ex_idx
        break

    return rows
  except Exception:
    return []


all_rows = []
for sym in STOCKS:
  all_rows.extend(backtest_concept_symbol(sym))

if all_rows:
  cols = [
      "Symbol",
      "Year",
      "Wk_CHoCH_Date",
      "LH_Level",
      "LL_Level",
      "D_Cons_Low",
      "D_Cons_High",
      "Vol10D_Spike_Date",
      "Vol_vs_10DMax_x",
      "Signal_Close",
      "Entry_Price",
      "Entry_Week",
      "Exit_Week",
      "SL_Price",
      "TP_1_2RR",
      "Result_1_2RR",
      "PnL_1_2RR_%",
      "Tgt_4Pct_Res",
      "Tgt_6Pct_Res",
      "Tgt_8Pct_Res",
  ]
  df_all = pd.DataFrame(all_rows, columns=cols)

  tot = len(df_all)
  w_rr = len(df_all[df_all["Result_1_2RR"] == "WIN"])
  wr_rr = round((w_rr / tot) * 100, 2)
  pnl_rr = round(df_all["PnL_1_2RR_%"].sum(), 2)
  num_years = max(1, df_all["Year"].nunique())
  avg_yr = round(tot / num_years, 1)

  print("\n===========================================================")
  print(" CONCEPT BACKTEST: WK CHoCH -> D 20EMA CONS -> 10D VOL SPIKE")
  print("===========================================================")
  print(
      f" 1:2 RR OVERALL | Trades: {tot} (~{avg_yr}/yr) | Win Rate: {wr_rr}% |"
      f" PnL: {pnl_rr}%"
  )
  for pct, col_name in [
      (4.0, "Tgt_4Pct_Res"),
      (6.0, "Tgt_6Pct_Res"),
      (8.0, "Tgt_8Pct_Res"),
  ]:
    closed = df_all[df_all[col_name].isin(["WIN", "LOSS"])]
    if not closed.empty:
      c_w = len(closed[closed[col_name] == "WIN"])
      c_wr = round((c_w / len(closed)) * 100, 2)
      print(
          f" FIXED {pct:>4.1f}% | Closed: {len(closed):<4} | Wins: {c_w:<4} |"
          f" Win Rate: {c_wr:>6}%"
      )
  print("-----------------------------------------------------------")
  for yr, grp in df_all.groupby("Year", sort=True):
    y_tot = len(grp)
    y_w = len(grp[grp["Result_1_2RR"] == "WIN"])
    y_wr = round((y_w / y_tot) * 100, 2) if y_tot else 0.0
    y_pnl = round(grp["PnL_1_2RR_%"].sum(), 2)
    print(
        f" YEAR {yr} | Trades: {y_tot:<4} | 1:2 WR: {y_wr:>6}% | 1:2 PnL:"
        f" {y_pnl:>8}%"
    )
  print("===========================================================")

  try:
    titles = [x.title for x in sh.worksheets()]
    ws = (
        sh.worksheet(TAB_NAME)
        if TAB_NAME in titles
        else sh.add_worksheet(TAB_NAME, max(3000, tot + 20), 21)
    )
    ws.clear()
    ws.append_row([
        "WK 3L+3R CHOCH -> DAILY 20EMA CONS -> 10D MAX VOL SPIKE |"
        f" {datetime.now(IST).strftime('%d-%b-%Y')}"
    ])
    ws.append_row(cols)
    ws.append_rows(all_rows, value_input_option="USER_ENTERED")
    print(f"✅ Saved concept backtest log to '{TAB_NAME}'!")
  except Exception as e:
    print(f"❌ Sheet update error: {e}")
else:
  print("⚠️ Is strict concept ke hisaab se koi trade nahi mili.")
      
