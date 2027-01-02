import os
import io
import re
import html
import time
import zipfile
import logging
import requests
import numpy as np
import pandas as pd
import yfinance as yf
from datetime import datetime, date, timedelta, timezone

# Silence noisy yfinance logs
logging.getLogger("yfinance").setLevel(logging.CRITICAL)

# ==========================================================
# SOIFP — ULTRA RISK-PROOF POSITIONAL SCANNER (12-LAYER SHIELD)
# Philosophy: "No Trade Day is a Big Profit Day"
# ==========================================================
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()
TELEGRAM_CHANNEL_ID = os.getenv("TELEGRAM_CHANNEL_ID", "").strip()

# --- LAYER 1-2: ULTRA-STRICT INSTITUTIONAL FOOTPRINT ---
MIN_CASH_TURNOVER_LACS = 10000.0  # Rs. 100 Cr+ cash turnover (Ultra-liquid option chain)
MIN_DELIVERY_PCT = 45.0           # Strong institutional cash delivery %
MIN_DELIVERY_SPIKE = 1.60         # Delivery Qty >= 1.6x of 5-day average
MIN_PRICE_MOVE_PCT = 1.50         # Clear directional expansion (+/- 1.5%+)
MIN_OI_BUILDUP_PCT = 5.50         # Pure Institutional Futures OI addition (>= +5.5%)
MAX_MWPL_PCT = 70.0               # Strict Ban buffer for multi-week holding

# --- LAYER 3-9: ZERO-SIDEWAYS & TECHNICAL RISK SHIELD ---
MIN_ADX_STOCK = 22.0              # Kills sideways/chop traps
MIN_ADX_INDEX = 20.0              # Kills index sideways traps
MAX_INDIA_VIX = 22.0              # Blocks panic / IV-crush regime
MAX_HV_RATIO = 1.55               # Blocks already-spiked IV crush stocks (HV10/HV60)
MAX_HV_ABS = 55.0                 # Blocks wild/erratic high-volatility stocks (%)
EARNINGS_BLACKOUT_DAYS = 12       # Hard reject if quarterly results within 12 days

CE_RSI_MIN, CE_RSI_MAX = 54.0, 65.0
PE_RSI_MIN, PE_RSI_MAX = 35.0, 46.0
MIN_BODY_RATIO = 0.55             # Strong institutional candle body (>= 55%)
MAX_WICK_RATIO = 0.25             # Rejects rejection wicks (> 25%)
MAX_GAP_PCT = 3.5                 # Blocks gap-exhaustion / gap-fill traps
MAX_DIST_EMA20_PCT = 7.0          # Blocks over-extended late entries
MAX_5D_MOVE_PCT = 10.0            # Blocks chasing already-pumped stocks
MAX_SL_PCT = 6.5                  # Caps maximum spot stop-loss risk
WALL_BUFFER_PCT = 3.0             # Rejects stocks hitting an overhead 6M wall within 3%

# --- INDEX FII POSITIONAL STRICT THRESHOLDS ---
FII_STRONG_SHIFT_CONTRACTS = 10000
FII_EXTREME_SHORT_PCT = 20.0
FII_EXTREME_LONG_PCT = 80.0

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "*/*",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://www.nseindia.com/",
}

SESSION = requests.Session()
SESSION.headers.update(HEADERS)


# ==========================================================
# HELPERS & INDICATORS (TRADINGVIEW-EXACT)
# ==========================================================
def get_ist_now():
    ist = timezone(timedelta(hours=5, minutes=30))
    return datetime.now(ist)


def to_num(val):
    if val is None:
        return None
    s = str(val).replace(",", "").replace("%", "").strip()
    if s in ("", "-", "--", "NA", "N/A", "nan", "None"):
        return None
    try:
        return float(s)
    except ValueError:
        return None


def compute_wilder_rsi(close_series, period=14):
    """Exact TradingView Wilder's RMA RSI(14)."""
    prices = close_series.to_numpy(dtype=float)
    n = len(prices)
    rsi = np.full(n, np.nan)
    if n <= period:
        return pd.Series(rsi, index=close_series.index)

    deltas = np.diff(prices)
    gains = np.where(deltas > 0, deltas, 0.0)
    losses = np.where(deltas < 0, -deltas, 0.0)

    avg_gain = float(np.mean(gains[:period]))
    avg_loss = float(np.mean(losses[:period]))
    rsi[period] = 100.0 if avg_loss == 0 else 100.0 - (100.0 / (1.0 + avg_gain / avg_loss))

    for i in range(period + 1, n):
        avg_gain = (avg_gain * (period - 1) + float(gains[i - 1])) / period
        avg_loss = (avg_loss * (period - 1) + float(losses[i - 1])) / period
        rsi[i] = 100.0 if avg_loss == 0 else 100.0 - (100.0 / (1.0 + avg_gain / avg_loss))

    return pd.Series(rsi, index=close_series.index)


