import json
import os
import time
from datetime import date, datetime, timedelta, timezone
from urllib.parse import quote

import pandas as pd
import requests

# ================= CONFIG =================
IND_ACCESS_TOKEN = os.environ.get("IND_ACCESS_TOKEN", "").strip()
TG_BOT_TOKEN     = os.environ.get("TG_BOT_TOKEN", "").strip() or os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
TG_CHAT_ID       = os.environ.get("TG_CHAT_ID", "").strip() or os.environ.get("TELEGRAM_CHAT_ID", "").strip()

# --- FCR Filters ---
MIN_BODY_RATIO          = 0.60   # FCR breakout candle body >= 60%
FCR_MIN_VOL_RATIO       = 1.50   # FCR breakout volume >= 1.5x median vol
ALLOW_PULLBACK_ALERT    = True   # False = first late breakout locks that side
REQUIRE_NIFTY_ALIGNMENT = True   # SENSEX CE/PE requires NIFTY alignment
VERIFY_SENSEX_SPOT_ORB  = True   # Verify SENSEX Spot (^BSESN) also broke 30m Spot ORB
STRICT_SPOT_VERIFY      = True   # True = skip SENSEX FCR if Spot feed fails

# --- Institutional VWAP + PDH/PDL Liquidity Sweep Setup ---
ENABLE_INSTI_SETUP       = True
ENABLE_PDHL_SWEEP        = True
INSTI_WINDOWS            = (("09:45", "11:15"), ("13:15", "14:45"))  # Skip 11:15-13:15 lunch chop
INSTI_MIN_BODY_RATIO     = 0.55  # Confirmation candle body >= 55%
INSTI_MIN_VOL_RATIO      = 1.50  # Institutional RVOL >= 1.5x median vol
INSTI_MAX_ALERTS_PER_DAY = 2     # Max institutional alerts per index/day
INSTI_COOLDOWN_MINS      = 30    # Gap between institutional alerts
INSTI_RR_MULTIPLE        = 2.0   # 1:2 Risk-Reward target

ORB_SLOTS  = {"09:15", "09:20", "09:25", "09:30", "09:35", "09:40"}
IST        = timezone(timedelta(hours=5, minutes=30))
STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fcr_state.json")
IS_GITHUB  = os.environ.get("GITHUB_ACTIONS") == "true"

BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)
# ==========================================


def get_indices(today):
    # NIFTY 50 first so NIFTY alignment context is ready before evaluating SENSEX
    sensex_code = "BFO_1145756" if today <= date(2026, 12, 31) else "BFO_1172959"
    return {
        "NIFTY 50": {
            "code": "NFO_54749",
            "buffer": 5.0,
            "max_dist": 40.0,         # Tight max distance past 30m ORB
            "max_gap_from_orb": 25.0, # Fresh breakout proximity check
            "min_abs_vol": 15000.0,   # Liquidity floor per 5m candle
            "vwap_tol": 10.0,         # Insti VWAP pullback touch tolerance
            "max_vwap_dist": 45.0,    # Insti max chase distance from VWAP / PDH-PDL
            "sl_buf": 4.0,
            "insti_max_risk": 45.0,
            "strike_step": 50,
            "otm_offset": 100,
            "spot_symbol": None,
        },
        "SENSEX": {
            "code": sensex_code,
            "buffer": 15.0,
            "max_dist": 100.0,        # Tightened from 200 -> 100 pts
            "max_gap_from_orb": 60.0, # Fresh breakout proximity check
            "min_abs_vol": 150.0,     # Filter out dead thin-volume ticks
            "vwap_tol": 35.0,         # Insti VWAP pullback touch tolerance
            "max_vwap_dist": 130.0,   # Insti max chase distance from VWAP / PDH-PDL
            "sl_buf": 12.0,
            "insti_max_risk": 130.0,
            "strike_step": 100,
            "otm_offset": 200,
            "spot_symbol": "^BSESN",
        },
    }


def default_state(today):
    return {
        "date": today.isoformat(),
        "alerted":      {"NIFTY 50": {"CE": False, "PE": False},  "SENSEX": {"CE": False, "PE": False}},
        "locked":       {"NIFTY 50": {"CE": False, "PE": False},  "SENSEX": {"CE": False, "PE": False}},
        "pdhl_alerted": {"NIFTY 50": {"PDH": False, "PDL": False}, "SENSEX": {"PDH": False, "PDL": False}},
        "insti_count":          {"NIFTY 50": 0, "SENSEX": 0},
        "insti_last_ts":        {"NIFTY 50": 0, "SENSEX": 0},
        "insti_last_candle_ts": {"NIFTY 50": 0, "SENSEX": 0},
    }


