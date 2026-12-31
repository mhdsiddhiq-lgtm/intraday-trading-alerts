import json
import os
import time
from datetime import date, datetime, timedelta, timezone

import pandas as pd
import requests

# ================= CONFIG =================
IND_ACCESS_TOKEN = os.environ.get("IND_ACCESS_TOKEN", "").strip()
TG_BOT_TOKEN     = os.environ.get("TG_BOT_TOKEN", "").strip() or os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
TG_CHAT_ID       = os.environ.get("TG_CHAT_ID", "").strip() or os.environ.get("TELEGRAM_CHAT_ID", "").strip()
# INDstocks 1-minute endpoint (first run-la API 404 vandhaa unga old 1m path-a verify pannunga)
API_INTERVAL = "1minute"

# Scalping Window (Full day venumna TRADING_START = "09:45")
TRADING_START = "13:00"
TRADING_END   = "15:10"

# Supertrend Settings
ST_PERIOD          = 10
ST_MULTIPLIER      = 3.0
MIN_ST_STABLE_BARS = 6     # Kadaisi 6 x 1m candles orey ST side-la irukkanum
MIN_1M_BARS        = 30    # ATR stabilize aaga minimum 1m bars

# STAGE 1: ~5-Candle Advance PRE-ALERT Settings
PRE_LOOKBACK_BARS     = 3     # Approach speed lookback bars
MIN_ETA_BARS          = 2.0   # Minimum ETA (candles)
MAX_ETA_BARS          = 7.0   # Maximum ETA (candles ~5m early warning)
MIN_PRE_ATR_MULT      = 0.5   # ST line-la irundhu min gap
MAX_PRE_ATR_MULT      = 3.5   # ST line-la irundhu max gap
MAX_SPIKE_ATR_MULT    = 2.5   # Periya crash/spike candle-la PRE-ALERT skip
PRE_COOLDOWN_MINUTES  = 10    # Rendu PRE-ALERT idaiyil min gap
PRE_ARM_VALID_MINUTES = 12    # PRE-ALERT expire aagum neram (timeout -> CANCELLED)

# STAGE 2: Strict Confirmation & Post-Confirm Tracking
MIN_REJ_WICK_RATIO    = 0.40  # 1-candle rejection wick >= 40%
MIN_BODY_RATIO        = 0.60  # Confirmation candle body >= 60%
MIN_VOL_RATIO         = 1.10  # Confirmation volume >= 1.10x avg(10)
CONFIRM_VALID_MINUTES = 3     # Confirm piragu trigger break aaga max wait (mins)
MAX_ALERTS_PER_DAY    = 3     # Index-ku confirmed entries limit
COOLDOWN_MINUTES      = 15    # Rendu confirmed entries idaiyil min gap
MISSED_COOLDOWN_MINS  = 5     # Unarmed MISSED ENTRY spam thadukka gap
RR_MULTIPLE           = 2.0   # 1:2 Risk-Reward target reference

IST = timezone(timedelta(hours=5, minutes=30))
STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "st_scalp_state.json")
IS_GITHUB = os.environ.get("GITHUB_ACTIONS") == "true"
# ==========================================


def get_indices(today):
    # Dec 31, 2026 expiry-ku piragu thaanagave Jan 2027 SENSEX FUT-ku maarum
    sensex_code = "BFO_1145756" if today <= date(2026, 12, 31) else "BFO_1172959"
    return {
        "SENSEX": {
            "code": sensex_code,
            "touch_tol": 25.0,     # ST touch tolerance (pts)
            "sl_buffer": 10.0,     # Hard SL buffer beyond rejection high/low
            "max_risk": 90.0,      # Max allowed risk (pts)
            "max_st_dist": 100.0,  # Stage 2: max dist from 1m ST
            "max_pre_dist": 250.0, # Stage 1: hard cap on pre-alert distance
            "chase_pts": 45.0,     # Confirm piragu idhuku mela odina MISSED ENTRY
            "strike_step": 100,
            "otm_offset": 200,     # Near OTM ref (~200 pts)
        },
        "NIFTY 50": {
            "code": "NFO_54749",
            "touch_tol": 8.0,
            "sl_buffer": 5.0,
            "max_risk": 30.0,
            "max_st_dist": 35.0,
            "max_pre_dist": 75.0,
            "chase_pts": 15.0,
            "strike_step": 50,
            "otm_offset": 100,     # Near OTM ref (~100 pts)
        },
    }


def default_state(today):
    return {
        "date": today.isoformat(),
        "alert_count":           {"SENSEX": 0, "NIFTY 50": 0},
        "last_alert_ts":         {"SENSEX": 0, "NIFTY 50": 0},
        "last_candle_ts":        {"SENSEX": 0, "NIFTY 50": 0},
        "last_pre_ts":           {"SENSEX": 0, "NIFTY 50": 0},
        "last_pre_candle_ts":    {"SENSEX": 0, "NIFTY 50": 0},
        "last_missed_ts":        {"SENSEX": 0, "NIFTY 50": 0},
        "last_missed_candle_ts": {"SENSEX": 0, "NIFTY 50": 0},
        # Armed state (after PRE-ALERT)
        "armed_side":            {"SENSEX": "", "NIFTY 50": ""},
        "armed_ts":              {"SENSEX": 0, "NIFTY 50": 0},
        "armed_candle_ts":       {"SENSEX": 0, "NIFTY 50": 0},
        "armed_min_gap":         {"SENSEX": 0.0, "NIFTY 50": 0.0},
        "armed_rej_seen":        {"SENSEX": False, "NIFTY 50": False},
        # Pending state (after CONFIRMED ENTRY, waiting for trigger break)
        "pending_side":          {"SENSEX": "", "NIFTY 50": ""},
        "pending_ts":            {"SENSEX": 0, "NIFTY 50": 0},
        "pending_candle_ts":     {"SENSEX": 0, "NIFTY 50": 0},
        "pending_trigger":       {"SENSEX": 0.0, "NIFTY 50": 0.0},
        "pending_sl":            {"SENSEX": 0.0, "NIFTY 50": 0.0},
        "pending_tp":            {"SENSEX": 0.0, "NIFTY 50": 0.0},
    }