def compute_adx_and_atr(df, period=14):
    """Computes Wilder ADX(14), +DI, -DI, and ATR(14) to eliminate sideways traps."""
    high = df["High"].to_numpy(dtype=float)
    low = df["Low"].to_numpy(dtype=float)
    close = df["Close"].to_numpy(dtype=float)
    n = len(close)

    if n < period * 2 + 2:
        return None, None, None, None, None

    tr = np.zeros(n)
    plus_dm = np.zeros(n)
    minus_dm = np.zeros(n)

    for i in range(1, n):
        hl = high[i] - low[i]
        hc = abs(high[i] - close[i - 1])
        lc = abs(low[i] - close[i - 1])
        tr[i] = max(hl, hc, lc)

        up_move = high[i] - high[i - 1]
        down_move = low[i - 1] - low[i]
        plus_dm[i] = up_move if (up_move > down_move and up_move > 0) else 0.0
        minus_dm[i] = down_move if (down_move > up_move and down_move > 0) else 0.0

    atr = np.zeros(n)
    sm_plus = np.zeros(n)
    sm_minus = np.zeros(n)

    atr[period] = np.mean(tr[1 : period + 1])
    sm_plus[period] = np.mean(plus_dm[1 : period + 1])
    sm_minus[period] = np.mean(minus_dm[1 : period + 1])

    dx = np.zeros(n)
    for i in range(period, n):
        if i > period:
            atr[i] = (atr[i - 1] * (period - 1) + tr[i]) / period
            sm_plus[i] = (sm_plus[i - 1] * (period - 1) + plus_dm[i]) / period
            sm_minus[i] = (sm_minus[i - 1] * (period - 1) + minus_dm[i]) / period

        if atr[i] > 0:
            pdi = 100.0 * (sm_plus[i] / atr[i])
            mdi = 100.0 * (sm_minus[i] / atr[i])
            dx[i] = 100.0 * abs(pdi - mdi) / (pdi + mdi) if (pdi + mdi) > 0 else 0.0

    adx = np.zeros(n)
    start_adx = period * 2
    adx[start_adx] = np.mean(dx[period : start_adx + 1])
    for i in range(start_adx + 1, n):
        adx[i] = (adx[i - 1] * (period - 1) + dx[i]) / period

    pdi_now = 100.0 * (sm_plus[-1] / atr[-1]) if atr[-1] > 0 else 0.0
    mdi_now = 100.0 * (sm_minus[-1] / atr[-1]) if atr[-1] > 0 else 0.0
    return float(adx[-1]), float(adx[-2]), float(pdi_now), float(mdi_now), float(atr[-1])


def get_expiry_guidance(trade_dt):
    """Strict Theta Decay & Physical Settlement Shield (switches early on day 12+)."""
    if trade_dt.day <= 11:
        return "Current Month Expiry (Strictly exit 7 days before expiry)"
    return "Next Month Expiry (Theta Decay & Physical Delivery protected)"


def send_telegram_message(text):
    if not TELEGRAM_BOT_TOKEN:
        print("Missing TELEGRAM_BOT_TOKEN")
        return

    targets = []
    if TELEGRAM_CHAT_ID:
        targets.append(TELEGRAM_CHAT_ID)
    if TELEGRAM_CHANNEL_ID and TELEGRAM_CHANNEL_ID != TELEGRAM_CHAT_ID:
        targets.append(TELEGRAM_CHANNEL_ID)

    if not targets:
        print("Missing TELEGRAM_CHAT_ID / TELEGRAM_CHANNEL_ID")
        return

    chunks = []
    current = ""
    for line in text.split("\n"):
        if len(current) + len(line) + 1 > 3600:
            chunks.append(current)
            current = line + "\n"
        else:
            current += line + "\n"
    if current.strip():
        chunks.append(current)

    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    for chat_id in targets:
        for chunk in chunks:
            payload = {
                "chat_id": chat_id,
                "text": chunk,
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
            }
            try:
                r = SESSION.post(url, json=payload, timeout=20)
                if r.status_code == 200:
                    print(f"Telegram alert sent to {chat_id}")
                else:
                    print(f"Telegram HTML error ({chat_id}): {r.status_code} {r.text}")
                    plain = html.unescape(re.sub(r"<[^>]+>", "", chunk))
                    r2 = SESSION.post(
                        url,
                        json={"chat_id": chat_id, "text": plain, "disable_web_page_preview": True},
                        timeout=20,
                    )
                    print(f"Plain-text fallback ({chat_id}): HTTP {r2.status_code}")
                time.sleep(0.5)
            except Exception as e:
                print(f"Telegram exception ({chat_id}): {e}")


# ==========================================================
# STEP 1: NSE OFFICIAL EOD ARCHIVE FETCHERS
# ==========================================================
def fetch_url_bytes(url, timeout=25):
    try:
        r = SESSION.get(url, timeout=timeout)
        if r.status_code == 200 and len(r.content) > 200:
            return r.content
    except Exception:
        pass
    return None