def load_state(today):
    today_str = today.isoformat()
    st = default_state(today)
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            if data.get("date") == today_str:
                for name in ("NIFTY 50", "SENSEX"):
                    for side in ("CE", "PE"):
                        st["alerted"][name][side] = bool(data.get("alerted", {}).get(name, {}).get(side, False))
                        st["locked"][name][side]  = bool(data.get("locked", {}).get(name, {}).get(side, False))
                    for lvl in ("PDH", "PDL"):
                        st["pdhl_alerted"][name][lvl] = bool(data.get("pdhl_alerted", {}).get(name, {}).get(lvl, False))
                    st["insti_count"][name]          = int(data.get("insti_count", {}).get(name, 0))
                    st["insti_last_ts"][name]        = int(data.get("insti_last_ts", {}).get(name, 0))
                    st["insti_last_candle_ts"][name] = int(data.get("insti_last_candle_ts", {}).get(name, 0))
        except (json.JSONDecodeError, OSError, TypeError, ValueError) as e:
            print("State load warning:", e)
    return st


def save_state():
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(state, f, indent=2)
    except OSError as e:
        print("State save warning:", e)


state = load_state(datetime.now(IST).date())
orb_printed = {"NIFTY 50": False, "SENSEX": False}
pdhl_cache  = {}


def reset_if_new_day(today):
    global state, orb_printed, pdhl_cache
    if state.get("date") != today.isoformat():
        state = default_state(today)
        orb_printed = {"NIFTY 50": False, "SENSEX": False}
        pdhl_cache  = {}
        save_state()


def send_telegram(msg):
    if not TG_BOT_TOKEN or not TG_CHAT_ID:
        print("Telegram Error: TG_BOT_TOKEN or TG_CHAT_ID is missing!")
        return False
    url = f"https://api.telegram.org/bot{TG_BOT_TOKEN}/sendMessage"
    try:
        r = requests.post(
            url,
            json={"chat_id": TG_CHAT_ID, "text": msg, "parse_mode": "HTML"},
            timeout=10,
        )
        if not r.ok:
            print(f"Telegram Error ({r.status_code}):", r.text)
            return False
        return True
    except Exception as e:
        print("Telegram Error:", e)
        return False
# --- PART 1 END ---


def print_orb_candles(name, code, first_30m, orb_high, orb_low, pdhl=None):
    print(f"\n--- {name} ({code}) ORB ({len(first_30m)}/6) ---")
    for _, row in first_30m.iterrows():
        t = row["dt"].strftime("%H:%M")
        print(f"{t} | O={row['open']:.2f} H={row['high']:.2f}")
        print(f"        L={row['low']:.2f} C={row['close']:.2f} V={int(row['volume'])}")
    pd_txt = ""
    if pdhl:
        pd_txt = f" | PDH={pdhl['pdh']:.2f} PDL={pdhl['pdl']:.2f} ({pdhl['date']})"
    print(f"ORB H={orb_high:.2f} | L={orb_low:.2f} | R={orb_high - orb_low:.2f}{pd_txt}\n")


def fetch_5m_candles_range(scrip_code, start_dt, end_dt, target_date, quiet=False):
    if not IND_ACCESS_TOKEN:
        if not quiet:
            print(f"API Auth Error for {scrip_code}: IND_ACCESS_TOKEN is missing!")
        return None, False
    url = "https://api.indstocks.com/market/historical/5minute"
    headers = {
        "Authorization": IND_ACCESS_TOKEN,
        "User-Agent": BROWSER_UA,
        "Accept": "application/json",
    }
    params = {
        "scrip-codes": scrip_code,
        "start_time": int(start_dt.timestamp() * 1000),
        "end_time": int(end_dt.timestamp() * 1000),
    }
    try:
        r = requests.get(url, headers=headers, params=params, timeout=10)
    except Exception as e:
        if not quiet:
            print(f"API Network Error ({scrip_code}):", e)
        return None, False

    if r.status_code in (401, 403):
        if not quiet:
            srv = r.headers.get("server", "unknown")
            print(f"API Error ({r.status_code}) for {scrip_code} [Server: {srv}]: {r.text[:300]}")
        return None, False
    if not r.ok:
        if not quiet:
            print(f"API HTTP Error ({r.status_code}) for {scrip_code}")
        return None, False

    res = r.json()
    data = res.get("data") or {}
    inst_data = data.get(scrip_code) if isinstance(data, dict) else None
    candles = inst_data.get("candles", []) if isinstance(inst_data, dict) else []
    if not candles:
        if not quiet:
            print(f"API Response ({scrip_code}):", res)
        return None, True

    df = pd.DataFrame(candles).rename(columns={
        "ts": "time", "o": "open", "h": "high",
        "l": "low", "c": "close", "v": "volume",
    })
    for col in ["open", "high", "low", "close"]:
        df[col] = df[col].astype(float)
    df["volume"] = df["volume"].fillna(0).astype(float) if "volume" in df.columns else 0.0
    df["time"] = df["time"].astype(int)
    df["dt"] = pd.to_datetime(df["time"], unit="s", utc=True).dt.tz_convert(IST)
    df = df[df["dt"].dt.date == target_date]
    df = df.sort_values("time").drop_duplicates(subset=["time"], keep="last").reset_index(drop=True)
    return (df if not df.empty else None), True


