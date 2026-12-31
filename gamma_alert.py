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
API_INTERVAL = "1minute"

# Auto-filter: Tuesday = NIFTY 50 (1), Thursday = SENSEX (3)
# Set False if a market holiday shifts expiry to a different weekday
ONLY_EXPIRY_DAY = False

# Prime Gamma Blast Window (no new watches/entries after 14:55)
TRADING_START = "13:15"
TRADING_END   = "14:55"

# Squeeze & Breakout Filters
SQUEEZE_BARS        = 30    # Prior 30 x 1m candles define the squeeze box
MIN_1M_BARS         = 65    # Minimum bars for ATR baseline + squeeze box
ATR_PERIOD          = 10
ATR_SQUEEZE_FACTOR  = 0.90  # Box avg ATR <= 90% of session median ATR
MIN_BODY_RATIO      = 0.60  # Breakout candle body >= 60%
MIN_VOL_RATIO       = 1.80  # Breakout volume >= 1.8x avg(20)

# Post-Confirmation Calm Window (2 to 6 minutes after confirmation)
WATCH_VALID_MINUTES         = 25
MIN_WAIT_AFTER_CONFIRM_MINS = 2  # Wait at least 2 full mins after breakout close
MAX_ENTRY_WINDOW_MINS       = 6  # Calm entry tracking window (2–6 mins)

# Risk & Overtrading Guards
MAX_TRADES_PER_DAY = 2      # Max actionable ENTRY READY alerts per day
COOLDOWN_MINUTES   = 20     # Cooldown after an actionable entry window
RR_MULTIPLE        = 2.0    # 1:2 Futures target reference

IST = timezone(timedelta(hours=5, minutes=30))
STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "gamma_state.json")
IS_GITHUB = os.environ.get("GITHUB_ACTIONS") == "true"
# ==========================================


def get_indices(today):
    # Dec 31, 2026 expiry-ku piragu thaanagave Jan 2027 SENSEX FUT-ku maarum
    sensex_code = "BFO_1145756" if today <= date(2026, 12, 31) else "BFO_1172959"
    return {
        "NIFTY 50": {
            "code": "NFO_54749",
            "expiry_weekday": 1,     # Tuesday
            "max_box_range": 45.0,   # Max 30m squeeze height (pts)
            "break_buf": 3.0,        # Close beyond box edge
            "sl_buf": 4.0,           # Buffer beyond box midpoint SL
            "chase_pts": 15.0,       # Max safe distance past broken edge
            "max_risk": 35.0,        # Max Futures risk (pts)
            "round_step": 100,       # Major OI strike interval
            "key_tol": 20.0,         # Proximity to Round / Day / ORB level
            "strike_step": 50,
            "otm_offset": 100,       # Near-OTM ref (~100 pts)
        },
        "SENSEX": {
            "code": sensex_code,
            "expiry_weekday": 3,     # Thursday
            "max_box_range": 140.0,
            "break_buf": 10.0,
            "sl_buf": 10.0,
            "chase_pts": 45.0,
            "max_risk": 105.0,
            "round_step": 500,
            "key_tol": 75.0,
            "strike_step": 100,
            "otm_offset": 200,       # Near-OTM ref (~200 pts)
        },
    }


def default_idx_state():
    return {
        "trade_count": 0,
        "last_proc_ts": 0,
        "cooldown_until_ts": 0,
        "phase": "IDLE",         # IDLE -> WATCHING -> CONFIRMED -> IDLE
        "side": "",
        "box_high": 0.0,
        "box_low": 0.0,
        "box_mid": 0.0,
        "key_label": "",
        "watch_ts": 0,
        "confirm_ts": 0,
        "confirm_edge": 0.0,
        "confirm_close": 0.0,
        "sl_lvl": 0.0,
        "tp_lvl": 0.0,
        "risk_pts": 0.0,
        "retest_seen": False,
        "entry_ready_sent": False,
    }


def default_state(today):
    return {
        "date": today.isoformat(),
        "indices": {
            "NIFTY 50": default_idx_state(),
            "SENSEX": default_idx_state(),
        },
    }