def load_cash_delivery_df(dt):
    ddmmyyyy = dt.strftime("%d%m%Y")
    url = f"https://nsearchives.nseindia.com/products/content/sec_bhavdata_full_{ddmmyyyy}.csv"
    raw = fetch_url_bytes(url)
    if not raw:
        return None
    try:
        df = pd.read_csv(io.BytesIO(raw))
        df.columns = [c.strip().upper() for c in df.columns]
        if "SYMBOL" not in df.columns or "SERIES" not in df.columns:
            return None
        df["SYMBOL"] = df["SYMBOL"].astype(str).str.strip()
        df["SERIES"] = df["SERIES"].astype(str).str.strip()
        df = df[df["SERIES"] == "EQ"].copy()
        for col in ["PREV_CLOSE", "CLOSE_PRICE", "TTL_TRD_QNTY", "TURNOVER_LACS", "DELIV_QTY", "DELIV_PER"]:
            if col in df.columns:
                df[col] = df[col].apply(to_num)
        return df.dropna(subset=["CLOSE_PRICE", "PREV_CLOSE"])
    except Exception:
        return None


def load_fo_bhavcopy_df(dt):
    yyyymmdd = dt.strftime("%Y%m%d")
    udiff_url = f"https://nsearchives.nseindia.com/content/fo/BhavCopy_NSE_FO_0_0_0_{yyyymmdd}_F_0000.csv.zip"
    raw = fetch_url_bytes(udiff_url)

    if not raw:
        yyyy = dt.strftime("%Y")
        mmm = dt.strftime("%b").upper()
        ddmmmyyyy = dt.strftime("%d%b%Y").upper()
        legacy_url = f"https://nsearchives.nseindia.com/content/historical/DERIVATIVES/{yyyy}/{mmm}/fo{ddmmmyyyy}bhav.csv.zip"
        raw = fetch_url_bytes(legacy_url)

    if not raw:
        return None

    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as zf:
            csv_names = [n for n in zf.namelist() if n.lower().endswith(".csv")]
            if not csv_names:
                return None
            with zf.open(csv_names[0]) as f:
                df = pd.read_csv(f, low_memory=False)
        df.columns = [c.strip() for c in df.columns]
        return df
    except Exception:
        return None


def aggregate_stock_futures_oi(fo_df):
    if fo_df is None or fo_df.empty:
        return {}

    cols_upper = {c.upper(): c for c in fo_df.columns}
    if "FININSTRMTP" in cols_upper and "TCKRSYMB" in cols_upper:
        inst_col = cols_upper["FININSTRMTP"]
        sym_col = cols_upper["TCKRSYMB"]
        oi_col = cols_upper.get("OPNINTRST")
        chg_oi_col = cols_upper.get("CHNGINOPNINTRST")
        stf = fo_df[fo_df[inst_col].astype(str).str.strip().str.upper() == "STF"].copy()
    elif "INSTRUMENT" in cols_upper and "SYMBOL" in cols_upper:
        inst_col = cols_upper["INSTRUMENT"]
        sym_col = cols_upper["SYMBOL"]
        oi_col = cols_upper.get("OPEN_INT")
        chg_oi_col = cols_upper.get("CHG_IN_OI")
        stf = fo_df[fo_df[inst_col].astype(str).str.strip().str.upper() == "FUTSTK"].copy()
    else:
        return {}

    if stf.empty or not oi_col or not chg_oi_col:
        return {}

    stf[sym_col] = stf[sym_col].astype(str).str.strip()
    stf[oi_col] = pd.to_numeric(stf[oi_col], errors="coerce").fillna(0.0)
    stf[chg_oi_col] = pd.to_numeric(stf[chg_oi_col], errors="coerce").fillna(0.0)

    grouped = stf.groupby(sym_col, as_index=False)[[oi_col, chg_oi_col]].sum()
    result = {}
    for _, row in grouped.iterrows():
        sym = row[sym_col]
        tot_oi = float(row[oi_col])
        chg_oi = float(row[chg_oi_col])
        prev_oi = tot_oi - chg_oi
        oi_chg_pct = ((chg_oi / prev_oi) * 100.0) if prev_oi > 0 else 0.0
        result[sym] = {
            "total_oi": tot_oi,
            "chg_oi": chg_oi,
            "oi_chg_pct": round(oi_chg_pct, 2),
        }
    return result


def load_fii_participant_oi(dt):
    ddmmyyyy = dt.strftime("%d%m%Y")
    url = f"https://nsearchives.nseindia.com/content/nsccl/fao_participant_oi_{ddmmyyyy}.csv"
    raw = fetch_url_bytes(url)
    if not raw:
        return None

    try:
        text = raw.decode("utf-8", errors="ignore")
        lines = text.splitlines()
        header_idx = 0
        for idx, line in enumerate(lines[:5]):
            if "client type" in line.lower():
                header_idx = idx
                break
        df = pd.read_csv(io.StringIO("\n".join(lines[header_idx:])))
        df.columns = [c.strip() for c in df.columns]
        if "Client Type" not in df.columns:
            return None
        df["Client Type"] = df["Client Type"].astype(str).str.strip().str.upper()

        fii_rows = df[df["Client Type"] == "FII"]
        if fii_rows.empty:
            return None
        row = fii_rows.iloc[0]

        def get_col(keyword_list):
            for c in df.columns:
                cl = c.lower()
                if all(k in cl for k in keyword_list):
                    val = to_num(row[c])
                    return val if val is not None else 0.0
            return 0.0

        fut_idx_l = get_col(["future", "index", "long"])
        fut_idx_s = get_col(["future", "index", "short"])
        fut_stk_l = get_col(["future", "stock", "long"])
        fut_stk_s = get_col(["future", "stock", "short"])
        opt_ce_l = get_col(["option", "index", "call", "long"])
        opt_ce_s = get_col(["option", "index", "call", "short"])
        opt_pe_l = get_col(["option", "index", "put", "long"])
        opt_pe_s = get_col(["option", "index", "put", "short"])

        tot_idx_fut = fut_idx_l + fut_idx_s
        long_pct = (fut_idx_l / tot_idx_fut * 100.0) if tot_idx_fut > 0 else 50.0

        return {
            "date": dt,
            "fut_idx_long": int(fut_idx_l),
            "fut_idx_short": int(fut_idx_s),
            "fut_idx_net": int(fut_idx_l - fut_idx_s),
            "fut_idx_long_pct": round(long_pct, 1),
            "fut_stk_net": int(fut_stk_l - fut_stk_s),
            "opt_ce_net": int(opt_ce_l - opt_ce_s),
            "opt_pe_net": int(opt_pe_l - opt_pe_s),
        }
    except Exception:
        return None