def fetch_5m_candles(scrip_code, now):
    start_dt = now.replace(hour=9, minute=15, second=0, microsecond=0)
    df, _ = fetch_5m_candles_range(scrip_code, start_dt, now, now.date(), quiet=False)
    return df


def get_prev_day_hl(name, scrip_code, now):
    if not ENABLE_PDHL_SWEEP:
        return None
    cache_key = (now.date().isoformat(), name, scrip_code)
    if cache_key in pdhl_cache:
        return pdhl_cache[cache_key]

    had_error = False
    for d_back in range(1, 8):
        prev_d = now.date() - timedelta(days=d_back)
        if prev_d.weekday() >= 5:
            continue
        start_dt = datetime(prev_d.year, prev_d.month, prev_d.day, 9, 15, tzinfo=IST)
        end_dt   = datetime(prev_d.year, prev_d.month, prev_d.day, 15, 35, tzinfo=IST)
        df_prev, ok = fetch_5m_candles_range(scrip_code, start_dt, end_dt, prev_d, quiet=True)
        if not ok:
            had_error = True
            break
        if df_prev is not None and not df_prev.empty:
            result = {
                "date": prev_d.isoformat(),
                "pdh":  float(df_prev["high"].max()),
                "pdl":  float(df_prev["low"].min()),
            }
            pdhl_cache[cache_key] = result
            return result

    if not had_error:
        pdhl_cache[cache_key] = None
    return None


def fetch_yahoo_5m_spot(symbol, now):
    if not symbol:
        return None
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{quote(symbol, safe='')}"
    headers = {"User-Agent": BROWSER_UA, "Accept": "application/json"}
    params = {"interval": "5m", "range": "1d"}
    try:
        r = requests.get(url, headers=headers, params=params, timeout=10)
        if not r.ok:
            print(f"Spot Feed Warning ({symbol}, HTTP {r.status_code})")
            return None
        res = r.json()
        results = (res.get("chart") or {}).get("result") or []
        if not results:
            return None
        res0 = results[0]
        timestamps = res0.get("timestamp") or []
        quotes = ((res0.get("indicators") or {}).get("quote") or [{}])[0]
        opens  = quotes.get("open") or []
        highs  = quotes.get("high") or []
        lows   = quotes.get("low") or []
        closes = quotes.get("close") or []
        rows = []
        for ts, o, h, l, c in zip(timestamps, opens, highs, lows, closes):
            if None in (ts, o, h, l, c):
                continue
            rows.append({
                "time": int(ts),
                "open": float(o),
                "high": float(h),
                "low": float(l),
                "close": float(c),
            })
        if not rows:
            return None
        df = pd.DataFrame(rows)
        df["dt"] = pd.to_datetime(df["time"], unit="s", utc=True).dt.tz_convert(IST)
        df = df[df["dt"].dt.date == now.date()]
        df = df.sort_values("time").drop_duplicates(subset=["time"], keep="last").reset_index(drop=True)
        return df if not df.empty else None
    except Exception as e:
        print(f"Spot Feed Warning ({symbol}):", e)
        return None


def get_spot_orb_context(symbol, now, fut_c0_ts):
    df_spot = fetch_yahoo_5m_spot(symbol, now)
    if df_spot is None:
        return {"ok": False, "reason": "Spot feed unavailable"}
    now_ts = int(now.timestamp())
    df_done = df_spot[df_spot["time"] + 300 <= now_ts].reset_index(drop=True)
    if df_done.empty:
        return {"ok": False, "reason": "No completed spot 5m bar"}
    orb_spot = df_done[df_done["dt"].dt.strftime("%H:%M").isin(ORB_SLOTS)]
    if orb_spot.empty:
        return {"ok": False, "reason": "Spot ORB missing"}
    sc0 = df_done.iloc[-1]
    if abs(int(sc0["time"]) - int(fut_c0_ts)) > 600:
        return {"ok": False, "reason": f"Spot feed delayed ({sc0['dt'].strftime('%H:%M')})"}
    return {
        "ok": True,
        "orb_high": float(orb_spot["high"].max()),
        "orb_low":  float(orb_spot["low"].min()),
        "open":     float(sc0["open"]),
        "high":     float(sc0["high"]),
        "low":      float(sc0["low"]),
        "close":    float(sc0["close"]),
        "time":     sc0["dt"].strftime("%H:%M"),
    }


def compute_indicators(df):
    out = df.copy()
    tp = (out["high"] + out["low"] + out["close"]) / 3.0
    cum_vol = out["volume"].cumsum()
    cum_pv  = (tp * out["volume"]).cumsum()
    out["vwap"] = cum_pv / cum_vol.where(cum_vol > 0)
    out["vwap"] = out["vwap"].fillna(tp)
    out["ema9"]  = out["close"].ewm(span=9, adjust=False).mean()
    out["ema20"] = out["close"].ewm(span=20, adjust=False).mean()
    return out