def load_state(today):
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            if data.get("date") == today.isoformat():
                st = default_state(today)
                for name in st["indices"]:
                    saved = data.get("indices", {}).get(name, {})
                    for k, v in st["indices"][name].items():
                        if k in saved:
                            st["indices"][name][k] = type(v)(saved[k])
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


def reset_idx_phase(s):
    s["phase"] = "IDLE"
    s["side"] = ""
    s["box_high"] = 0.0
    s["box_low"] = 0.0
    s["box_mid"] = 0.0
    s["key_label"] = ""
    s["watch_ts"] = 0
    s["confirm_ts"] = 0
    s["confirm_edge"] = 0.0
    s["confirm_close"] = 0.0
    s["sl_lvl"] = 0.0
    s["tp_lvl"] = 0.0
    s["risk_pts"] = 0.0
    s["retest_seen"] = False
    s["entry_ready_sent"] = False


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
# --- GAMMA PART 1 END ---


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
        print(f"API 404 for {url}: check API_INTERVAL ('{API_INTERVAL}')!")
        return None
    r.raise_for_status()
    res = r.json()
    data = res.get("data") or {}
    inst_data = data.get(scrip_code) if isinstance(data, dict) else None
    candles = inst_data.get("candles", []) if isinstance(inst_data, dict) else []
    if not candles:
        return None

    df = pd.DataFrame(candles).rename(columns={
        "ts": "time", "o": "open", "h": "high",
        "l": "low", "c": "close", "v": "volume",
    })
    for col in ["open", "high", "low", "close"]:
        df[col] = df[col].astype(float)
    df["volume"] = df["volume"].fillna(0).astype(float) if "volume" in df.columns else 0.0
    df["time"] = df["time"].astype(int)
    df["dt"] = pd.to_datetime(df["time"], unit="s", utc=True).dt.tz_convert(IST)
    df = df[df["dt"].dt.date == now.date()]
    df = df[df["dt"].dt.strftime("%H:%M") <= "15:29"]
    df = df.sort_values("time").drop_duplicates(subset=["time"], keep="last").reset_index(drop=True)
    return df if not df.empty else None


def compute_atr(df, period=ATR_PERIOD):
    n = len(df)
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
    if n >= period:
        atr[period - 1] = sum(tr[:period]) / period
        for i in range(period, n):
            atr[i] = (atr[i - 1] * (period - 1) + tr[i]) / period
    out = df.copy()
    out["atr"] = atr
    return out


def find_key_label(box_high, box_low, orb_h, orb_l, prior_h, prior_l, round_step, key_tol):
    candidates = []
    rh = round(box_high / round_step) * round_step
    rl = round(box_low / round_step) * round_step
    for lbl, lvl in (
        (f"Round {int(rh)}", rh),
        (f"Round {int(rl)}", rl),
        (f"30m ORB H ({orb_h:.1f})", orb_h),
        (f"30m ORB L ({orb_l:.1f})", orb_l),
        (f"Prior Day H ({prior_h:.1f})", prior_h),
        (f"Prior Day L ({prior_l:.1f})", prior_l),
    ):
        dist = min(abs(box_high - lvl), abs(box_low - lvl))
        if dist <= key_tol:
            candidates.append((dist, lbl))
    if not candidates:
        return ""
    candidates.sort(key=lambda x: x[0])
    return candidates[0][1]


def suggest_otm_strike(price, side, step, offset):
    atm = round(price / step) * step
    return int(atm + offset) if side == "CE" else int(atm - offset)
# --- GAMMA PART 2 END ---