def load_fo_ban_and_mwpl(dt):
    ddmmyyyy = dt.strftime("%d%m%Y")
    ban_set = set()
    mwpl_map = {}

    ban_url = f"https://nsearchives.nseindia.com/content/fo/fo_secban_{ddmmyyyy}.csv"
    raw_ban = fetch_url_bytes(ban_url)
    if raw_ban:
        for line in raw_ban.decode("utf-8", errors="ignore").splitlines()[1:]:
            parts = [p.strip().upper() for p in line.split(",") if p.strip()]
            if parts:
                sym = parts[-1]
                if re.match(r"^[A-Z0-9&-]+$", sym):
                    ban_set.add(sym)

    mwpl_url = f"https://nsearchives.nseindia.com/archives/nsccl/mwpl/combineoi_{ddmmyyyy}.zip"
    raw_mwpl = fetch_url_bytes(mwpl_url)
    if raw_mwpl:
        try:
            with zipfile.ZipFile(io.BytesIO(raw_mwpl)) as zf:
                csvs = [n for n in zf.namelist() if n.lower().endswith(".csv")]
                if csvs:
                    with zf.open(csvs[0]) as f:
                        mdf = pd.read_csv(f)
                    mdf.columns = [c.strip().upper() for c in mdf.columns]
                    sym_c = next((c for c in mdf.columns if "NSE SYMBOL" in c or c == "SYMBOL"), None)
                    mwpl_c = next((c for c in mdf.columns if "MWPL" in c), None)
                    oi_c = next((c for c in mdf.columns if "OPEN INTEREST" in c), None)
                    if sym_c and mwpl_c and oi_c:
                        for _, r in mdf.iterrows():
                            sym = str(r[sym_c]).strip().upper()
                            mwpl_val = to_num(r[mwpl_c])
                            oi_val = to_num(r[oi_c])
                            if sym and mwpl_val and mwpl_val > 0 and oi_val is not None:
                                mwpl_map[sym] = round((oi_val / mwpl_val) * 100.0, 1)
        except Exception:
            pass

    return ban_set, mwpl_map


def collect_latest_nse_data():
    now_ist = get_ist_now()
    latest_dt = None
    latest_fo = None
    latest_cash = None
    cash_history = []
    fii_days = []

    for days_back in range(0, 12):
        dt = now_ist - timedelta(days=days_back)
        if dt.weekday() >= 5:
            continue

        if len(fii_days) < 2:
            fii_data = load_fii_participant_oi(dt)
            if fii_data:
                fii_days.append(fii_data)

        if len(cash_history) < 6:
            cdf = load_cash_delivery_df(dt)
            if cdf is not None and not cdf.empty:
                if latest_dt is None:
                    fo_df = load_fo_bhavcopy_df(dt)
                    if fo_df is not None and not fo_df.empty:
                        latest_dt = dt
                        latest_fo = fo_df
                        latest_cash = cdf
                        cash_history.append(cdf)
                else:
                    cash_history.append(cdf)

        if latest_dt is not None and len(cash_history) >= 6 and len(fii_days) >= 2:
            break

    return latest_dt, latest_fo, latest_cash, cash_history, fii_days