def get_vol_baseline(df_done):
    if len(df_done) < 2:
        return 0.0
    prev = df_done.iloc[:-1]
    prev_no_open = prev[prev["dt"].dt.strftime("%H:%M") != "09:15"]
    sample = prev_no_open.tail(10) if len(prev_no_open) >= 3 else prev.tail(10)
    return float(sample["volume"].median()) if not sample.empty else 0.0


def suggest_otm_strike(price, side, step, offset):
    atm = round(price / step) * step
    return int(atm + offset) if side == "CE" else int(atm - offset)


def get_insti_window_label(hhmm):
    if INSTI_WINDOWS[0][0] <= hhmm <= INSTI_WINDOWS[0][1]:
        return "Morning Insti Drive"
    if INSTI_WINDOWS[1][0] <= hhmm <= INSTI_WINDOWS[1][1]:
        return "Afternoon EU/Insti Window"
    return ""
# --- PART 2 END ---


def evaluate_fcr(name, info, df_done, first_30m, orb_high, orb_low, nifty_ctx, spot_ctx, now):
    c0 = df_done.iloc[-1]
    c_time = c0["dt"].strftime("%H:%M")
    if c_time < "09:45":
        return

    c_open  = float(c0["open"])
    c_high  = float(c0["high"])
    c_low   = float(c0["low"])
    c_close = float(c0["close"])
    c_vol   = float(c0["volume"])
    c_vwap  = float(c0["vwap"])

    candle_range = c_high - c_low
    body_ratio   = abs(c_close - c_open) / candle_range if candle_range > 0 else 0.0
    candle_color = "GREEN" if c_close > c_open else ("RED" if c_close < c_open else "DOJI")
    body_pct     = f"{body_ratio * 100:.1f}%"

    base_vol  = get_vol_baseline(df_done)
    vol_ratio = (c_vol / base_vol) if base_vol > 0 else 0.0
    vol_ok    = (c_vol >= info["min_abs_vol"]) and (base_vol <= 0 or c_vol >= FCR_MIN_VOL_RATIO * base_vol)
    vol_txt   = f"{int(c_vol)} ({vol_ratio:.2f}x med)" if base_vol > 0 else f"{int(c_vol)}"

    buf      = info["buffer"]
    max_dist = info["max_dist"]
    max_gap  = info["max_gap_from_orb"]
    ce_dist  = c_close - orb_high
    pe_dist  = orb_low - c_close

    alerted_side = state["alerted"][name]
    locked_side  = state["locked"][name]

    newly_locked_ce = (not ALLOW_PULLBACK_ALERT) and (ce_dist > max_dist) and (not alerted_side["CE"]) and (not locked_side["CE"])
    newly_locked_pe = (not ALLOW_PULLBACK_ALERT) and (pe_dist > max_dist) and (not alerted_side["PE"]) and (not locked_side["PE"])

    nifty_ce_ok = True
    nifty_pe_ok = True
    if name == "SENSEX" and REQUIRE_NIFTY_ALIGNMENT and nifty_ctx is not None:
        nifty_ce_ok = nifty_ctx["bullish"]
        nifty_pe_ok = nifty_ctx["bearish"]

    spot_ce_ok = True
    spot_pe_ok = True
    spot_note  = ""
    if name == "SENSEX" and VERIFY_SENSEX_SPOT_ORB:
        if spot_ctx and spot_ctx.get("ok"):
            spot_ce_ok = spot_ctx["close"] > spot_ctx["orb_high"]
            spot_pe_ok = spot_ctx["close"] < spot_ctx["orb_low"]
            spot_note = (
                f"Spot({spot_ctx['time']}): {spot_ctx['close']:.1f} "
                f"| SpotORB H={spot_ctx['orb_high']:.1f} L={spot_ctx['orb_low']:.1f}"
            )
        else:
            reason = (spot_ctx or {}).get("reason", "Spot unavailable")
            spot_note = f"Spot: {reason}"
            if STRICT_SPOT_VERIFY:
                spot_ce_ok = False
                spot_pe_ok = False

    ce_signal = False
    pe_signal = False
    status = " | INSIDE ORB"

    if ce_dist > 0:
        if alerted_side["CE"]:
            status = " | CE DONE"
        elif locked_side["CE"]:
            status = " | CE LOCKED"
        elif ce_dist > max_dist:
            tag = ", now locked" if newly_locked_ce else ""
            status = f" | CE SKIP (Late +{ce_dist:.1f} > {max_dist:.0f}{tag})"
        elif ce_dist <= buf:
            status = f" | CE SKIP (Buffer +{ce_dist:.1f} <= {buf:.0f})"
        elif c_low > orb_high + max_gap:
            status = f" | CE SKIP (Not fresh: Low +{c_low - orb_high:.1f} > {max_gap:.0f})"
        elif c_close <= c_open:
            status = f" | CE SKIP ({candle_color} candle)"
        elif body_ratio < MIN_BODY_RATIO:
            status = f" | CE SKIP (Weak body {body_pct})"
        elif c_close <= c_vwap:
            status = f" | CE SKIP (Below VWAP {c_vwap:.1f})"
        elif not vol_ok:
            status = f" | CE SKIP (Low vol {vol_txt})"
        elif not nifty_ce_ok:
            status = f" | CE SKIP (NIFTY mismatch: {nifty_ctx['label']})"
        elif not spot_ce_ok:
            status = f" | CE SKIP (Spot ORB not broken | {spot_note})"
        else:
            ce_signal = True
            status = " | CE SIGNAL!"
    elif pe_dist > 0:
        if alerted_side["PE"]:
            status = " | PE DONE"
        elif locked_side["PE"]:
            status = " | PE LOCKED"
        elif pe_dist > max_dist:
            tag = ", now locked" if newly_locked_pe else ""
            status = f" | PE SKIP (Late -{pe_dist:.1f} > {max_dist:.0f}{tag})"
        elif pe_dist <= buf:
            status = f" | PE SKIP (Buffer -{pe_dist:.1f} <= {buf:.0f})"
        elif c_high < orb_low - max_gap:
            status = f" | PE SKIP (Not fresh: High -{orb_low - c_high:.1f} > {max_gap:.0f})"
        elif c_close >= c_open:
            status = f" | PE SKIP ({candle_color} candle)"
        elif body_ratio < MIN_BODY_RATIO:
            status = f" | PE SKIP (Weak body {body_pct})"
        elif c_close >= c_vwap:
            status = f" | PE SKIP (Above VWAP {c_vwap:.1f})"
        elif not vol_ok:
            status = f" | PE SKIP (Low vol {vol_txt})"
        elif not nifty_pe_ok:
            status = f" | PE SKIP (NIFTY mismatch: {nifty_ctx['label']})"
        elif not spot_pe_ok:
            status = f" | PE SKIP (Spot ORB not broken | {spot_note})"
        else:
            pe_signal = True
            status = " | PE SIGNAL!"

    print(
        f"[{c_time}] FCR {name}: Close={c_close:.2f} [{candle_color}] VWAP={c_vwap:.2f} "
        f"| ORB({len(first_30m)}/6) H={orb_high:.2f} L={orb_low:.2f} | Vol={vol_txt} | Body={body_pct}{status}"
    )

    if newly_locked_ce:
        locked_side["CE"] = True
        save_state()
    if newly_locked_pe:
        locked_side["PE"] = True
        save_state()

    if ce_signal:
        strike_ref = suggest_otm_strike(c_close, "CE", info["strike_step"], info["otm_offset"])
        extra = ""
        if name == "SENSEX":
            if nifty_ctx:
                extra += f"\nNIFTY Align: <b>{nifty_ctx['label']}</b>"
            if spot_note:
                extra += f"\n{spot_note}"
        msg = (
            f"🟢 <b>FCR STRONG BREAKOUT - {name} FUT (CE)</b>\n"
            f"Contract: <code>{info['code']}</code> | Candle: {c_time}\n"
            f"5m Close: <b>{c_close:.2f}</b> (Body: {body_pct} | Vol: {vol_txt})\n"
            f"30m High: <b>{orb_high:.2f}</b> (+{ce_dist:.2f} / Max {max_dist:.0f}) | VWAP: {c_vwap:.2f}"
            f"{extra}\n"
            f"Tight SL (Candle Low): <b>{c_low:.2f}</b>\n"
            f"Entry: Next candle breaks <b>{c_high:.2f}</b> | Ref: {strike_ref} CE"
        )
        if send_telegram(msg):
            alerted_side["CE"] = True
            save_state()
            print(f"{name} FCR Strong CE Alert Sent!")

    elif pe_signal:
        strike_ref = suggest_otm_strike(c_close, "PE", info["strike_step"], info["otm_offset"])
        extra = ""
        if name == "SENSEX":
            if nifty_ctx:
                extra += f"\nNIFTY Align: <b>{nifty_ctx['label']}</b>"
            if spot_note:
                extra += f"\n{spot_note}"
        msg = (
            f"🔴 <b>FCR STRONG BREAKDOWN - {name} FUT (PE)</b>\n"
            f"Contract: <code>{info['code']}</code> | Candle: {c_time}\n"
            f"5m Close: <b>{c_close:.2f}</b> (Body: {body_pct} | Vol: {vol_txt})\n"
            f"30m Low: <b>{orb_low:.2f}</b> (-{pe_dist:.2f} / Max {max_dist:.0f}) | VWAP: {c_vwap:.2f}"
            f"{extra}\n"
            f"Tight SL (Candle High): <b>{c_high:.2f}</b>\n"
            f"Entry: Next candle breaks <b>{c_low:.2f}</b> | Ref: {strike_ref} PE"
        )
        if send_telegram(msg):
            alerted_side["PE"] = True
            save_state()
            print(f"{name} FCR Strong PE Alert Sent!")


