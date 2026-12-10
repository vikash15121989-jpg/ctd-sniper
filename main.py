from datetime import datetime
import json
import os
import gspread
import numpy as np
import pandas as pd
import pytz
import yfinance as yf

IST = pytz.timezone("Asia/Kolkata")
LOOKBACK_20D = 20
MAX_RISK_PCT = 0.12
MIN_TURNOVER = 40_000_000      # ₹4 Cr minimum 20D avg turnover
BREAK_MODE = "close"           # "close" or "high"
RR_RATIO = 2.0
FIXED_TARGET_PCTS = [4.0, 6.0, 8.0]

LEFT_BARS = 3
RIGHT_BARS = 3

TAB_NAME = "WK_RECENT_CHOCH_NOBOS_BT"

print(
    "=== CTD_SNIPER BACKTEST: MOST RECENT WEEKLY 3L+3R CHOCH (ONLY IF NO BOS"
    " YET) ==="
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


def get_most_recent_choch_without_bos(df_w: pd.DataFrame, target_idx: int):
  """
    Picks ONLY the most recent Weekly 3L+3R bullish CHoCH up to `target_idx`,
    and returns it ONLY if NO subsequent BOS (break above a post-CHoCH higher
    swing high) has happened prior to `target_idx`.
    """
  if df_w is None or df_w.empty or target_idx < LEFT_BARS + RIGHT_BARS + 4:
    return None

  opens = df_w["Open"].values.astype(float)
  highs = df_w["High"].values.astype(float)
  lows = df_w["Low"].values.astype(float)
  closes = df_w["Close"].values.astype(float)
  dates = df_w.index

  choch_events = []
  last_lh_key = None

  for idx in range(LEFT_BARS + RIGHT_BARS + 3, target_idx + 1):
    pivots = extract_3l3r_pivots(highs, lows, idx - 1)
    sh_pivots = [x for x in pivots if x[2] == "H"]
    sl_pivots = [x for x in pivots if x[2] == "L"]

    if len(sh_pivots) < 2 or len(sl_pivots) < 2:
      continue

    prev_sh = sh_pivots[-2][3]
    lh_idx, _, _, lh_price = sh_pivots[-1]

    prev_sl = sl_pivots[-2][3]
    ll_idx, _, _, ll_price = sl_pivots[-1]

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

    if float(closes[idx - 1]) <= lh_price and float(closes[idx]) > lh_price:
      key = (lh_idx, round(lh_price, 2))
      if key != last_lh_key:
        last_lh_key = key
        choch_events.append({
            "choch_idx": idx,
            "choch_dt": dates[idx],
            "lh_price": round(lh_price, 2),
            "ll_price": round(ll_price, 2),
        })

  if not choch_events:
    return None

  # Strictly take ONLY the most recent CHoCH event
  recent_choch = choch_events[-1]
  c_idx = recent_choch["choch_idx"]
  c_price = recent_choch["lh_price"]

  # Check if any BOS occurred after `c_idx` (before `target_idx`)
  pivots_now = extract_3l3r_pivots(highs, lows, max(0, target_idx - 1))
  post_higher_shs = [
      x[3] for x in pivots_now if x[2] == "H" and x[0] > c_idx and x[3] > c_price
  ]

  if post_higher_shs:
    first_bos_lvl = min(post_higher_shs)
    for k in range(c_idx + 1, target_idx):
      if float(closes[k]) > first_bos_lvl:
        return None  # BOS already happened; this CHoCH is no longer active

  return recent_choch


def get_daily_turnover_on_or_before(df_d: pd.DataFrame, target_dt):
  if df_d is None or df_d.empty:
    return None
  sub = df_d[df_d.index <= target_dt]
  if len(sub) < LOOKBACK_20D:
    return None
  val = float(sub["Avg_Turnover_20D"].iloc[-1])
  return None if np.isnan(val) else val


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


def backtest_recent_choch_no_bos_symbol(symbol: str):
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

    if len(df_w) < LEFT_BARS + RIGHT_BARS + 6 or len(df_d) < LOOKBACK_20D + 10:
      return rows

    df_d["Turnover"] = df_d["Close"] * df_d["Volume"]
    df_d["Avg_Turnover_20D"] = df_d["Turnover"].rolling(window=LOOKBACK_20D).mean()

    w_highs = df_w["High"].values.astype(float)
    w_lows = df_w["Low"].values.astype(float)
    w_closes = df_w["Close"].values.astype(float)
    w_dates = df_w.index

    n_w = len(df_w)
    last_exit_w_idx = -1
    w_idx = LEFT_BARS + RIGHT_BARS + 3

    while w_idx < n_w - 2:
      if w_idx <= last_exit_w_idx:
        w_idx += 1
        continue

      recent_choch = get_most_recent_choch_without_bos(df_w, w_idx)
      if recent_choch is None:
        w_idx += 1
        continue

      c_idx = recent_choch["choch_idx"]
      if w_idx <= c_idx:
        w_idx += 1
        continue

      pivots_now = extract_3l3r_pivots(w_highs, w_lows, w_idx - 1)
      post_shs = [
          x[3]
          for x in pivots_now
          if x[2] == "H" and x[0] > c_idx and x[3] > recent_choch["lh_price"]
      ]
      if not post_shs:
        w_idx += 1
        continue

      entry_price = round(float(min(post_shs)), 2)
      crossed = (
          (
              float(w_closes[w_idx - 1]) <= entry_price
              and float(w_closes[w_idx]) > entry_price
          )
          if BREAK_MODE == "close"
          else (float(w_highs[w_idx]) >= entry_price)
      )
      if not crossed:
        w_idx += 1
        continue

      entry_dt_obj = w_dates[w_idx]
      avg_to = get_daily_turnover_on_or_before(df_d, entry_dt_obj)
      if avg_to is None or avg_to < MIN_TURNOVER:
        w_idx += 1
        continue

      sl_ref_low = float(np.min(w_lows[c_idx : w_idx + 1]))
      sl_price = round(min(sl_ref_low, float(w_lows[w_idx])) * 0.995, 2)
      if sl_price >= entry_price:
        sl_price = round(entry_price * 0.95, 2)

      risk_pts = entry_price - sl_price
      if risk_pts <= 0 or (risk_pts / entry_price) > MAX_RISK_PCT:
        w_idx += 1
        continue

      rr_sim = simulate_rr_trade(
          w_highs, w_lows, w_dates, w_idx, entry_price, sl_price
      )
      if rr_sim is None:
        w_idx += 1
        continue

      res_1_2, pnl_1_2, exit_dt_str, tp_1_2, ex_idx = rr_sim

      pct_outcomes = {}
      for pct in FIXED_TARGET_PCTS:
        p_sim = simulate_fixed_pct(
            w_highs, w_lows, w_idx, entry_price, sl_price, pct
        )
        pct_outcomes[pct] = p_sim[0] if p_sim else "OPEN"

      entry_dt_str = entry_dt_obj.strftime("%Y-%m-%d")
      rows.append([
          sym_clean,
          entry_dt_str[:4],
          recent_choch["choch_dt"].strftime("%Y-%m-%d"),
          recent_choch["lh_price"],
          recent_choch["ll_price"],
          w_idx - c_idx,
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
      w_idx = ex_idx + 1

    return rows
  except Exception:
    return []


all_rows = []
for sym in STOCKS:
  all_rows.extend(backtest_recent_choch_no_bos_symbol(sym))

if all_rows:
  cols = [
      "Symbol",
      "Year",
      "Recent_CHoCH_Date",
      "CHoCH_LH_Level",
      "CHoCH_LL_Level",
      "Wks_After_CHoCH",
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
  print(" RECENT WEEKLY CHOCH (ONLY IF NO BOS YET) BACKTEST")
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
        else sh.add_worksheet(TAB_NAME, max(3000, tot + 20), 17)
    )
    ws.clear()
    ws.append_row([
        "RECENT WK 3L+3R CHOCH (ONLY IF NO BOS YET) |"
        f" {datetime.now(IST).strftime('%d-%b-%Y')}"
    ])
    ws.append_row(cols)
    ws.append_rows(all_rows, value_input_option="USER_ENTERED")
    print(f"✅ Saved backtest log to '{TAB_NAME}'!")
  except Exception as e:
    print(f"❌ Sheet update error: {e}")
else:
  print("⚠️ Is rule ke hisaab se koi trade nahi mili.")
    