# ==========================================================
# STEP 2: MARKET REGIME & INDIA VIX SHIELD
# ==========================================================
def get_market_regime():
    """Evaluates Nifty 50 Trend, ADX (Sideways Detection), and India VIX."""
    regime = {
        "nifty_cmp": None,
        "nifty_day_chg": 0.0,
        "nifty_5d_chg": 0.0,
        "nifty_trend": "UNKNOWN",
        "nifty_adx": 0.0,
        "nifty_pdi": 0.0,
        "nifty_mdi": 0.0,
        "vix": None,
        "vix_danger": False,
        "allow_ce": True,
        "allow_pe": True,
    }

    try:
        ndf = yf.Ticker("^NSEI").history(period="6mo", auto_adjust=True)
        if ndf is not None and len(ndf) >= 55:
            ndf = ndf.dropna(subset=["Open", "High", "Low", "Close"])
            close = ndf["Close"]
            cmp_n = float(close.iloc[-1])
            prev_n = float(close.iloc[-2])
            ema20 = float(close.ewm(span=20, adjust=False).mean().iloc[-1])
            sma50 = float(close.rolling(50).mean().iloc[-1])
            adx, _, pdi, mdi, _ = compute_adx_and_atr(ndf, 14)

            day_chg = ((cmp_n / prev_n) - 1.0) * 100.0
            chg_5d = ((cmp_n / float(close.iloc[-6])) - 1.0) * 100.0

            regime["nifty_cmp"] = round(cmp_n, 1)
            regime["nifty_day_chg"] = round(day_chg, 2)
            regime["nifty_5d_chg"] = round(chg_5d, 2)
            regime["nifty_adx"] = round(adx or 0.0, 1)
            regime["nifty_pdi"] = round(pdi or 0.0, 1)
            regime["nifty_mdi"] = round(mdi or 0.0, 1)

            if (adx or 0.0) < MIN_ADX_INDEX:
                regime["nifty_trend"] = "SIDEWAYS"
            elif cmp_n > ema20 and cmp_n > sma50 and (pdi or 0) > (mdi or 0):
                regime["nifty_trend"] = "BULLISH"
            elif cmp_n < ema20 and cmp_n < sma50 and (mdi or 0) > (pdi or 0):
                regime["nifty_trend"] = "BEARISH"
            else:
                regime["nifty_trend"] = "MIXED"

            # Never fight extreme index crashes/squeezes
            if regime["nifty_trend"] == "BEARISH" and day_chg <= -1.2:
                regime["allow_ce"] = False
            if regime["nifty_trend"] == "BULLISH" and day_chg >= 1.2:
                regime["allow_pe"] = False
    except Exception:
        pass

    try:
        vdf = yf.Ticker("^INDIAVIX").history(period="1mo", auto_adjust=True)
        if vdf is not None and not vdf.empty:
            vix_val = float(vdf["Close"].dropna().iloc[-1])
            regime["vix"] = round(vix_val, 2)
            if vix_val >= MAX_INDIA_VIX:
                regime["vix_danger"] = True
                regime["allow_ce"] = False
                regime["allow_pe"] = False
    except Exception:
        pass

    return regime


# ==========================================================
# STEP 3: STRICT INDEX FII POSITIONAL RADAR (NO SIDEWAYS TRAPS)
# ==========================================================
def analyze_fii_index_positional(fii_days, regime):
    if not fii_days:
        return None

    today = fii_days[0]
    prev = fii_days[1] if len(fii_days) >= 2 else today

    fut_idx_shift = today["fut_idx_net"] - prev["fut_idx_net"]
    fut_stk_shift = today["fut_stk_net"] - prev["fut_stk_net"]
    ce_shift = today["opt_ce_net"] - prev["opt_ce_net"]
    pe_shift = today["opt_pe_net"] - prev["opt_pe_net"]
    long_pct = today["fut_idx_long_pct"]
    prev_long_pct = prev["fut_idx_long_pct"]

    # Hard Risk Gates for Index Positional
    if regime["vix_danger"]:
        verdict = "🛑 NO TRADE — INDIA VIX PANIC / IV CRUSH DANGER"
        actionable = False
    elif regime["nifty_adx"] < MIN_ADX_INDEX:
        verdict = f"🛑 NO TRADE — INDEX SIDEWAYS TRAP (Nifty ADX {regime['nifty_adx']})"
        actionable = False
    elif (
        (fut_idx_shift >= FII_STRONG_SHIFT_CONTRACTS or (prev_long_pct <= FII_EXTREME_SHORT_PCT and fut_idx_shift >= 7500))
        and regime["nifty_trend"] == "BULLISH"
        and fut_stk_shift >= 0
    ):
        verdict = "🟢 HIGH-CONVICTION BULLISH POSITIONAL (CE Approved)"
        actionable = True
    elif (
        (fut_idx_shift <= -FII_STRONG_SHIFT_CONTRACTS or (prev_long_pct >= FII_EXTREME_LONG_PCT and fut_idx_shift <= -7500))
        and regime["nifty_trend"] == "BEARISH"
        and fut_stk_shift <= 0
    ):
        verdict = "🔴 HIGH-CONVICTION BEARISH POSITIONAL (PE Approved)"
        actionable = True
    else:
        verdict = "🛡️ NO TRADE — MIXED / UNCONFIRMED FII REGIME (Protect Capital)"
        actionable = False

    return {
        "date_str": today["date"].strftime("%d-%b-%Y"),
        "long_pct": long_pct,
        "prev_long_pct": prev_long_pct,
        "fut_idx_net": today["fut_idx_net"],
        "fut_idx_shift": fut_idx_shift,
        "fut_stk_net": today["fut_stk_net"],
        "fut_stk_shift": fut_stk_shift,
        "opt_ce_net": today["opt_ce_net"],
        "ce_shift": ce_shift,
        "opt_pe_net": today["opt_pe_net"],
        "pe_shift": pe_shift,
        "verdict": verdict,
        "actionable": actionable,
    }


