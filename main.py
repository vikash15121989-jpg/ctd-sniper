from datetime import datetime
import json
import os
import time
import gspread
import numpy as np
import pandas as pd
import pytz
import yfinance as yf

IST = pytz.timezone("Asia/Kolkata")
LOOKBACK_20D = 20
MAX_RISK_PCT = 0.12          # Max 12% risk cap from entry to SL
MIN_TURNOVER = 40_000_000    # ₹4 Cr minimum 20D avg turnover
FIXED_TARGET_PCT = 4.0       # Primary target % from backtest
MAX_CHASE_ABOVE_SH = 0.015   # Max 1.5% above sh_price for immediate GTT readiness
MAX_BELOW_SH_WATCH = 0.05    # Watch if within 5% below sh_price and above SL

SHEET_NAME = "CTD_Sniper"
WATCHLIST_TAB = "Watchlist"
READY_TAB = "Ready For Tomorrow"

print(
    "=== CTD_SNIPER LIVE SCANNER: WEEKLY LL/LH -> SELL LOW BREAK ->"
    " SH ENTRY & STRUCTURAL SL -> 'Ready For Tomorrow' ==="
)

# -------------------------------------------------------------
# 1. GOOGLE SHEETS CONNECTION & STOCK-ONLY WATCHLIST LOAD
# -------------------------------------------------------------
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
  sh = gc.open(SHEET_NAME)
  raw = sh.worksheet(WATCHLIST_TAB).col_values(1)
  STOCKS = list(
      dict.fromkeys([s.strip().upper() for s in raw if is_equity_stock(s)])
  )
  print(f"✅ Loaded {len(STOCKS)} equity stocks.", flush=True)
except Exception as e:
  print(f"❌ Google Sheet Connection Error: {e}", flush=True)
  STOCKS = []


def get_confirmed_weekly_swing_high(
    df_w: pd.DataFrame,
    pullback_break_mode: str = "close",
    require_ll_lh: bool = True,
):
  """
    Finds the latest confirmed Weekly Swing High without look-ahead:
    1. Prior downtrend context (`LL` + `LH`) on weekly candles.
    2. Candidate weekly swing high `h_idx`.
    3. Last selling candle (`Close < Open`) around `h_idx`; pullback is valid ONLY
       when a subsequent candle breaks `lows[last_sell_idx]`.
    """
  if df_w is None or df_w.empty or len(df_w) < 6:
    return None, None, None, None, None

  opens = df_w["Open"].values.astype(float)
  highs = df_w["High"].values.astype(float)
  lows = df_w["Low"].values.astype(float)
  closes = df_w["Close"].values.astype(float)
  dates = df_w.index

  local_highs = []
  local_lows = []
  for j in range(1, len(df_w) - 1):
    if highs[j] > highs[j - 1] and highs[j] >= highs[j + 1]:
      local_highs.append((j, float(highs[j])))
    if lows[j] < lows[j - 1] and lows[j] <= lows[j + 1]:
      local_lows.append((j, float(lows[j])))

  confirmed_result = (None, None, None, None, None)

  for h_idx in range(2, len(df_w) - 1):
    sh_price = float(highs[h_idx])
    if not (sh_price > highs[h_idx - 1] and sh_price >= highs[h_idx + 1]):
      continue

    if require_ll_lh:
      prior_hs = [val for (idx_h, val) in local_highs if idx_h < h_idx]
      prior_ls = [val for (idx_l, val) in local_lows if idx_l < h_idx]
      if len(prior_hs) < 2 or len(prior_ls) < 2:
        continue
      has_lh = prior_hs[-1] < prior_hs[-2]
      has_ll = prior_ls[-1] < prior_ls[-2]
      if not (has_lh and has_ll):
        continue

    last_sell_idx = None
    for s in range(h_idx, max(-1, h_idx - 5), -1):
      if closes[s] < opens[s]:
        last_sell_idx = s
        break
    if last_sell_idx is None:
      continue

    sell_low = float(lows[last_sell_idx])

    conf_idx = None
    for p in range(h_idx + 1, len(df_w)):
      broke_sell_low = (
          (float(closes[p]) < sell_low)
          if pullback_break_mode == "close"
          else (float(lows[p]) < sell_low)
      )
      if broke_sell_low:
        conf_idx = p
        break

    if conf_idx is not None:
      confirmed_result = (
          round(sh_price, 2),
          h_idx,
          conf_idx,
          dates[h_idx],
          dates[conf_idx],
      )

  return confirmed_result