def evaluate_institutional(name, info, df_done, nifty_ctx, spot_ctx, pdhl, now):
    if not ENABLE_INSTI_SETUP or len(df_done) < 8:
        return

    c0 = df_done.iloc[-1]
    c1 = df_done.iloc[-2]
    c_time = c0["dt"].strftime("%H:%M")
    c0_ts  = int(c0["time"])
    now_ts = int(now.timestamp())

    win_lbl = get_insti_window_label(c_time)
    if not win_lbl:
        return
    if c0_ts == state["insti_last_candle_ts"][name]:
        return
    if state["insti_count"][name] >= INSTI_MAX_ALERTS_PER_DAY:
        return
    last_ts = state["insti_last_ts"][name]
    if last_ts > 0 and (now_ts - last_ts) < INSTI_COOLDOWN_MINS * 60:
        return

    c0_o, c0_h, c0_l, c0_c, c0_v = (
        float(c0["open"]), float(c0["high"]), float(c0["low"]),
        float(c0["close"]), float(c0["volume"]),
    )
    c1_h, c1_l = float(c1["high"]), float(c1["low"])
    vwap0, ema9, ema20 = float(c0["vwap"]), float(c0["ema9"]), float(c0["ema20"])

    c0_range       = c0_h - c0_l
    body_ratio     = abs(c0_c - c0_o) / c0_range if c0_range > 0 else 0.0
    lower_wick_rat = (min(c0_o, c0_c) - c0_l) / c0_range if c0_range > 0 else 0.0
    upper_wick_rat = (c0_h - max(c0_o, c0_c)) / c0_range if c0_range > 0 else 0.0
    body_pct       = f"{body_ratio * 100:.1f}%"

    base_vol  = get_vol_baseline(df_done)
    vol_ratio = (c0_v / base_vol) if base_vol > 0 else 0.0
    vol_ok    = (c0_v >= info["min_abs_vol"]) and (base_vol <= 0 or c0_v >= INSTI_MIN_VOL_RATIO * base_vol)
    vol_txt   = f"{int(c0_v)} ({vol_ratio:.2f}x med)" if base_vol > 0 else f"{int(c0_v)}"

    tol      = info["vwap_tol"]
    max_vdis = info["max_vwap_dist"]
    sl_buf   = info["sl_buf"]
    max_risk = info["insti_max_risk"]

    side       = ""
    title_tag  = "INSTI VWAP SETUP"
    setup_type = ""
    level_line = f"VWAP: <b>{vwap0:.2f}</b> | EMA9: {ema9:.1f} / EMA20: {ema20:.1f}"
    sweep_key  = ""
    sl_lvl     = 0.0
    risk_pts   = 0.0
    tp_lvl     = 0.0
    trig_lvl   = 0.0

    # --- SETUP A: Institutional Trend + VWAP Pullback / Sweep ---
    if (
        c0_c > vwap0
        and ema9 > ema20
        and c0_c > c0_o
        and body_ratio >= INSTI_MIN_BODY_RATIO
        and c0_c > c1_h
        and vol_ok
        and (c0_c - vwap0) <= max_vdis
        and min(c0_l, c1_l) <= vwap0 + tol
    ):
        if name == "SENSEX" and REQUIRE_NIFTY_ALIGNMENT and nifty_ctx and not nifty_ctx["bullish"]:
            print(f"[{c_time}] INSTI {name}: VWAP CE skipped (NIFTY mismatch: {nifty_ctx['label']})")
        else:
            sl_lvl = min(c0_l, c1_l) - sl_buf
            risk_pts = c0_c - sl_lvl
            if 0 < risk_pts <= max_risk:
                side = "CE"
                setup_type = "VWAP Liquidity Sweep & Reclaim" if min(c0_l, c1_l) < vwap0 else "VWAP Pullback Bounce"
                tp_lvl = c0_c + risk_pts * INSTI_RR_MULTIPLE
                trig_lvl = c0_h

    elif (
        c0_c < vwap0
        and ema9 < ema20
        and c0_c < c0_o
        and body_ratio >= INSTI_MIN_BODY_RATIO
        and c0_c < c1_l
        and vol_ok
        and (vwap0 - c0_c) <= max_vdis
        and max(c0_h, c1_h) >= vwap0 - tol
    ):
        if name == "SENSEX" and REQUIRE_NIFTY_ALIGNMENT and nifty_ctx and not nifty_ctx["bearish"]:
            print(f"[{c_time}] INSTI {name}: VWAP PE skipped (NIFTY mismatch: {nifty_ctx['label']})")
        else:
            sl_lvl = max(c0_h, c1_h) + sl_buf
            risk_pts = sl_lvl - c0_c
            if 0 < risk_pts <= max_risk:
                side = "PE"
                setup_type = "VWAP Liquidity Sweep & Reclaim" if max(c0_h, c1_h) > vwap0 else "VWAP Pullback Rejection"
                tp_lvl = c0_c - risk_pts * INSTI_RR_MULTIPLE
                trig_lvl = c0_l

    # --- SETUP B: Institutional PDH / PDL Liquidity Sweep (Stop-Hunt Reversal) ---
    if not side and ENABLE_PDHL_SWEEP and pdhl:
        pdh, pdl = pdhl["pdh"], pdhl["pdl"]
        # PDL Stop-Hunt & Reclaim (CE)
        if (
            not state["pdhl_alerted"][name]["PDL"]
            and min(c0_l, c1_l) < pdl
            and c0_c > pdl
            and (c0_c - pdl) <= max_vdis
            and c0_c > c0_o
            and body_ratio >= INSTI_MIN_BODY_RATIO
            and vol_ok
            and ((c0_c > c1_h) or (c0_l < pdl and lower_wick_rat >= 0.20))
        ):
            if name == "SENSEX" and REQUIRE_NIFTY_ALIGNMENT and nifty_ctx and not nifty_ctx["green"]:
                print(f"[{c_time}] INSTI {name}: PDL Sweep CE skipped (NIFTY not green: {nifty_ctx['label']})")
            else:
                sl_lvl = min(c0_l, c1_l) - sl_buf
                risk_pts = c0_c - sl_lvl
                if 0 < risk_pts <= max_risk:
                    side = "CE"
                    sweep_key = "PDL"
                    title_tag = "INSTI PDL SWEEP"
                    setup_type = f"PDL Stop-Hunt & Reclaim ({pdhl['date']})"
                    level_line = f"PDL: <b>{pdl:.2f}</b> (Sweep Low: {min(c0_l, c1_l):.2f}) | VWAP: {vwap0:.2f}"
                    tp_lvl = c0_c + risk_pts * INSTI_RR_MULTIPLE
                    trig_lvl = c0_h

        # PDH Stop-Hunt & Rejection (PE)
        elif (
            not state["pdhl_alerted"][name]["PDH"]
            and max(c0_h, c1_h) > pdh
            and c0_c < pdh
            and (pdh - c0_c) <= max_vdis
            and c0_c < c0_o
            and body_ratio >= INSTI_MIN_BODY_RATIO
            and vol_ok
            and ((c0_c < c1_l) or (c0_h > pdh and upper_wick_rat >= 0.20))
        ):
            if name == "SENSEX" and REQUIRE_NIFTY_ALIGNMENT and nifty_ctx and not nifty_ctx["red"]:
                print(f"[{c_time}] INSTI {name}: PDH Sweep PE skipped (NIFTY not red: {nifty_ctx['label']})")
            else:
                sl_lvl = max(c0_h, c1_h) + sl_buf
                risk_pts = sl_lvl - c0_c
                if 0 < risk_pts <= max_risk:
                    side = "PE"
                    sweep_key = "PDH"
                    title_tag = "INSTI PDH SWEEP"
                    setup_type = f"PDH Stop-Hunt & Rejection ({pdhl['date']})"
                    level_line = f"PDH: <b>{pdh:.2f}</b> (Sweep High: {max(c0_h, c1_h):.2f}) | VWAP: {vwap0:.2f}"
                    tp_lvl = c0_c - risk_pts * INSTI_RR_MULTIPLE
                    trig_lvl = c0_l

    if not side:
        return

    icon = "🟢" if side == "CE" else "🔴"
    strike_ref = suggest_otm_strike(c0_c, side, info["strike_step"], info["otm_offset"])
    extra = ""
    if name == "SENSEX":
        if nifty_ctx:
            extra += f"\nNIFTY Align: <b>{nifty_ctx['label']}</b>"
        if spot_ctx and spot_ctx.get("ok"):
            extra += f"\nSpot({spot_ctx['time']}): <b>{spot_ctx['close']:.1f}</b> (ORB {spot_ctx['orb_low']:.1f}–{spot_ctx['orb_high']:.1f})"

    msg = (
        f"🏦{icon} <b>{title_tag} - {name} FUT ({side})</b>\n"
        f"Window: <b>{win_lbl}</b> | Pattern: <b>{setup_type}</b>\n"
        f"Contract: <code>{info['code']}</code> | Candle: {c_time}\n"
        f"5m Close: <b>{c0_c:.2f}</b> (Body: {body_pct} | Vol: {vol_txt})\n"
        f"{level_line}"
        f"{extra}\n"
        f"Entry: Next 5m breaks <b>{trig_lvl:.2f}</b>\n"
        f"Hard SL (Fut): <b>{sl_lvl:.2f}</b> (Risk: {risk_pts:.1f} / Max {max_risk:.0f})\n"
        f"1:2 Target (Fut): <b>{tp_lvl:.2f}</b> | Ref: <b>{strike_ref} {side}</b>\n"
        f"Insti Alert #{state['insti_count'][name] + 1}/{INSTI_MAX_ALERTS_PER_DAY}"
    )
    if send_telegram(msg):
        state["insti_count"][name] += 1
        state["insti_last_ts"][name] = now_ts
        state["insti_last_candle_ts"][name] = c0_ts
        if sweep_key:
            state["pdhl_alerted"][name][sweep_key] = True
        save_state()
        print(f"[{c_time}] {name} {title_tag} {side} Alert Sent! ({setup_type})")