# ==========================================================
# STEP 4: 12-LAYER ULTRA RISK-PROOF STOCK OPTION FILTER
# ==========================================================
def has_upcoming_earnings(ticker_obj, ref_date):
    """Layer 5: Hard rejects if quarterly results fall within EARNINGS_BLACKOUT_DAYS."""
    try:
        cal = ticker_obj.calendar
        dates_found = []
        if isinstance(cal, dict):
            ed = cal.get("Earnings Date")
            if isinstance(ed, (list, tuple)):
                dates_found.extend(ed)
            elif ed is not None:
                dates_found.append(ed)
        elif isinstance(cal, pd.DataFrame) and not cal.empty:
            for col in cal.columns:
                for val in cal[col].values:
                    dates_found.append(val)

        for d in dates_found:
            try:
                dt_obj = pd.Timestamp(d).date()
                diff = (dt_obj - ref_date).days
                if -1 <= diff <= EARNINGS_BLACKOUT_DAYS:
                    return True, dt_obj.strftime("%d-%b")
            except Exception:
                continue
    except Exception:
        pass
    return False, None


def evaluate_ultra_risk_shield(symbol, direction, regime, ref_date):
    """
    Applies every background risk filter strictly.
    Returns (passed_dict, None) if 100% clean, else (None, reject_reason).
    """
    try:
        tkr = yf.Ticker(f"{symbol}.NS")
        df = tkr.history(period="1y", auto_adjust=True)
        if df is None or len(df) < 205:
            return None, "Insufficient history (Needs 200 SMA)"
        df = df.dropna(subset=["Open", "High", "Low", "Close", "Volume"]).copy()
        if len(df) < 205:
            return None, "Clean history under 205 bars"
    except Exception:
        return None, "Yahoo Finance fetch failed"

    # 1. Circuit & Corporate Action Glitch Check (Zero Tolerance)
    recent_20 = df.tail(20)
    circuit_days = int(((recent_20["High"] <= recent_20["Low"] * 1.001) | (recent_20["Volume"] <= 0)).sum())
    if circuit_days > 0:
        return None, f"Circuit/Frozen candle detected ({circuit_days}/20d)"

    recent_30_ret = df["Close"].tail(30).pct_change().dropna()
    if bool((recent_30_ret < -0.40).any()):
        return None, "Split/Corporate Action price glitch"

    # 2. Earnings / Results Blackout Check (IV Crush & Gap Trap)
    earnings_near, earn_dt = has_upcoming_earnings(tkr, ref_date)
    if earnings_near:
        return None, f"Earnings Trap ({earn_dt})"

    close = df["Close"]
    latest = df.iloc[-1]
    prev = df.iloc[-2]
    o_val = float(latest["Open"])
    h_val = float(latest["High"])
    l_val = float(latest["Low"])
    c_val = float(latest["Close"])
    prev_c = float(prev["Close"])
    rng = h_val - l_val

    if rng <= 0 or prev_c <= 0:
        return None, "Invalid candle range"

    # 3. Gap Exhaustion Check
    gap_pct = abs((o_val - prev_c) / prev_c) * 100.0
    if gap_pct > MAX_GAP_PCT:
        return None, f"Gap Exhaustion ({gap_pct:.1f}%)"

    # 4. Realized Volatility / IV Crush Proxy Check
    log_ret = np.log(close / close.shift(1)).dropna()
    hv10 = float(log_ret.tail(10).std() * np.sqrt(252) * 100.0)
    hv60 = float(log_ret.tail(60).std() * np.sqrt(252) * 100.0)
    if hv10 > MAX_HV_ABS:
        return None, f"Wild Volatility (HV10 {hv10:.0f}%)"
    if hv60 > 0 and (hv10 / hv60) > MAX_HV_RATIO:
        return None, f"IV Spike / Crush Risk (HV10/HV60 {hv10 / hv60:.2f}x)"

    # 5. ADX(14) Sideways / Chop Trap Filter
    adx_now, adx_prev, pdi, mdi, atr = compute_adx_and_atr(df, 14)
    if adx_now is None or adx_now < MIN_ADX_STOCK:
        return None, f"Sideways Trap (ADX {round(adx_now or 0, 1)})"
    if adx_now < adx_prev - 0.5:
        return None, f"Weakening Trend (ADX falling {adx_prev:.1f}->{adx_now:.1f})"

    if direction == "CE" and pdi <= mdi:
        return None, "DI Bearish Conflict (+DI below -DI)"
    if direction == "PE" and mdi <= pdi:
        return None, "DI Bullish Conflict (-DI below +DI)"

    # 6. Multi-Timeframe Alignment (Daily 20/50/200 + Weekly 10 EMA)
    ema20 = float(close.ewm(span=20, adjust=False).mean().iloc[-1])
    sma50 = float(close.rolling(50).mean().iloc[-1])
    sma200 = float(close.rolling(200).mean().iloc[-1])

    weekly_close = close.resample("W-FRI").last().dropna()
    if len(weekly_close) < 12:
        return None, "Insufficient weekly data"
    w_ema10 = float(weekly_close.ewm(span=10, adjust=False).mean().iloc[-1])

    # 7. RSI Sweet Spot + Over-Extension + Relative Strength vs Nifty
    rsi_val = float(compute_wilder_rsi(close, 14).iloc[-1])
    chg_5d = ((c_val / float(close.iloc[-6])) - 1.0) * 100.0
    dist_ema20 = abs((c_val - ema20) / ema20) * 100.0

    if abs(chg_5d) > MAX_5D_MOVE_PCT:
        return None, f"Over-Extended 5D ({chg_5d:+.1f}%)"
    if dist_ema20 > MAX_DIST_EMA20_PCT:
        return None, f"Too Far from 20EMA ({dist_ema20:.1f}%)"

    # 8. Strong Institutional Candle Body, Low Wick & 15-Day Breakout/Breakdown
    body_ratio = abs(c_val - o_val) / rng
    prior_15_high = float(df["High"].iloc[-16:-1].max())
    prior_15_low = float(df["Low"].iloc[-16:-1].min())
    high_6m = float(df["High"].iloc[-126:-1].max())
    low_6m = float(df["Low"].iloc[-126:-1].min())

    if direction == "CE":
        if not regime["allow_ce"]:
            return None, "Blocked by Bearish Nifty/VIX Regime"
        if chg_5d <= regime["nifty_5d_chg"]:
            return None, "Underperforming Nifty 50 (Weak RS)"
        if not (c_val > ema20 and ema20 > sma50 and c_val > sma200 and c_val > w_ema10):
            return None, "Not in Full Bullish Alignment (Daily+Weekly)"
        if not (CE_RSI_MIN <= rsi_val <= CE_RSI_MAX):
            return None, f"RSI Outside Safe Zone ({rsi_val:.1f})"
        upper_wick = (h_val - c_val) / rng
        if c_val <= o_val or body_ratio < MIN_BODY_RATIO or upper_wick > MAX_WICK_RATIO:
            return None, f"Weak Candle/Upper Wick (Body {body_ratio*100:.0f}%, Wick {upper_wick*100:.0f}%)"
        if c_val <= prior_15_high:
            return None, "No 15-Day Breakout (Inside Range)"

        # Overhead 6M Resistance Wall Check (Reject if resistance sits 0.2% to 3.0% above)
        dist_wall = ((high_6m - c_val) / c_val) * 100.0
        if 0.2 <= dist_wall <= WALL_BUFFER_PCT:
            return None, f"Overhead 6M Resistance Wall (+{dist_wall:.1f}%)"

        swing_sl = max(float(df["Low"].tail(5).min()), c_val - 1.8 * atr)
        sl_pct = ((c_val - swing_sl) / c_val) * 100.0
    else:
        if not regime["allow_pe"]:
            return None, "Blocked by Bullish Nifty/VIX Regime"
        if chg_5d >= regime["nifty_5d_chg"]:
            return None, "Outperforming Nifty 50 (Weak Short RS)"
        if not (c_val < ema20 and ema20 < sma50 and c_val < sma200 and c_val < w_ema10):
            return None, "Not in Full Bearish Alignment (Daily+Weekly)"
        if not (PE_RSI_MIN <= rsi_val <= PE_RSI_MAX):
            return None, f"RSI Outside Safe Zone ({rsi_val:.1f})"
        lower_wick = (c_val - l_val) / rng
        if c_val >= o_val or body_ratio < MIN_BODY_RATIO or lower_wick > MAX_WICK_RATIO:
            return None, f"Weak Candle/Lower Wick (Body {body_ratio*100:.0f}%, Wick {lower_wick*100:.0f}%)"
        if c_val >= prior_15_low:
            return None, "No 15-Day Breakdown (Inside Range)"

        # Below 6M Support Floor Check (Reject if support sits 0.2% to 3.0% below)
        dist_wall = ((c_val - low_6m) / c_val) * 100.0
        if 0.2 <= dist_wall <= WALL_BUFFER_PCT:
            return None, f"Major 6M Support Floor Below (-{dist_wall:.1f}%)"

        swing_sl = min(float(df["High"].tail(5).max()), c_val + 1.8 * atr)
        sl_pct = ((swing_sl - c_val) / c_val) * 100.0

    # 9. Stop-Loss Cap Check
    if sl_pct <= 0.5 or sl_pct > MAX_SL_PCT:
        return None, f"Stop-Loss Too Wide ({sl_pct:.1f}%)"

    return {
        "rsi": round(rsi_val, 1),
        "adx": round(adx_now, 1),
        "ema20": round(ema20, 1),
        "sma50": round(sma50, 1),
        "chg_5d": round(chg_5d, 1),
        "body_pct": int(round(body_ratio * 100.0)),
        "hv10": round(hv10, 1),
        "sl_spot": round(swing_sl, 1),
        "sl_pct": round(sl_pct, 1),
    }, None