def scan_stock_for_tomorrow(symbol: str):
  try:
    sym_clean = clean_symbol(symbol)
    ticker = f"{sym_clean}.NS"

    df_d = yf.download(
        ticker,
        period="6mo",
        interval="1d",
        auto_adjust=False,
        progress=False,
        threads=False,
    )
    df_w = yf.download(
        ticker,
        period="3y",
        interval="1wk",
        auto_adjust=False,
        progress=False,
        threads=False,
    )

    if df_d is None or df_d.empty or df_w is None or df_w.empty:
      return None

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

    if len(df_w) < 8 or len(df_d) < LOOKBACK_20D + 2:
      return None

    df_d["Turnover"] = df_d["Close"] * df_d["Volume"]
    avg_to = float(df_d["Turnover"].tail(LOOKBACK_20D).mean())
    if np.isnan(avg_to) or avg_to < MIN_TURNOVER:
      return None

    sh_price, h_idx, conf_idx, sh_dt, conf_dt = (
        get_confirmed_weekly_swing_high(df_w)
    )
    if sh_price is None or conf_idx is None:
      return None

    w_lows = df_w["Low"].values.astype(float)
    w_closes = df_w["Close"].values.astype(float)
    last_w_idx = len(df_w) - 1

    # Ensure weekly swing-high cross/breakout has occurred on or after confirmation
    if last_w_idx <= conf_idx:
      return None

    # Check if latest weekly candle or recent week crossed sh_price
    crossed_now_or_recently = (
        float(w_closes[last_w_idx]) > sh_price
        or (
            last_w_idx >= 1
            and float(w_closes[last_w_idx - 1]) <= sh_price
            and float(w_closes[last_w_idx]) > sh_price
        )
    )
    if not crossed_now_or_recently:
      return None

    cmp_price = round(float(df_d["Close"].iloc[-1]), 2)
    entry_price = round(float(sh_price), 2)

    sl_ref_low = float(np.min(w_lows[conf_idx : last_w_idx + 1]))
    sl_price = round(min(sl_ref_low, float(w_lows[last_w_idx])) * 0.995, 2)
    if sl_price >= entry_price:
      sl_price = round(entry_price * 0.95, 2)

    # Skip if price has already broken below structural SL
    if cmp_price <= sl_price:
      return None

    risk_pct = ((entry_price - sl_price) / entry_price) * 100.0
    if risk_pct <= 0 or (risk_pct / 100.0) > MAX_RISK_PCT:
      return None

    # Classify readiness for tomorrow's session
    if entry_price <= cmp_price <= entry_price * (1.0 + MAX_CHASE_ABOVE_SH):
      status = "READY_GTT_NOW"
    elif entry_price * (1.0 - MAX_BELOW_SH_WATCH) <= cmp_price < entry_price:
      status = "WATCH_SH_CROSS"
    else:
      return None

    tp_4pct = round(entry_price * (1.0 + (FIXED_TARGET_PCT / 100.0)), 2)
    avg_to_cr = round(avg_to / 10_000_000.0, 2)
    tv_url = f"https://in.tradingview.com/chart/?symbol=NSE:{sym_clean}"

    return [
        sym_clean,
        status,
        cmp_price,
        entry_price,
        sl_price,
        tp_4pct,
        round(risk_pct, 2),
        sh_dt.strftime("%Y-%m-%d"),
        conf_dt.strftime("%Y-%m-%d"),
        avg_to_cr,
        tv_url,
    ]
  except Exception:
    return None


# -------------------------------------------------------------
# 2. RUN SCANNER & WRITE 'Ready For Tomorrow' SHEET
# -------------------------------------------------------------
ready_rows = []
t0 = time.time()
total_stocks = len(STOCKS)

for i, sym in enumerate(STOCKS, start=1):
  row = scan_stock_for_tomorrow(sym)
  if row is not None:
    ready_rows.append(row)
  if i % 50 == 0 or i == total_stocks:
    elapsed = round(time.time() - t0, 1)
    print(
        f"⏳ Progress: {i}/{total_stocks} stocks | Ready found: {len(ready_rows)}"
        f" | Elapsed: {elapsed}s",
        flush=True,
    )

cols = [
    "Symbol",
    "Status",
    "CMP",
    "Entry_Price",
    "SL_Price",
    "Target_4Pct",
    "Risk_%",
    "Swing_High_Date",
    "Pullback_Conf_Date",
    "Avg_Turnover_Cr",
    "TradingView",
]

if ready_rows:
  ready_rows.sort(key=lambda r: (0 if r[1] == "READY_GTT_NOW" else 1, r[6]))
  print(f"\n✅ Total stocks ready/watching for tomorrow: {len(ready_rows)}")
  for r in ready_rows[:25]:
    print(
        f"  {r[0]:<12} | {r[1]:<16} | CMP: {r[2]:<8} | Entry: {r[3]:<8}"
        f" | SL: {r[4]:<8} | TP4%: {r[5]:<8} | Risk: {r[6]}%"
    )
else:
  print("\n⚠️ Koi stock abhi tomorrow ke liye ready nahi mila.")

try:
  titles = [x.title for x in sh.worksheets()]
  ws = (
      sh.worksheet(READY_TAB)
      if READY_TAB in titles
      else sh.add_worksheet(READY_TAB, max(1000, len(ready_rows) + 20), len(cols))
  )
  ws.clear()
  ws.append_row([
      f"READY FOR TOMORROW | WEEKLY LL/LH -> SH ENTRY & SL | "
      f"{datetime.now(IST).strftime('%d-%b-%Y %I:%M %p IST')}"
  ])
  ws.append_row(cols)
  if ready_rows:
    ws.append_rows(ready_rows, value_input_option="USER_ENTERED")
  print(f"✅ Updated '{READY_TAB}' sheet ({len(ready_rows)} rows)!")
except Exception as e:
  print(f"❌ Sheet update error: {e}")
    