# --- PART 3 END ---


def check_fcr_and_insti():
    now = datetime.now(IST)
    reset_if_new_day(now.date())

    if now.hour < 9 or (now.hour == 9 and now.minute < 50):
        print(f"[{now.strftime('%H:%M')}] Waiting for first completed post-ORB 5m candle (9:50 AM)...")
        return
    if now.hour > 15 or (now.hour == 15 and now.minute > 35):
        print(f"[{now.strftime('%H:%M')}] Market closed. Waiting for next session...")
        return

    expected_start_dt = now.replace(minute=(now.minute // 5) * 5, second=0, microsecond=0) - timedelta(minutes=5)
    expected_ts = int(expected_start_dt.timestamp())

    nifty_ctx = None

    for name, info in get_indices(now.date()).items():
        df = None
        df_done = pd.DataFrame()
        for attempt in range(3):
            req_now = datetime.now(IST)
            df = fetch_5m_candles(info["code"], req_now)
            if df is not None:
                df_done = df[df["time"] + 300 <= int(req_now.timestamp())].reset_index(drop=True)
                if not df_done.empty and int(df_done.iloc[-1]["time"]) >= expected_ts:
                    break
            if attempt < 2 and req_now.minute % 5 == 0 and req_now.second < 25:
                time.sleep(2)
            else:
                break

        if df is None or df_done.empty:
            print(f"[{now.strftime('%H:%M')}] {name} ({info['code']}): Waiting for data...")
            continue

        df_done = compute_indicators(df_done)
        first_30m = df_done[df_done["dt"].dt.strftime("%H:%M").isin(ORB_SLOTS)]
        if len(first_30m) == 0:
            print(f"[{now.strftime('%H:%M')}] {name} ({info['code']}): Waiting for 30m ORB data...")
            continue

        orb_high = float(first_30m["high"].max())
        orb_low  = float(first_30m["low"].min())
        pdhl     = get_prev_day_hl(name, info["code"], now)

        if not orb_printed[name]:
            print_orb_candles(name, info["code"], first_30m, orb_high, orb_low, pdhl=pdhl)
            if len(first_30m) == 6 or now.hour >= 10:
                orb_printed[name] = True

        # Save NIFTY 50 alignment context before SENSEX runs
        if name == "NIFTY 50":
            nc0 = df_done.iloc[-1]
            n_o, n_c, n_v = float(nc0["open"]), float(nc0["close"]), float(nc0["vwap"])
            n_col = "GREEN" if n_c > n_o else ("RED" if n_c < n_o else "DOJI")
            n_vwap_pos = "Above VWAP" if n_c > n_v else "Below VWAP"
            nifty_ctx = {
                "green":   n_c > n_o,
                "red":     n_c < n_o,
                "bullish": (n_c > n_o) and (n_c > n_v),
                "bearish": (n_c < n_o) and (n_c < n_v),
                "label":   f"{n_col} & {n_vwap_pos} ({n_c:.1f} vs VWAP {n_v:.1f})",
            }

        # Fetch SENSEX Spot (^BSESN) ORB context once per cycle
        spot_ctx = None
        if name == "SENSEX" and VERIFY_SENSEX_SPOT_ORB and info.get("spot_symbol"):
            spot_ctx = get_spot_orb_context(info["spot_symbol"], datetime.now(IST), int(df_done.iloc[-1]["time"]))

        evaluate_fcr(name, info, df_done, first_30m, orb_high, orb_low, nifty_ctx, spot_ctx, datetime.now(IST))
        evaluate_institutional(name, info, df_done, nifty_ctx, spot_ctx, pdhl, datetime.now(IST))


print(
    f"🚀 FCR + Institutional VWAP/PDHL Scanner Started "
    f"(SpotVerify={VERIFY_SENSEX_SPOT_ORB}, NiftyAlign={REQUIRE_NIFTY_ALIGNMENT}, "
    f"Insti={ENABLE_INSTI_SETUP}, PDHL={ENABLE_PDHL_SWEEP})..."
)
missing_secrets = []
if not IND_ACCESS_TOKEN:
    missing_secrets.append("IND_ACCESS_TOKEN")
if not TG_BOT_TOKEN:
    missing_secrets.append("TG_BOT_TOKEN/TELEGRAM_BOT_TOKEN")
if not TG_CHAT_ID:
    missing_secrets.append("TG_CHAT_ID/TELEGRAM_CHAT_ID")
if missing_secrets:
    print("⚠️ Missing env secrets:", ", ".join(missing_secrets))

while True:
    try:
        check_fcr_and_insti()
    except Exception as e:
        print("Error:", e)
    now = datetime.now(IST)
    if IS_GITHUB and (now.hour > 15 or (now.hour == 15 and now.minute > 35)):
        print(f"[{now.strftime('%H:%M')}] Market closed. Exiting cleanly on GitHub Actions.")
        break
    sec_into_5m = (now.minute % 5) * 60 + now.second
    wait_sec = (300 - sec_into_5m) + 3
    time.sleep(wait_sec)
# --- END OF FCR_ALERT.PY ---