def evaluate_index(name, info, allow_new_watch):
    s = state["indices"][name]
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
        print(f"[{req_now.strftime('%H:%M')}] {name}: Waiting for 1m data ({len(df_done)}/{MIN_1M_BARS})...")
        return

    df_done = compute_atr(df_done)
    c0 = df_done.iloc[-1]
    c0_ts = int(c0["time"])
    if c0_ts <= s["last_proc_ts"]:
        return

    c_time = c0["dt"].strftime("%H:%M")
    c0_o, c0_h, c0_l, c0_c, c0_v = (
        float(c0["open"]), float(c0["high"]), float(c0["low"]),
        float(c0["close"]), float(c0["volume"]),
    )
    atr0 = float(c0["atr"]) if pd.notna(c0["atr"]) else 0.0
    c0_range = c0_h - c0_l
    body_ratio = abs(c0_c - c0_o) / c0_range if c0_range > 0 else 0.0
    body_pct = f"{body_ratio * 100:.1f}%"
    c0_color = "GREEN" if c0_c > c0_o else ("RED" if c0_c < c0_o else "DOJI")

    avg_vol = float(df_done["volume"].iloc[-21:-1].mean())
    vol_ok = (avg_vol <= 0) or (c0_v >= MIN_VOL_RATIO * avg_vol)
    vol_txt = f"{c0_v / avg_vol:.2f}x avg" if avg_vol > 0 else "N/A"
    now_ts = int(req_now.timestamp())

    # Current rolling squeeze box (strictly prior 30 bars)
    box_bars = df_done.iloc[-(SQUEEZE_BARS + 1):-1]
    cur_box_h = float(box_bars["high"].max())
    cur_box_l = float(box_bars["low"].min())
    cur_box_r = cur_box_h - cur_box_l
    cur_box_m = (cur_box_h + cur_box_l) / 2.0
    avg_atr_box = float(box_bars["atr"].dropna().mean()) if box_bars["atr"].notna().any() else 0.0
    med_atr_all = float(df_done["atr"].iloc[:-1].dropna().median()) if df_done["atr"].iloc[:-1].notna().any() else 0.0

    orb_bars = df_done[df_done["dt"].dt.strftime("%H:%M") <= "09:44"]
    orb_h = float(orb_bars["high"].max()) if not orb_bars.empty else cur_box_h
    orb_l = float(orb_bars["low"].min()) if not orb_bars.empty else cur_box_l
    prior_bars = df_done.iloc[:-(SQUEEZE_BARS + 1)]
    prior_h = float(prior_bars["high"].max())
    prior_l = float(prior_bars["low"].min())

    key_label = find_key_label(
        cur_box_h, cur_box_l, orb_h, orb_l, prior_h, prior_l,
        info["round_step"], info["key_tol"],
    )
    box_tight = cur_box_r <= info["max_box_range"]
    atr_squeezed = (med_atr_all > 0) and (avg_atr_box <= med_atr_all * ATR_SQUEEZE_FACTOR)

    # ---------- PHASE 2: CONFIRMED (2–6 Min Calm Entry Window) ----------
    if s["phase"] == "CONFIRMED":
        side = s["side"]
        edge = s["confirm_edge"]
        sl_lvl = s["sl_lvl"]
        tp_lvl = s["tp_lvl"]
        elapsed_m = max(0, (c0_ts - s["confirm_ts"]) // 60)
        retest_tol = max(info["sl_buf"] * 1.5, 0.25 * atr0)
        sl_hit = (c0_l <= sl_lvl) if side == "CE" else (c0_h >= sl_lvl)
        closed_inside = (c0_c < edge - info["sl_buf"]) if side == "CE" else (c0_c > edge + info["sl_buf"])
        ran_away = (
            (c0_c > edge + info["chase_pts"] * 1.4 or c0_h >= tp_lvl)
            if side == "CE"
            else (c0_c < edge - info["chase_pts"] * 1.4 or c0_l <= tp_lvl)
        )
        touched_edge = (c0_l <= edge + retest_tol) if side == "CE" else (c0_h >= edge - retest_tol)

        if touched_edge and not s["retest_seen"]:
            s["retest_seen"] = True

        if sl_hit:
            was_ready = s["entry_ready_sent"]
            note = "SL hit after Entry Ready — exit if filled!" if was_ready else "Fakeout: SL hit during wait window — skip trade."
            msg = (
                f"⚪ <b>CANCELLED - {name} {side} GAMMA SETUP</b>\n"
                f"Contract: <code>{info['code']}</code> | Candle: {c_time} ({elapsed_m}m post-confirm)\n"
                f"Reason: <b>Hard SL ({sl_lvl:.2f}) hit</b> | Close: {c0_c:.2f}\n"
                f"<i>{note}</i>"
            )
            if not send_telegram(msg):
                return
            reset_idx_phase(s)
            s["cooldown_until_ts"] = now_ts + (COOLDOWN_MINUTES * 60 if was_ready else 300)
            s["last_proc_ts"] = c0_ts
            save_state()
            print(f"[{c_time}] {name}: {side} CANCELLED (SL hit at {elapsed_m}m)")
            return

        if closed_inside and not s["entry_ready_sent"]:
            msg = (
                f"⚪ <b>CANCELLED - {name} {side} GAMMA SETUP</b>\n"
                f"Contract: <code>{info['code']}</code> | Candle: {c_time} ({elapsed_m}m post-confirm)\n"
                f"Reason: <b>Closed back inside squeeze box (Edge {edge:.2f})</b>\n"
                f"1m Close: <b>{c0_c:.2f}</b> | Stay out."
            )
            if not send_telegram(msg):
                return
            reset_idx_phase(s)
            s["cooldown_until_ts"] = now_ts + 300
            s["last_proc_ts"] = c0_ts
            save_state()
            print(f"[{c_time}] {name}: {side} CANCELLED (Closed back inside box)")
            return

        if ran_away:
            if not s["entry_ready_sent"]:
                msg = (
                    f"🟠 <b>MISSED ENTRY - {name} {side} (VERTICAL SPIKE)</b>\n"
                    f"Contract: <code>{info['code']}</code> | Candle: {c_time} ({elapsed_m}m post-confirm)\n"
                    f"Box Edge: <b>{edge:.2f}</b> | Now Close: <b>{c0_c:.2f}</b>\n"
                    f"1:2 Target: <b>{tp_lvl:.2f}</b>\n"
                    f"<i>Spiked without calm hold/retest — DO NOT CHASE!</i>"
                )
                if not send_telegram(msg):
                    return
                print(f"[{c_time}] {name}: {side} MISSED ENTRY (Vertical spike)")
            else:
                print(f"[{c_time}] {name}: {side} target/extension reached after Entry Ready.")
            reset_idx_phase(s)
            s["cooldown_until_ts"] = now_ts + (COOLDOWN_MINUTES * 60)
            s["last_proc_ts"] = c0_ts
            save_state()
            return

        safe_hold = (
            (edge < c0_c <= edge + info["chase_pts"])
            if side == "CE"
            else (edge > c0_c >= edge - info["chase_pts"])
        )
        cur_risk = (c0_c - sl_lvl) if side == "CE" else (sl_lvl - c0_c)

        if (not s["entry_ready_sent"]) and elapsed_m >= MIN_WAIT_AFTER_CONFIRM_MINS and safe_hold and (0 < cur_risk <= info["max_risk"]):
            icon = "🟢" if side == "CE" else "🔴"
            hold_type = "Clean Retest Hold" if s["retest_seen"] else "Tight Base Hold"
            mins_left = max(0, MAX_ENTRY_WINDOW_MINS - elapsed_m)
            strike_ref = suggest_otm_strike(c0_c, side, info["strike_step"], info["otm_offset"])
            cur_tp = c0_c + cur_risk * RR_MULTIPLE if side == "CE" else c0_c - cur_risk * RR_MULTIPLE
            msg = (
                f"{icon} <b>ENTRY READY ({elapsed_m}m post-confirm) - {name} {side}</b>\n"
                f"Setup: <b>{hold_type}</b> outside {edge:.2f}\n"
                f"Contract: <code>{info['code']}</code> | Candle: {c_time}\n"
                f"1m Close: <b>{c0_c:.2f}</b> (Body: {body_pct})\n"
                f"Hard SL (Fut): <b>{sl_lvl:.2f}</b> (Risk: {cur_risk:.1f} / Max {info['max_risk']:.0f})\n"
                f"1:2 Target (Fut): <b>{cur_tp:.2f}</b> | Option SL: <b>25–30%</b>\n"
                f"Near-OTM Ref: <b>{strike_ref} {side}</b> <i>(verify Spot & OI unwinding!)</i>\n"
                f"Window left: <b>~{mins_left} mins</b> | Alert #{s['trade_count'] + 1}/{MAX_TRADES_PER_DAY}"
            )
            if not send_telegram(msg):
                return
            s["entry_ready_sent"] = True
            s["trade_count"] += 1
            s["last_proc_ts"] = c0_ts
            save_state()
            print(f"[{c_time}] {name}: {side} ENTRY READY Sent! ({hold_type}, {elapsed_m}m)")
            return

        if elapsed_m >= MAX_ENTRY_WINDOW_MINS:
            was_ready = s["entry_ready_sent"]
            if not was_ready:
                msg = (
                    f"⚪ <b>CANCELLED - {name} {side} GAMMA SETUP</b>\n"
                    f"Contract: <code>{info['code']}</code> | Candle: {c_time}\n"
                    f"Reason: <b>{MAX_ENTRY_WINDOW_MINS}m post-confirm window expired without safe hold</b>\n"
                    f"Close: <b>{c0_c:.2f}</b> | Skip this trade."
                )
                if not send_telegram(msg):
                    return
                print(f"[{c_time}] {name}: {side} CANCELLED (Window expired)")
            else:
                print(f"[{c_time}] {name}: {side} entry window closed cleanly.")
            reset_idx_phase(s)
            s["cooldown_until_ts"] = now_ts + (COOLDOWN_MINUTES * 60 if was_ready else 300)
            s["last_proc_ts"] = c0_ts
            save_state()
            return

        print(
            f"[{c_time}] {name}: Close={c0_c:.2f} [{c0_color}] | {side} CONFIRM WINDOW "
            f"{elapsed_m}/{MAX_ENTRY_WINDOW_MINS}m (Edge={edge:.2f}, Ready={s['entry_ready_sent']}, Retest={s['retest_seen']})"
        )
        s["last_proc_ts"] = c0_ts
        save_state()
        return

    # ---------- PHASE 1: WATCHING (Waiting for Squeeze Breakout Close) ----------
    if s["phase"] == "WATCHING":
        bh, bl, bm = s["box_high"], s["box_low"], s["box_mid"]
        elapsed_w = max(0, (c0_ts - s["watch_ts"]) // 60)
        ce_raw = c0_c > bh + info["break_buf"]
        pe_raw = c0_c < bl - info["break_buf"]

        b_side = ""
        if ce_raw and c0_c > c0_o and body_ratio >= MIN_BODY_RATIO and vol_ok:
            b_side = "CE"
        elif pe_raw and c0_c < c0_o and body_ratio >= MIN_BODY_RATIO and vol_ok:
            b_side = "PE"

        if b_side:
            edge = bh if b_side == "CE" else bl
            sl_lvl = (bm - info["sl_buf"]) if b_side == "CE" else (bm + info["sl_buf"])
            edge_dist = (c0_c - edge) if b_side == "CE" else (edge - c0_c)
            risk_pts = (c0_c - sl_lvl) if b_side == "CE" else (sl_lvl - c0_c)
            tp_lvl = (c0_c + risk_pts * RR_MULTIPLE) if b_side == "CE" else (c0_c - risk_pts * RR_MULTIPLE)

            if edge_dist > info["chase_pts"] or risk_pts > info["max_risk"] or risk_pts <= 0:
                msg = (
                    f"🟠 <b>MISSED ENTRY - {name} {b_side} (BREAKOUT TOO BIG)</b>\n"
                    f"Contract: <code>{info['code']}</code> | Candle: {c_time}\n"
                    f"Edge: <b>{edge:.2f}</b> | Close: <b>{c0_c:.2f}</b> (Dist: {edge_dist:.1f} / Max {info['chase_pts']:.0f})\n"
                    f"Risk to Mid-SL: <b>{risk_pts:.1f}</b> / Max {info['max_risk']:.0f}\n"
                    f"<i>First candle ran too far — DO NOT CHASE!</i>"
                )
                if not send_telegram(msg):
                    return
                reset_idx_phase(s)
                s["cooldown_until_ts"] = now_ts + 300
                s["last_proc_ts"] = c0_ts
                save_state()
                print(f"[{c_time}] {name}: {b_side} MISSED ENTRY (Breakout too big)")
                return

            strike_ref = suggest_otm_strike(c0_c, b_side, info["strike_step"], info["otm_offset"])
            msg = (
                f"🔵 <b>GAMMA CONFIRM - {name} {b_side} BREAKOUT</b>\n"
                f"Key Level: <b>{s['key_label']}</b> | Box: {bl:.2f}–{bh:.2f}\n"
                f"Contract: <code>{info['code']}</code> | Candle: {c_time}\n"
                f"1m Close: <b>{c0_c:.2f}</b> (Body: {body_pct} | Vol: {vol_txt})\n"
                f"Mid-Box SL: <b>{sl_lvl:.2f}</b> (Risk: {risk_pts:.1f} / Max {info['max_risk']:.0f})\n"
                f"Watchlist Strike: <b>{strike_ref} {b_side}</b>\n"
                f"<i>HOLD ON! Starting <b>{MIN_WAIT_AFTER_CONFIRM_MINS}–{MAX_ENTRY_WINDOW_MINS}m calm window</b>.\n"
                f"Check OI unwinding in INDmoney/Navia now — wait for ENTRY READY / CANCELLED / MISSED!</i>"
            )
            if not send_telegram(msg):
                return
            s["phase"] = "CONFIRMED"
            s["side"] = b_side
            s["confirm_ts"] = c0_ts
            s["confirm_edge"] = edge
            s["confirm_close"] = c0_c
            s["sl_lvl"] = sl_lvl
            s["tp_lvl"] = tp_lvl
            s["risk_pts"] = risk_pts
            s["retest_seen"] = False
            s["entry_ready_sent"] = False
            s["last_proc_ts"] = c0_ts
            save_state()
            print(f"[{c_time}] {name}: {b_side} GAMMA CONFIRM Sent! (2–6m window started)")
            return

        if elapsed_w >= WATCH_VALID_MINUTES:
            msg = (
                f"⚪ <b>CANCELLED - {name} GAMMA WATCH</b>\n"
                f"Contract: <code>{info['code']}</code> | Candle: {c_time}\n"
                f"Reason: <b>No clean breakout within {WATCH_VALID_MINUTES} mins</b>\n"
                f"Box: {bl:.2f}–{bh:.2f} | Close: {c0_c:.2f}"
            )
            if not send_telegram(msg):
                return
            reset_idx_phase(s)
            s["cooldown_until_ts"] = now_ts + 300
            s["last_proc_ts"] = c0_ts
            save_state()
            print(f"[{c_time}] {name}: GAMMA WATCH CANCELLED (Timeout)")
            return

        note = "Weak/low-vol poke" if (ce_raw or pe_raw) else "Inside box"
        print(
            f"[{c_time}] {name}: Close={c0_c:.2f} [{c0_color}] | WATCHING {bl:.2f}-{bh:.2f} "
            f"({elapsed_w}/{WATCH_VALID_MINUTES}m) | Vol={vol_txt} Body={body_pct} | {note}"
        )
        s["last_proc_ts"] = c0_ts
        save_state()
        return

    # ---------- PHASE 0: IDLE (Detect Tight Squeeze Near Key Level) ----------
    if not allow_new_watch:
        s["last_proc_ts"] = c0_ts
        save_state()
        return
    if s["trade_count"] >= MAX_TRADES_PER_DAY:
        print(f"[{c_time}] {name}: Daily limit reached ({s['trade_count']}/{MAX_TRADES_PER_DAY}).")
        s["last_proc_ts"] = c0_ts
        save_state()
        return
    if now_ts < s["cooldown_until_ts"]:
        rem = int((s["cooldown_until_ts"] - now_ts) // 60) + 1
        print(f"[{c_time}] {name}: Cooldown active ({rem}m left).")
        s["last_proc_ts"] = c0_ts
        save_state()
        return

    inside_box = (cur_box_l <= c0_c <= cur_box_h)
    if box_tight and atr_squeezed and key_label and inside_box:
        msg = (
            f"🟡 <b>GAMMA WATCH (EARLY) - {name} FUT</b>\n"
            f"Status: <b>30m Squeeze Compression</b> near <b>{key_label}</b>\n"
            f"Contract: <code>{info['code']}</code> | Candle: {c_time}\n"
            f"Box: <b>{cur_box_l:.2f} – {cur_box_h:.2f}</b> (Range: {cur_box_r:.1f} / Max {info['max_box_range']:.0f})\n"
            f"ATR Squeeze: {avg_atr_box:.1f} vs Med {med_atr_all:.1f}\n"
            f"<i>Open INDmoney/Navia Option Chain & check OI wall!\n"
            f"DON'T ENTER NOW — wait for GAMMA CONFIRM + 2–6m ENTRY READY.</i>"
        )
        if not send_telegram(msg):
            return
        s["phase"] = "WATCHING"
        s["box_high"] = cur_box_h
        s["box_low"] = cur_box_l
        s["box_mid"] = cur_box_m
        s["key_label"] = key_label
        s["watch_ts"] = c0_ts
        s["last_proc_ts"] = c0_ts
        save_state()
        print(f"[{c_time}] {name}: GAMMA WATCH Sent! Box={cur_box_l:.2f}-{cur_box_h:.2f} ({key_label})")
        return

    reason_parts = []
    if not box_tight:
        reason_parts.append(f"Range {cur_box_r:.0f}>{info['max_box_range']:.0f}")
    if not atr_squeezed:
        reason_parts.append(f"ATR {avg_atr_box:.1f}/{med_atr_all:.1f}")
    if not key_label:
        reason_parts.append("No key lvl")
    if not inside_box:
        reason_parts.append("Outside box")
    print(f"[{c_time}] {name}: Close={c0_c:.2f} | IDLE ({', '.join(reason_parts)})")
    s["last_proc_ts"] = c0_ts
    save_state()
# --- GAMMA PART 3 END ---


def check_gamma():
    now = datetime.now(IST)
    today = now.date()
    reset_if_new_day(today)
    hhmm = now.strftime("%H:%M")

    active_confirmed = any(state["indices"][n]["phase"] == "CONFIRMED" for n in state["indices"])
    if hhmm < TRADING_START:
        print(f"[{hhmm}] Waiting for Gamma Blast window ({TRADING_START}-{TRADING_END})...")
        return
    if hhmm > TRADING_END and not (active_confirmed and hhmm <= "15:05"):
        print(f"[{hhmm}] Gamma window closed ({TRADING_START}-{TRADING_END}). Waiting for next session...")
        return

    weekday = today.weekday()
    ran_any = False
    for name, info in get_indices(today).items():
        if ONLY_EXPIRY_DAY and weekday != info["expiry_weekday"]:
            continue
        ran_any = True
        evaluate_index(name, info, allow_new_watch=(hhmm <= TRADING_END))

    if not ran_any:
        print(f"[{hhmm}] Today is not NIFTY (Tue) or SENSEX (Thu) expiry day. Standby...")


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

print(f"Gamma Blast 5-Message Scanner Started (ExpiryOnly={ONLY_EXPIRY_DAY} | Window={TRADING_START}-{TRADING_END})...")
if not IND_ACCESS_TOKEN or not TG_BOT_TOKEN or not TG_CHAT_ID:
    print("⚠️ Missing env secrets in gamma_alert.py!")

while True:
    try:
        check_gamma()
    except Exception as e:
        print("Error:", e)
    now = datetime.now(IST)
    hhmm = now.strftime("%H:%M")
    active_confirmed = any(state["indices"][n]["phase"] == "CONFIRMED" for n in state["indices"])
    if IS_GITHUB and hhmm > TRADING_END and not (active_confirmed and hhmm <= "15:05"):
        print(f"[{hhmm}] Gamma window closed. Exiting cleanly on GitHub Actions.")
        break
    wait_sec = (60 - now.second) + 3
    time.sleep(wait_sec)
# --- END OF GAMMA_ALERT.PY ---