# ==========================================================
# STEP 5: SCAN ALL F&O STOCKS WITH ZERO COMPROMISE
# ==========================================================
def scan_stock_options(latest_dt, fo_oi_map, latest_cash, prev_cash_list, ban_set, mwpl_map, regime):
    avg_deliv_map = {}
    if prev_cash_list:
        hist_df = pd.concat(prev_cash_list, ignore_index=True)
        hist_df = hist_df.dropna(subset=["DELIV_QTY"])
        avg_deliv_map = hist_df.groupby("SYMBOL")["DELIV_QTY"].mean().to_dict()

    ce_list = []
    pe_list = []
    stats = {
        "fo_total": len(fo_oi_map),
        "ban_blocked": 0,
        "oi_deliv_passed": 0,
        "shield_rejected": 0,
    }

    if regime["vix_danger"]:
        print("INDIA VIX DANGER ACTIVE: Blocking all stock option alerts to prevent IV Crush.")
        return ce_list, pe_list, stats

    cash_indexed = latest_cash.set_index("SYMBOL")
    ref_date = latest_dt.date() if isinstance(latest_dt, datetime) else date.today()

    for sym, oi_info in fo_oi_map.items():
        if sym not in cash_indexed.index:
            continue

        # Strict F&O Ban & 70% MWPL Guard
        mwpl_pct = mwpl_map.get(sym, 0.0)
        if sym in ban_set or mwpl_pct >= MAX_MWPL_PCT:
            stats["ban_blocked"] += 1
            continue

        row = cash_indexed.loc[sym]
        if isinstance(row, pd.DataFrame):
            row = row.iloc[0]

        cmp_val = row.get("CLOSE_PRICE")
        prev_cls = row.get("PREV_CLOSE")
        turnover_lacs = row.get("TURNOVER_LACS") or 0.0
        deliv_qty = row.get("DELIV_QTY") or 0.0
        deliv_pct = row.get("DELIV_PER") or 0.0

        if not cmp_val or not prev_cls or prev_cls <= 0:
            continue
        if turnover_lacs < MIN_CASH_TURNOVER_LACS:
            continue

        price_chg_pct = ((cmp_val - prev_cls) / prev_cls) * 100.0
        oi_chg_pct = oi_info["oi_chg_pct"]
        avg_deliv = avg_deliv_map.get(sym, 0.0)
        deliv_spike = (deliv_qty / avg_deliv) if avg_deliv > 0 else 1.0

        if deliv_pct < MIN_DELIVERY_PCT or deliv_spike < MIN_DELIVERY_SPIKE:
            continue
        if oi_chg_pct < MIN_OI_BUILDUP_PCT:
            continue

        if price_chg_pct >= MIN_PRICE_MOVE_PCT:
            direction = "CE"
        elif price_chg_pct <= -MIN_PRICE_MOVE_PCT:
            direction = "PE"
        else:
            continue

        stats["oi_deliv_passed"] += 1
        print(
            f"   -> Deep-Shield Check {sym} ({direction}): Price {price_chg_pct:+.1f}% | "
            f"OI {oi_chg_pct:+.1f}% | Deliv {deliv_pct:.1f}% ({deliv_spike:.2f}x)"
        )

        tech, reject_reason = evaluate_ultra_risk_shield(sym, direction, regime, ref_date)
        time.sleep(0.35)

        if reject_reason:
            stats["shield_rejected"] += 1
            print(f"      REJECTED {sym}: {reject_reason}")
            continue

        print(f"      APPROVED {sym} ({direction}) — 12/12 Risk Shields Passed!")
        item = {
            "symbol": sym,
            "direction": direction,
            "cmp": round(float(cmp_val), 2),
            "price_chg": round(price_chg_pct, 2),
            "oi_chg": oi_chg_pct,
            "deliv_pct": round(float(deliv_pct), 1),
            "deliv_spike": round(deliv_spike, 2),
            "turnover_cr": round(float(turnover_lacs) / 100.0, 0),
            "mwpl_pct": mwpl_pct,
            **tech,
        }
        if direction == "CE":
            ce_list.append(item)
        else:
            pe_list.append(item)

    sort_fn = lambda x: (x["oi_chg"], x["deliv_spike"], x["adx"])
    ce_list.sort(key=sort_fn, reverse=True)
    pe_list.sort(key=sort_fn, reverse=True)
    return ce_list, pe_list, stats