def load_state(today):
    today_str = today.isoformat()
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            if data.get("date") == today_str:
                st = default_state(today)
                int_keys = (
                    "alert_count", "last_alert_ts", "last_candle_ts",
                    "last_pre_ts", "last_pre_candle_ts",
                    "last_missed_ts", "last_missed_candle_ts",
                    "armed_ts", "armed_candle_ts",
                    "pending_ts", "pending_candle_ts",
                )
                float_keys = ("armed_min_gap", "pending_trigger", "pending_sl", "pending_tp")
                bool_keys = ("armed_rej_seen",)
                str_keys = ("armed_side", "pending_side")
                for key in int_keys:
                    for name in ("SENSEX", "NIFTY 50"):
                        st[key][name] = int(data.get(key, {}).get(name, 0))
                for key in float_keys:
                    for name in ("SENSEX", "NIFTY 50"):
                        st[key][name] = float(data.get(key, {}).get(name, 0.0))
                for key in bool_keys:
                    for name in ("SENSEX", "NIFTY 50"):
                        st[key][name] = bool(data.get(key, {}).get(name, False))
                for key in str_keys:
                    for name in ("SENSEX", "NIFTY 50"):
                        st[key][name] = str(data.get(key, {}).get(name, ""))
                return st
        except (json.JSONDecodeError, OSError, TypeError, ValueError) as e:
            print("State load warning:", e)
    return default_state(today)


def save_state():
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(state, f, indent=2)
    except OSError as e:
        print("State save warning:", e)


state = load_state(datetime.now(IST).date())


def clear_armed(name):
    state["armed_side"][name] = ""
    state["armed_ts"][name] = 0
    state["armed_candle_ts"][name] = 0
    state["armed_min_gap"][name] = 0.0
    state["armed_rej_seen"][name] = False


def clear_pending(name):
    state["pending_side"][name] = ""
    state["pending_ts"][name] = 0
    state["pending_candle_ts"][name] = 0
    state["pending_trigger"][name] = 0.0
    state["pending_sl"][name] = 0.0
    state["pending_tp"][name] = 0.0


def reset_if_new_day(today):
    global state
    if state.get("date") != today.isoformat():
        state = default_state(today)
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
# --- ST PART 1 END ---


def fetch_1m_candles(scrip_code, now):
    if not IND_ACCESS_TOKEN:
        print(f"API Auth Error for {scrip_code}: IND_ACCESS_TOKEN is missing!")
        return None
    start = now.replace(hour=9, minute=15, second=0, microsecond=0)
    url = f"https://api.indstocks.com/market/historical/{API_INTERVAL}"
    headers = {"Authorization": IND_ACCESS_TOKEN}
    params = {
        "scrip-codes": scrip_code,
        "start_time": int(start.timestamp() * 1000),
        "end_time": int(now.timestamp() * 1000),
    }
    r = requests.get(url, headers=headers, params=params, timeout=10)
    if r.status_code == 401:
        print(f"API Auth Error (401) for {scrip_code}: IND_ACCESS_TOKEN expired or invalid!")
        return None
    if r.status_code == 404:
        print(f"API 404 for {url}: API_INTERVAL ('{API_INTERVAL}') endpoint-a verify pannunga!")
        return None
    r.raise_for_status()
    res = r.json()
    data = res.get("data") or {}
    inst_data = data.get(scrip_code) if isinstance(data, dict) else None
    candles = inst_data.get("candles", []) if isinstance(inst_data, dict) else []
    if not candles:
        print(f"API Response ({scrip_code}):", res)
        return None

    df = pd.DataFrame(candles).rename(columns={
        "ts": "time", "o": "open", "h": "high",
        "l": "low", "c": "close", "v": "volume",
    })
    for col in ["open", "high", "low", "close"]:
        df[col] = df[col].astype(float)
    if "volume" in df.columns:
        df["volume"] = df["volume"].fillna(0).astype(float)
    else:
        df["volume"] = 0.0
    df["time"] = df["time"].astype(int)
    df["dt"] = pd.to_datetime(df["time"], unit="s", utc=True).dt.tz_convert(IST)
    df = df[df["dt"].dt.date == now.date()]
    df = df.sort_values("time").drop_duplicates(subset=["time"], keep="last").reset_index(drop=True)
    return df if not df.empty else None


def compute_supertrend(df, period=ST_PERIOD, multiplier=ST_MULTIPLIER):
    n = len(df)
    if n < period + 1:
        return None

    high = df["high"].tolist()
    low = df["low"].tolist()
    close = df["close"].tolist()

    tr = [high[0] - low[0]]
    for i in range(1, n):
        tr.append(max(
            high[i] - low[i],
            abs(high[i] - close[i - 1]),
            abs(low[i] - close[i - 1]),
        ))

    atr = [None] * n
    atr[period - 1] = sum(tr[:period]) / period
    for i in range(period, n):
        atr[i] = (atr[i - 1] * (period - 1) + tr[i]) / period

    final_ub = [None] * n
    final_lb = [None] * n
    trend = [0] * n
    st = [None] * n

    s = period - 1
    hl2_s = (high[s] + low[s]) / 2.0
    final_ub[s] = hl2_s + multiplier * atr[s]
    final_lb[s] = hl2_s - multiplier * atr[s]
    trend[s] = 1 if close[s] >= hl2_s else -1
    st[s] = final_lb[s] if trend[s] == 1 else final_ub[s]

    for i in range(period, n):
        hl2_i = (high[i] + low[i]) / 2.0
        b_ub = hl2_i + multiplier * atr[i]
        b_lb = hl2_i - multiplier * atr[i]

        final_ub[i] = b_ub if (b_ub < final_ub[i - 1] or close[i - 1] > final_ub[i - 1]) else final_ub[i - 1]
        final_lb[i] = b_lb if (b_lb > final_lb[i - 1] or close[i - 1] < final_lb[i - 1]) else final_lb[i - 1]

        if trend[i - 1] == -1:
            trend[i] = 1 if close[i] > final_ub[i] else -1
        else:
            trend[i] = -1 if close[i] < final_lb[i] else 1

        st[i] = final_lb[i] if trend[i] == 1 else final_ub[i]

    out = df.copy()
    out["atr"] = atr
    out["st"] = st
    out["st_dir"] = trend
    return out


