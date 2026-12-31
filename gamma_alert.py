import json
import os
import time
from datetime import date, datetime, timedelta, timezone

import pandas as pd
import requests

# ================= CONFIG =================
IND_ACCESS_TOKEN = os.environ.get("IND_ACCESS_TOKEN", "").strip()
TG_BOT_TOKEN     = os.environ.get("TG_BOT_TOKEN", "").strip()
TG_CHAT_ID       = os.environ.get("TG_CHAT_ID", "").strip()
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


def fetch_1m_candles(scrip_code, now):
    start = now.replace(hour=9, minute=15, second=0, microsecond=0)
    url = f"https://api.indstocks.com/market/historical/{API_INTERVAL}"
    headers = {"Authorization": IND_ACCESS_TOKEN}