# ==========================================================
# STEP 6: FORMAT TELEGRAM ALERT (100% HTML SAFE)
# ==========================================================
def format_soifp_message(latest_dt, regime, fii_report, ce_list, pe_list, stats):
    now_str = get_ist_now().strftime("%d-%b-%Y %I:%M %p IST")
    data_dt_str = latest_dt.strftime("%d-%b-%Y") if latest_dt else "N/A"
    expiry_rule = get_expiry_guidance(latest_dt) if latest_dt else "Next Month Expiry"
    vix_str = f"{regime['vix']}" if regime["vix"] is not None else "N/A"
    nifty_str = f"{regime['nifty_cmp']} ({regime['nifty_day_chg']:+.2f}%)" if regime["nifty_cmp"] else "N/A"

    lines = [
        "🛡️ <b>SOIFP — ULTRA RISK-PROOF SCANNER (12-Layer Shield)</b>",
        f"🕒 <i>{now_str} (NSE Data: {data_dt_str})</i>",
        f"🌐 Nifty: <b>{nifty_str}</b> | ADX: <b>{regime['nifty_adx']}</b> ({regime['nifty_trend']}) | VIX: <b>{vix_str}</b>",
        "━━━━━━━━━━━━━━━━━━━━",
    ]

    # Section 1: Index FII Positional Radar
    lines.append("\n<b>1️⃣ INDEX FII POSITIONAL RADAR (Nifty / Sensex