def build_completed_5m(df_1m_done, req_now):
    tmp = df_1m_done.copy()
    tmp["bucket_5m"] = tmp["dt"].dt.floor("5min")
    df_5m = (
        tmp.groupby("bucket_5m", as_index=False)
        .agg(
            open=("open", "first"),
            high=("high", "max"),
            low=("low", "min"),
            close=("close", "last"),
            volume=("volume", "sum"),
        )
        .sort_values("bucket_5m")
        .reset_index(drop=True)
    )
    now_ts = int(req_now.timestamp())
    df_5m["end_ts"] = df_5m["bucket_5m"].apply(lambda x: int((x + timedelta(minutes=5)).timestamp()))
    return df_5m[df_5m["end_ts"] <= now_ts].reset_index(drop=True)


def suggest_otm_strike(close_price, side, step, offset):
    atm = round(close_price / step) * step
    return int(atm + offset) if side == "CE" else int(atm - offset)
# --- ST PART 2 END ---


def evaluate_index(name, info):
    req_now = datetime.now(IST)
    df = None
    df_done = pd.DataFrame()
    for attempt in range(3):
        req_now = datetime.now(IST)
        expected_ts = int(req_now.replace(second=0, microsecond=0).timestamp()) - 60
        df = fetch_1m_candles(info["code"], req_now)
        if df is not None:
            df_done = df[df["time"] + 60 <= int(req_now.timestamp())]
            if not df_done.empty and int(df_done.iloc[-1]["time"]) >= expected_ts:
                break
        if attempt < 2 and req_now.second < 25:
            time.sleep(2)
        else:
            break

    if df is None or len(df_done) < MIN_1M_BARS:
        print(f"[{req_now.strftime('%H:%M')}] {name} ({info['code']}): Waiting for 1m data ({len(df_done)}/{MIN_1M_BARS})...")
        return

    df_1m_st = compute_supertrend(df_done)
    df_5m = build_completed_5m(df_done, req_now)
    df_5m_st = compute_supertrend(df_5m)

    if df_1m_st is None or df_5m_st is None:
        print(f"[{req_now.strftime('%H:%M')}] {name} ({info['code']}): Warming up Supertrend (5m bars={len(df_5m)})...")
        return

    c0 = df_1m_st.iloc[-1]
    c1 = df_1m_st.iloc[-2]
    c2 = df_1m_st.iloc[-3]
    c3 = df_1m_st.iloc[-(PRE_LOOKBACK_BARS + 1)]
    c5 = df_5m_st.iloc[-1]

    if any(pd.isna(x) for x in (c0["st"], c1["st"], c2["st"], c3["st"], c0["atr"], c5["st"])):
        print(f"[{req_now.strftime('%H:%M')}] {name} ({info['code']}): Supertrend warm-up in progress...")
        return

    c_time = c0["dt"].strftime("%H:%M")
    c0_ts = int(c0["time"])
    c0_o, c0_h, c0_l, c0_c, c0_v = float(c0["open"]), float(c0["high"]), float(c0["low"]), float(c0["close"]), float(c0["volume"])
    c1_o, c1_h, c1_l, c1_c = float(c1["open"]), float(c1["high"]), float(c1["low"]), float(c1["close"])
    c2_h, c2_l, c2_c = float(c2["high"]), float(c2["low"]), float(c2["close"])
    c3_c = float(c3["close"])

    c0_st, c1_st, c2_st, c3_st = float(c0["st"]), float(c1["st"]), float(c2["st"]), float(c3["st"])
    atr0 = float(c0["atr"])
    dir_1m = int(c0["st_dir"])
    dir_5m = int(c5["st_dir"])
    now_ts = int(req_now.timestamp())

    t1m_lbl = "BULL" if dir_1m == 1 else "BEAR"
    t5m_lbl = "BULL" if dir_5m == 1 else "BEAR"
    c0_range = c0_h - c0_l
    c0_body_ratio = abs(c0_c - c0_o) / c0_range if c0_range > 0 else 0.0
    c0_color = "GREEN" if c0_c > c0_o else ("RED" if c0_c < c0_o else "DOJI")
    body_pct = f"{c0_body_ratio * 100:.1f}%"

    # ---------- CHECK PENDING CONFIRMATION (Message 3 / Message 4 post-confirm) ----------
    pending_side = state["pending_side"][name]
    if pending_side:
        p_candle_ts = state["pending_candle_ts"][name] or state["pending_ts"][name]
        p_trig = state["pending_trigger"][name]
        p_sl = state["pending_sl"][name]
        p_tp = state["pending_tp"][name]
        exp_dir = 1 if pending_side == "CE" else -1
        chase_pts = info["chase_pts"]

        if c0_ts <= p_candle_ts:
            print(
                f"[{c_time}] {name} ({info['code']}): Close={c0_c:.2f} [{c0_color}] "
                f"| {pending_side} PENDING (Waiting post-confirm bar, Trigger={p_trig:.2f})"
            )
            return

        broke_trig = (c0_h > p_trig) if pending_side == "CE" else (c0_l < p_trig)
        hit_sl = (c0_l <= p_sl) if pending_side == "CE" else (c0_h >= p_sl)
        ran_too_far = (
            (c0_c >= p_trig + chase_pts or c0_h >= p_tp)
            if pending_side == "CE"
            else (c0_c <= p_trig - chase_pts or c0_l <= p_tp)
        )
        elapsed_p = c0_ts - p_candle_ts

        if dir_1m != exp_dir or dir_5m != exp_dir:
            reason = "1m ST flipped" if dir_1m != exp_dir else "5m ST flipped"
            cancel_msg = (
                f"⚪ <b>CANCELLED - {name} {pending_side} CONFIRMED SETUP</b>\n"
                f"Contract: <code>{info['code']}</code> | Candle: {c_time}\n"
                f"Reason: <b>{reason} before trigger ({p_trig:.2f})</b>\n"
                f"Close: <b>{c0_c:.2f}</b> | Skip this trade."
            )
            if send_telegram(cancel_msg):
                clear_pending(name)
                save_state()
                print(f"[{c_time}] {name}: {pending_side} CANCELLED ({reason} before trigger)")
            return

        if broke_trig and hit_sl:
            cancel_msg = (
                f"⚪ <b>CANCELLED - {name} {pending_side} CONFIRMED SETUP</b>\n"
                f"Contract: <code>{info['code']}</code> | Candle: {c_time}\n"
                f"Reason: <b>Whipsaw candle broke both Trigger ({p_trig:.2f}) & SL ({p_sl:.2f})</b>\n"
                f"Close: <b>{c0_c:.2f}</b> | Skip / exit immediately if filled."
            )
            if send_telegram(cancel_msg):
                clear_pending(name)
                save_state()
                print(f"[{c_time}] {name}: {pending_side} CANCELLED (Whipsaw trigger+SL)")
            return

        if hit_sl:
            cancel_msg = (
                f"⚪ <b>CANCELLED - {name} {pending_side} CONFIRMED SETUP</b>\n"
                f"Contract: <code>{info['code']}</code> | Candle: {c_time}\n"
                f"Reason: <b>Hard SL ({p_sl:.2f}) hit before Trigger ({p_trig:.2f})</b>\n"
                f"Close: <b>{c0_c:.2f}</b> | Setup invalid — don't enter."
            )
            if send_telegram(cancel_msg):
                clear_pending(name)
                save_state()
                print(f"[{c_time}] {name}: {pending_side} CANCELLED (SL hit before trigger)")
            return

        if broke_trig and ran_too_far:
            dist_past = (c0_c - p_trig) if pending_side == "CE" else (p_trig - c0_c)
            missed_msg = (
                f"🟠 <b>MISSED ENTRY - {name} {pending_side} (FAST SPIKE)</b>\n"
                f"Contract: <code>{info['code']}</code> | Candle: {c_time}\n"
                f"Trigger: <b>{p_trig:.2f}</b> | Now Close: <b>{c0_c:.2f}</b> ({dist_past:+.1f} pts past trigger)\n"
                f"1:2 Target: <b>{p_tp:.2f}</b> | High/Low: {c0_h:.2f} / {c0_l:.2f}\n"
                f"<i>Move already spiked past safe zone — DO NOT CHASE if not entered!</i>"
            )
            if send_telegram(missed_msg):
                clear_pending(name)
                state["last_missed_ts"][name] = now_ts
                state["last_missed_candle_ts"][name] = c0_ts
                save_state()
                print(f"[{c_time}] {name}: {pending_side} MISSED ENTRY (Fast spike past trigger)")
            return

        if broke_trig:
            clear_pending(name)
            save_state()
            print(
                f"[{c_time}] {name} ({info['code']}): Close={c0_c:.2f} [{c0_color}] "
                f"| {pending_side} TRIGGERED (Safe break of {p_trig:.2f})"
            )
            return

        if elapsed_p >= CONFIRM_VALID_MINUTES * 60:
            cancel_msg = (
                f"⚪ <b>CANCELLED - {name} {pending_side} CONFIRMED SETUP</b>\n"
                f"Contract: <code>{info['code']}</code> | Candle: {c_time}\n"
                f"Reason: <b>Entry trigger ({p_trig:.2f}) did not break within {CONFIRM_VALID_MINUTES} mins</b>\n"
                f"Close: <b>{c0_c:.2f}</b> | Momentum faded — skip trade."
            )
            if send_telegram(cancel_msg):
                clear_pending(name)
                save_state()
                print(f"[{c_time}] {name}: {pending_side} CANCELLED (Trigger timeout {CONFIRM_VALID_MINUTES}m)")
            return

        print(
            f"[{c_time}] {name} ({info['code']}): Close={c0_c:.2f} [{c0_color}] "
            f"| {pending_side} PENDING (Waiting trigger {p_trig:.2f}, {int(elapsed_p // 60)}/{CONFIRM_VALID_MINUTES}m)"
        )
        return

    # ---------- CHECK ARMED PRE-ALERT (Update min gap / ST Flip Cancel) ----------
    armed_side = state["armed_side"][name]
    armed_candle_ts = state["armed_candle_ts"][name] or state["armed_ts"][name]
    tol = info["touch_tol"]
    sl_buf = info["sl_buffer"]
    max_risk = info["max_risk"]
    max_st_dist = info["max_st_dist"]
    min_pre_dist = max(tol, MIN_PRE_ATR_MULT * atr0)
    max_pre_dist = min(info["max_pre_dist"], MAX_PRE_ATR_MULT * atr0)

    if armed_side and c0_ts > armed_candle_ts:
        exp_dir = 1 if armed_side == "CE" else -1
        if dir_1m != exp_dir or dir_5m != exp_dir:
            reason = "1m ST flipped" if dir_1m != exp_dir else "5m ST flipped"
            cancel_msg = (
                f"⚪ <b>CANCELLED - {name} {armed_side} PRE-ALERT</b>\n"
                f"Contract: <code>{info['code']}</code> | Candle: {c_time}\n"
                f"Reason: <b>{reason}</b> (Close: {c0_c:.2f}, 1m ST: {c0_st:.2f})\n"
                f"Don't take {armed_side} entry."
            )
            if send_telegram(cancel_msg):
                clear_armed(name)
                save_state()
                print(f"[{c_time}] {name}: PRE-ALERT {armed_side} CANCELLED ({reason})")
            return

        armed_touch_gap = max(0.0, (c0_l - c0_st) if exp_dir == 1 else (c0_st - c0_h))
        prev_gap = state["armed_min_gap"][name]
        if prev_gap <= 0 or armed_touch_gap < prev_gap:
            state["armed_min_gap"][name] = armed_touch_gap
            save_state()

    # ---------- PREPARE STAGE 2 INDICATORS ----------
    c1_range = c1_h - c1_l
    c1_lower_wick_ratio = (min(c1_o, c1_c) - c1_l) / c1_range if c1_range > 0 else 0.0
    c1_upper_wick_ratio = (c1_h - max(c1_o, c1_c)) / c1_range if c1_range > 0 else 0.0
    c1_close_pos = (c1_c - c1_l) / c1_range if c1_range > 0 else 0.5

    avg_vol = float(df_1m_st["volume"].iloc[-11:-1].mean())
    vol_ok = (avg_vol <= 0) or (c0_v >= MIN_VOL_RATIO * avg_vol)

    stable_bull = bool((df_1m_st["st_dir"].iloc[-MIN_ST_STABLE_BARS:] == 1).all())
    stable_bear = bool((df_1m_st["st_dir"].iloc[-MIN_ST_STABLE_BARS:] == -1).all())

    count = state["alert_count"][name]
    last_alert_ts = state["last_alert_ts"][name]
    last_candle_ts = state["last_candle_ts"][name]
    last_pre_ts = state["last_pre_ts"][name]
    last_pre_candle_ts = state["last_pre_candle_ts"][name]
    last_missed_ts = state["last_missed_ts"][name]
    last_missed_candle_ts = state["last_missed_candle_ts"][name]

    blocked_reason = ""
    if count >= MAX_ALERTS_PER_DAY:
        blocked_reason = f"Daily limit reached ({count}/{MAX_ALERTS_PER_DAY})"
    elif last_alert_ts > 0 and (now_ts - last_alert_ts) < COOLDOWN_MINUTES * 60:
        rem = int(((COOLDOWN_MINUTES * 60) - (now_ts - last_alert_ts)) // 60) + 1
        blocked_reason = f"Cooldown active ({rem}m left)"

    pre_signal = None
    confirm_signal = None
    missed_info = None
    cancel_info = None
    rej_type = ""
    sl_price = 0.0
    risk_pts = 0.0
    tp_price = 0.0
    st_dist = abs(c0_c - c0_st)
    eta_bars = 0.0
    approach_rate = 0.0
    status = " | WAIT"

    if c0_ts == last_candle_ts:
        status = " | DONE (Candle already alerted)"
    elif dir_1m != dir_5m:
        status = f" | SKIP (HTF mismatch: 1m={t1m_lbl}, 5m={t5m_lbl})"
    elif (dir_1m == 1 and not stable_bull) or (dir_1m == -1 and not stable_bear):
        side_lbl = "CE" if dir_1m == 1 else "PE"
        status = f" | {side_lbl} SKIP (Trend < {MIN_ST_STABLE_BARS} bars)"
    else:
        side_lbl = "CE" if dir_1m == 1 else "PE"
        # ---------- STAGE 2: Strict Rejection + Confirm / Missed ----------
        if dir_1m == 1:
            rej_1c = (
                (c1_l <= c1_st + tol)
                and (c1_c > c1_st)
                and (c1_lower_wick_ratio >= MIN_REJ_WICK_RATIO)
                and (c1_close_pos >= 0.50)
            )
            rej_2c = (
                (c2_l <= c2_st + tol)
                and (c2_c >= c2_st)
                and (c1_l >= c2_l)
                and (c1_l <= c1_st + tol * 1.5)
                and (c1_c > c1_o)
                and (c1_c > c2_c)
                and (c1_c > c1_st)
            )
            if rej_1c or rej_2c:
                rej_type = "1-Candle" if rej_1c else "2-Candle"
                rej_low = c1_l if rej_1c else min(c2_l, c1_l)
                rej_high = c1_h if rej_1c else max(c2_h, c1_h)
                sl_price = rej_low - sl_buf
                risk_pts = c0_c - sl_price
                st_dist = c0_c - c0_st
                confirm_color_ok = c0_c > c0_o
                broke_rej = c0_c > rej_high
                right_side_st = c0_c > c0_st
                if armed_side == "CE" and not state["armed_rej_seen"][name]:
                    state["armed_rej_seen"][name] = True
                    save_state()

                if not confirm_color_ok:
                    status = f" | CE SKIP ({c0_color} confirm candle)"
                elif not broke_rej:
                    status = f" | CE SKIP (Close {c0_c:.2f} <= RejH {rej_high:.2f})"
                elif not right_side_st:
                    status = " | CE SKIP (Close <= ST)"
                elif c0_body_ratio < MIN_BODY_RATIO:
                    status = f" | CE SKIP (Weak body {body_pct} < {int(MIN_BODY_RATIO * 100)}%)"
                elif not vol_ok:
                    status = f" | CE SKIP (Low vol {int(c0_v)} < {int(MIN_VOL_RATIO * avg_vol)})"
                elif blocked_reason:
                    missed_info = ("CE", f"{rej_type} valid, skipped ({blocked_reason})")
                    status = f" | CE MISSED ({blocked_reason})"
                elif risk_pts <= 0:
                    status = f" | CE SKIP (Invalid risk {risk_pts:.1f})"
                elif risk_pts > max_risk:
                    missed_info = ("CE", f"{rej_type} confirmed but Risk {risk_pts:.1f} > Max {max_risk:.0f}")
                    status = f" | CE MISSED (Risk {risk_pts:.1f} > {max_risk:.0f})"
                elif st_dist > max_st_dist:
                    missed_info = ("CE", f"{rej_type} confirmed but Extended {st_dist:.1f} > Max {max_st_dist:.0f}")
                    status = f" | CE MISSED (Extended {st_dist:.1f} > {max_st_dist:.0f})"
                else:
                    confirm_signal = "CE"
                    tp_price = c0_c + (risk_pts * RR_MULTIPLE)
                    status = f" | CE CONFIRM! ({rej_type})"
        else:
            rej_1c = (
                (c1_h >= c1_st - tol)
                and (c1_c < c1_st)
                and (c1_upper_wick_ratio >= MIN_REJ_WICK_RATIO)
                and (c1_close_pos <= 0.50)
            )
            rej_2c = (
                (c2_h >= c2_st - tol)
                and (c2_c <= c2_st)
                and (c1_h <= c2_h)
                and (c1_h >= c1_st - tol * 1.5)
                and (c1_c < c1_o)
                and (c1_c < c2_c)
                and (c1_c < c1_st)
            )
            if rej_1c or rej_2c:
                rej_type = "1-Candle" if rej_1c else "2-Candle"
                rej_high = c1_h if rej_1c else max(c2_h, c1_h)
                rej_low = c1_l if rej_1c else min(c2_l, c1_l)
                sl_price = rej_high + sl_buf
                risk_pts = sl_price - c0_c
                st_dist = c0_st - c0_c
                confirm_color_ok = c0_c < c0_o
                broke_rej = c0_c < rej_low
                right_side_st = c0_c < c0_st
                if armed_side == "PE" and not state["armed_rej_seen"][name]:
                    state["armed_rej_seen"][name] = True
                    save_state()

                if not confirm_color_ok:
                    status = f" | PE SKIP ({c0_color} confirm candle)"
                elif not broke_rej:
                    status = f" | PE SKIP (Close {c0_c:.2f} >= RejL {rej_low:.2f})"
                elif not right_side_st:
                    status = " | PE SKIP (Close >= ST)"
                elif c0_body_ratio < MIN_BODY_RATIO:
                    status = f" | PE SKIP (Weak body {body_pct} < {int(MIN_BODY_RATIO * 100)}%)"
                elif not vol_ok:
                    status = f" | PE SKIP (Low vol {int(c0_v)} < {int(MIN_VOL_RATIO * avg_vol)})"
                elif blocked_reason:
                    missed_info = ("PE", f"{rej_type} valid, skipped ({blocked_reason})")
                    status = f" | PE MISSED ({blocked_reason})"
                elif risk_pts <= 0:
                    status = f" | PE SKIP (Invalid risk {risk_pts:.1f})"
                elif risk_pts > max_risk:
                    missed_info = ("PE", f"{rej_type} confirmed but Risk {risk_pts:.1f} > Max {max_risk:.0f}")
                    status = f" | PE MISSED (Risk {risk_pts:.1f} > {max_risk:.0f})"
                elif st_dist > max_st_dist:
                    missed_info = ("PE", f"{rej_type} confirmed but Extended {st_dist:.1f} > Max {max_st_dist:.0f}")
                    status = f" | PE MISSED (Extended {st_dist:.1f} > {max_st_dist:.0f})"
                else:
                    confirm_signal = "PE"
                    tp_price = c0_c - (risk_pts * RR_MULTIPLE)
                    status = f" | PE CONFIRM! ({rej_type})"

        # ---------- ARMED NEAR-MISS / DRIFT / TIMEOUT CHECK ----------
        if confirm_signal is None and missed_info is None and armed_side == side_lbl and c0_ts > armed_candle_ts:
            dist_0 = (c0_c - c0_st) if dir_1m == 1 else (c0_st - c0_c)
            min_gap = state["armed_min_gap"][name]
            near_miss_limit = max(tol * 2.5, 1.2 * atr0)
            bounce_away = dist_0 >= (min_gap + max(tol, 1.0 * atr0))
            elapsed_armed = c0_ts - armed_candle_ts

            if dist_0 > max_pre_dist and bounce_away and min_gap <= near_miss_limit:
                st_dist = dist_0
                missed_info = (
                    armed_side,
                    f"Near-miss bounce! Closest gap {min_gap:.1f} pts without ST touch, moved to {dist_0:.1f} pts",
                )
                status = f" | {armed_side} MISSED (Near-miss bounce)"
            elif dist_0 > max_pre_dist:
                cancel_info = (
                    armed_side,
                    f"Price moved away without touching ST (Gap {dist_0:.1f} > {max_pre_dist:.0f} pts)",
                )
                status = f" | {armed_side} CANCELLED (Moved away)"
            elif elapsed_armed >= PRE_ARM_VALID_MINUTES * 60:
                rej_note = "Rejection seen, confirmation failed" if state["armed_rej_seen"][name] else "No ST touch/rejection"
                cancel_info = (
                    armed_side,
                    f"{PRE_ARM_VALID_MINUTES}m window expired ({rej_note})",
                )
                status = f" | {armed_side} CANCELLED (Timeout {PRE_ARM_VALID_MINUTES}m)"

        # ---------- STAGE 1: ~5-Candle Advance PRE-ALERT ----------
        if (
            confirm_signal is None
            and missed_info is None
            and cancel_info is None
            and status == " | WAIT"
            and armed_side == ""
            and not blocked_reason
        ):
            dist_0 = (c0_c - c0_st) if dir_1m == 1 else (c0_st - c0_c)
            dist_1 = (c1_c - c1_st) if dir_1m == 1 else (c1_st - c1_c)
            dist_3 = (c3_c - c3_st) if dir_1m == 1 else (c3_st - c3_c)
            pre_cooldown_ok = (last_pre_ts == 0) or ((now_ts - last_pre_ts) >= PRE_COOLDOWN_MINUTES * 60)

            if dist_0 <= 0 or dist_1 <= 0 or dist_3 <= 0:
                status = f" | {side_lbl} WAIT (Near/across ST)"
            elif max_pre_dist <= min_pre_dist:
                status = f" | {side_lbl} WAIT (Low volatility ATR={atr0:.1f})"
            elif dist_0 <= min_pre_dist:
                status = f" | {side_lbl} NEAR ST (Gap={dist_0:.1f}, watching touch)"
            elif dist_0 > max_pre_dist:
                status = f" | {side_lbl} WAIT (Gap={dist_0:.1f} > PreMax {max_pre_dist:.0f})"
            else:
                approach_rate = (dist_3 - dist_0) / float(PRE_LOOKBACK_BARS)
                if approach_rate <= 0:
                    status = f" | {side_lbl} WAIT (Moving away, Gap={dist_0:.1f})"
                else:
                    eta_bars = dist_0 / approach_rate
                    not_bounced_away = dist_0 <= (dist_1 + 0.3 * atr0)
                    not_spike = c0_range <= (MAX_SPIKE_ATR_MULT * atr0)
                    if not not_spike:
                        status = f" | {side_lbl} PRE SKIP (Spike candle {c0_range:.1f})"
                    elif not not_bounced_away:
                        status = f" | {side_lbl} WAIT (Bouncing away, ETA={eta_bars:.1f}m)"
                    elif not (MIN_ETA_BARS <= eta_bars <= MAX_ETA_BARS):
                        status = f" | {side_lbl} WAIT (ETA={eta_bars:.1f}m, Gap={dist_0:.1f})"
                    elif not pre_cooldown_ok or c0_ts == last_pre_candle_ts:
                        status = f" | {side_lbl} WAIT (Pre-cooldown, ETA~{eta_bars:.1f}m)"
                    else:
                        pre_signal = side_lbl
                        st_dist = dist_0
                        status = f" | {side_lbl} PRE-ALERT! (ETA~{eta_bars:.1f}m)"
        elif (
            confirm_signal is None
            and missed_info is None
            and cancel_info is None
            and armed_side != ""
            and status == " | WAIT"
        ):
            elapsed_m = max(0, int((c0_ts - armed_candle_ts) // 60))
            status = f" | {armed_side} ARMED ({elapsed_m}/{PRE_ARM_VALID_MINUTES}m, MinGap={state['armed_min_gap'][name]:.1f})"

    print(
        f"[{c_time}] {name} ({info['code']}): Close={c0_c:.2f} [{c0_color}] "
        f"| 1mST={c0_st:.2f}({t1m_lbl}) 5mST={t5m_lbl} ATR={atr0:.1f} | Body={body_pct}{status}"
    )

    # ---------- SEND MESSAGE 1: PRE-ALERT ----------
    if pre_signal:
        strike_ref = suggest_otm_strike(c0_c, pre_signal, info["strike_step"], info["otm_offset"])
        eta_round = max(2, int(round(eta_bars)))
        msg = (
            f"🟡 <b>READY / PRE-ALERT (~{eta_round}m early) - {name} FUT ({pre_signal})</b>\n"
            f"Status: Pulling back toward 1m ST(10,3) | <b>1m & 5m {t1m_lbl}</b>\n"
            f"Contract: <code>{info['code']}</code> | Candle: {c_time}\n"
            f"1m Close: <b>{c0_c:.2f}</b> | 1m ST: <b>{c0_st:.2f}</b>\n"
            f"Gap to ST: <b>{st_dist:.1f} pts</b> | Speed: {approach_rate:.1f} pts/min\n"
            f"ETA to ST touch: <b>~{eta_bars:.1f} candles (~{eta_round} mins)</b>\n"
            f"Open Watchlist: <b>{strike_ref} {pre_signal}</b> <i>(verify Spot before order)</i>\n"
            f"<i>DON'T ENTER NOW — Chart open panni confirm/cancel/missed alert-ku wait pannunga!</i>"
        )
        if send_telegram(msg):
            state["last_pre_ts"][name] = now_ts
            state["last_pre_candle_ts"][name] = c0_ts
            state["armed_side"][name] = pre_signal
            state["armed_ts"][name] = now_ts
            state["armed_candle_ts"][name] = c0_ts
            state["armed_min_gap"][name] = st_dist
            state["armed_rej_seen"][name] = False
            save_state()
            print(f"{name} {pre_signal} PRE-ALERT Sent! (ETA ~{eta_bars:.1f}m)")

    # ---------- SEND MESSAGE 2: CONFIRMED ENTRY ----------
    elif confirm_signal:
        icon = "🟢" if confirm_signal == "CE" else "🔴"
        strike_ref = suggest_otm_strike(c0_c, confirm_signal, info["strike_step"], info["otm_offset"])
        vol_txt = f"{int(c0_v)} ({c0_v / avg_vol:.2f}x avg)" if avg_vol > 0 else "N/A"
        trigger_lvl = c0_h if confirm_signal == "CE" else c0_l
        msg = (
            f"{icon} <b>CONFIRMED ENTRY - {name} FUT ({confirm_signal})</b>\n"
            f"Setup: <b>{rej_type} ST Rejection</b> + 1m/5m {t1m_lbl}\n"
            f"Contract: <code>{info['code']}</code> | Candle: {c_time}\n"
            f"1m Close: <b>{c0_c:.2f}</b> (Body: {body_pct})\n"
            f"1m ST(10,3): <b>{c0_st:.2f}</b> (Dist: {st_dist:.1f} / Max {max_st_dist:.0f})\n"
            f"Volume: {vol_txt}\n"
            f"Entry: Next 1m breaks <b>{trigger_lvl:.2f}</b> (within {CONFIRM_VALID_MINUTES}m)\n"
            f"Hard SL (Fut): <b>{sl_price:.2f}</b> (Risk: {risk_pts:.1f} / Max {max_risk:.0f})\n"
            f"1:2 Target (Fut): <b>{tp_price:.2f}</b>\n"
            f"Near OTM Ref: <b>{strike_ref} {confirm_signal}</b> <i>(verify Spot before order)</i>\n"
            f"Alert #{count + 1}/{MAX_ALERTS_PER_DAY}"
        )
        if send_telegram(msg):
            state["alert_count"][name] = count + 1
            state["last_alert_ts"][name] = now_ts
            state["last_candle_ts"][name] = c0_ts
            clear_armed(name)
            state["pending_side"][name] = confirm_signal
            state["pending_ts"][name] = now_ts
            state["pending_candle_ts"][name] = c0_ts
            state["pending_trigger"][name] = trigger_lvl
            state["pending_sl"][name] = sl_price
            state["pending_tp"][name] = tp_price
            save_state()
            print(f"{name} ST-Reject {confirm_signal} CONFIRMED ENTRY Sent! ({count + 1}/{MAX_ALERTS_PER_DAY})")
        else:
            print(f"{name} {confirm_signal} Alert failed to send; will retry if next candle qualifies.")

    # ---------- SEND MESSAGE 4: MISSED ENTRY ----------
    elif missed_info:
        m_side, m_reason = missed_info
        missed_ok = (
            armed_side == m_side
            or (
                c0_ts != last_missed_candle_ts
                and (last_missed_ts == 0 or (now_ts - last_missed_ts) >= MISSED_COOLDOWN_MINS * 60)
            )
        )
        if missed_ok:
            msg = (
                f"🟠 <b>MISSED ENTRY - {name} FUT ({m_side})</b>\n"
                f"Contract: <code>{info['code']}</code> | Candle: {c_time}\n"
                f"Reason: <b>{m_reason}</b>\n"
                f"1m Close: <b>{c0_c:.2f}</b> | 1m ST: <b>{c0_st:.2f}</b> (Body: {body_pct})\n"
                f"<i>Don't chase late move — adutha fresh setup-ku wait pannunga!</i>"
            )
            if send_telegram(msg):
                state["last_missed_ts"][name] = now_ts
                state["last_missed_candle_ts"][name] = c0_ts
                if armed_side == m_side:
                    clear_armed(name)
                save_state()
                print(f"{name} {m_side} MISSED ENTRY Sent! ({m_reason})")

    # ---------- SEND MESSAGE 3: CANCELLED ----------
    elif cancel_info:
        c_side, c_reason = cancel_info
        msg = (
            f"⚪ <b>CANCELLED - {name} {c_side} PRE-ALERT</b>\n"
            f"Contract: <code>{info['code']}</code> | Candle: {c_time}\n"
            f"Reason: <b>{c_reason}</b>\n"
            f"1m Close: <b>{c0_c:.2f}</b> | 1m ST: <b>{c0_st:.2f}</b>\n"
            f"Don't take {c_side} entry."
        )
        if send_telegram(msg):
            clear_armed(name)
            save_state()
            print(f"{name} {c_side} CANCELLED Sent! ({c_reason})")
# --- ST PART 3 END ---


def check_scalp():
    now = datetime.now(IST)
    reset_if_new_day(now.date())
    hhmm = now.strftime("%H:%M")

    if hhmm < TRADING_START:
        print(f"[{hhmm}] Waiting for scalping window ({TRADING_START}-{TRADING_END})...")
        return
    if hhmm > TRADING_END:
        print(f"[{hhmm}] Scalping window closed ({TRADING_START}-{TRADING_END}). Waiting for next session...")
        return

    for name, info in get_indices(now.date()).items():
        evaluate_index(name, info)


def _normalize_expiry_names(raw_names):
    out = set()
    for x in raw_names:
        u = x.strip().upper()
        if u in ("NIFTY", "NIFTY 50", "NIFTY50"):
            out.add("NIFTY 50")
        elif u == "SENSEX":
            out.add("SENSEX")
        elif u:
            out.add(x.strip())
    return out


# --- GitHub Expiry-Only Filter (holiday-shift aware) ---
_orig_get_indices = get_indices
def get_indices(today):
    items = _orig_get_indices(today)
    env_exp = os.environ.get("ACTIVE_EXPIRIES")
    if env_exp is None:
        env_exp = os.environ.get("EXPIRY_INDICES")
    if env_exp is not None:
        active = _normalize_expiry_names(env_exp.split(","))
    else:
        try:
            import expiry_calendar as ec
            if hasattr(ec, "get_today_expiries"):
                active = _normalize_expiry_names(ec.get_today_expiries(today))
            elif hasattr(ec, "get_expiry_status"):
                st = ec.get_expiry_status(today)
                active = set()
                if st.get("nifty_expiry"):
                    active.add("NIFTY 50")
                if st.get("sensex_expiry"):
                    active.add("SENSEX")
            else:
                return items
        except ImportError:
            return items
    return {k: v for k, v in items.items() if k in active}
# -------------------------------------------------------

print("ST-Reject 4-Message Scanner Started (PRE / CONFIRM / CANCELLED / MISSED | SENSEX + NIFTY 50)...")
if not IND_ACCESS_TOKEN or not TG_BOT_TOKEN or not TG_CHAT_ID:
    print("⚠️ Missing env secrets in st_scalp_alert.py!")

while True:
    try:
        check_scalp()
    except Exception as e:
        print("Error:", e)
    now = datetime.now(IST)
    if IS_GITHUB and now.strftime("%H:%M") > TRADING_END:
        print(f"[{now.strftime('%H:%M')}] Scalping window closed. Exiting cleanly on GitHub Actions.")
        break
    wait_sec = (60 - now.second) + 3
    time.sleep(wait_sec)
# --- END OF ST_SCALP_ALERT.PY ---
