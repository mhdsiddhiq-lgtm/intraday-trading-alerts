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

MIN_BODY_RATIO = 0.60         # 60% strong candle body filter
ALLOW_PULLBACK_ALERT = True   # False = first breakout late-aanaal andha pakkam anru skip aagum
ORB_SLOTS = {"09:15", "09:20", "09:25", "09:30", "09:35", "09:40"}
IST = timezone(timedelta(hours=5, minutes=30))
STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fcr_state.json")
IS_GITHUB = os.environ.get("GITHUB_ACTIONS") == "true"
# ==========================================


def get_indices(today):
    # Dec 31, 2026 expiry-ku piragu thaanagave Jan 2027 SENSEX FUT-ku maarum
    sensex_code = "BFO_1145756" if today <= date(2026, 12, 31) else "BFO_1172959"
    return {
        "SENSEX":   {"code": sensex_code, "buffer": 15.0, "max_dist": 200.0},
        "NIFTY 50": {"code": "NFO_54749", "buffer": 5.0,  "max_dist": 60.0},
    }


def default_flags():
    return {
        "SENSEX":   {"CE": False, "PE": False},
        "NIFTY 50": {"CE": False, "PE": False},
    }


def load_state(today):
    today_str = today.isoformat()
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            if data.get("date") == today_str:
                a = default_flags()
                l = default_flags()
                for name in a:
                    for side in ("CE", "PE"):
                        a[name][side] = bool(data.get("alerted", {}).get(name, {}).get(side, False))
                        l[name][side] = bool(data.get("locked", {}).get(name, {}).get(side, False))
                return a, l
        except (json.JSONDecodeError, OSError, TypeError, ValueError) as e:
            print("State load warning:", e)
    return default_flags(), default_flags()


def save_state(today):
    payload = {
        "date": today.isoformat(),
        "alerted": alerted,
        "locked": locked,
    }
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2)
    except OSError as e:
        print("State save warning:", e)


current_day = datetime.now(IST).date()
alerted, locked = load_state(current_day)
orb_printed = {"SENSEX": False, "NIFTY 50": False}


def reset_if_new_day(today):
    global current_day, alerted, locked, orb_printed
    if today != current_day:
        current_day = today
        alerted = default_flags()
        locked = default_flags()
        orb_printed = {"SENSEX": False, "NIFTY 50": False}
        save_state(today)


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

def print_orb_candles(name, code, first_30m, orb_high, orb_low):
    print(f"\n--- {name} ({code}) ORB ({len(first_30m)}/6) ---")
    for _, row in first_30m.iterrows():
        t = row["dt"].strftime("%H:%M")
        print(f"{t} | O={row['open']:.2f} H={row['high']:.2f}")
        print(f"        L={row['low']:.2f} C={row['close']:.2f} V={int(row['volume'])}")
    print(f"ORB H={orb_high:.2f} | L={orb_low:.2f} | R={orb_high - orb_low:.2f}\n")


def fetch_5m_candles(scrip_code, now):
    if not IND_ACCESS_TOKEN:
        print(f"API Auth Error for {scrip_code}: IND_ACCESS_TOKEN is missing!")
        return None
    start = now.replace(hour=9, minute=15, second=0, microsecond=0)
    url = "https://api.indstocks.com/market/historical/5minute"
    headers = {
        "Authorization": IND_ACCESS_TOKEN,
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "Accept": "application/json",
    }
    params = {
        "scrip-codes": scrip_code,
        "start_time": int(start.timestamp() * 1000),
        "end_time": int(now.timestamp() * 1000),
    }
    r = requests.get(url, headers=headers, params=params, timeout=10)
    if r.status_code in (401, 403):
        srv = r.headers.get("server", "unknown")
        print(f"API Error ({r.status_code}) for {scrip_code} [Server: {srv}]: {r.text[:300]}")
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
# --- PART 2 END ---

def check_fcr():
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

    for name, info in get_indices(now.date()).items():
        df = None
        df_done = pd.DataFrame()
        for attempt in range(3):
            req_now = datetime.now(IST)
            df = fetch_5m_candles(info["code"], req_now)
            if df is not None:
                df_done = df[df["time"] + 300 <= int(req_now.timestamp())]
                if not df_done.empty and int(df_done.iloc[-1]["time"]) >= expected_ts:
                    break
            if attempt < 2 and req_now.minute % 5 == 0 and req_now.second < 25:
                time.sleep(2)
            else:
                break

        if df is None or df_done.empty:
            print(f"[{now.strftime('%H:%M')}] {name} ({info['code']}): Waiting for data...")
            continue

        first_30m = df_done[df_done["dt"].dt.strftime("%H:%M").isin(ORB_SLOTS)]
        if len(first_30m) == 0:
            print(f"[{now.strftime('%H:%M')}] {name} ({info['code']}): Waiting for 30m ORB data...")
            continue

        orb_high = float(first_30m["high"].max())
        orb_low  = float(first_30m["low"].min())

        # 6 ORB candles-oda Exact OHLC-a oru thadavai mattum print pannum
        if not orb_printed[name]:
            print_orb_candles(name, info["code"], first_30m, orb_high, orb_low)
            if len(first_30m) == 6 or now.hour >= 10:
                orb_printed[name] = True

        c0 = df_done.iloc[-1]
        if c0["dt"].strftime("%H:%M") < "09:45":
            continue

        c_open  = float(c0["open"])
        c_high  = float(c0["high"])
        c_low   = float(c0["low"])
        c_close = float(c0["close"])

        candle_range = c_high - c_low
        body_ratio = abs(c_close - c_open) / candle_range if candle_range > 0 else 0.0
        candle_color = "GREEN" if c_close > c_open else ("RED" if c_close < c_open else "DOJI")
        body_pct = f"{body_ratio * 100:.1f}%"

        buf = info["buffer"]
        max_dist = info["max_dist"]
        ce_dist = c_close - orb_high
        pe_dist = orb_low - c_close
        c_time = c0["dt"].strftime("%H:%M")

        newly_locked_ce = (not ALLOW_PULLBACK_ALERT) and (ce_dist > max_dist) and (not alerted[name]["CE"]) and (not locked[name]["CE"])
        newly_locked_pe = (not ALLOW_PULLBACK_ALERT) and (pe_dist > max_dist) and (not alerted[name]["PE"]) and (not locked[name]["PE"])

        status = " | INSIDE ORB"
        if ce_dist > 0:
            if alerted[name]["CE"]:
                status = " | CE DONE (Already alerted)"
            elif locked[name]["CE"]:
                status = " | CE LOCKED (First breakout was late)"
            elif ce_dist > max_dist:
                tag = ", now locked" if newly_locked_ce else ""
                status = f" | CE SKIP (Late +{ce_dist:.1f} > {max_dist:.0f}{tag})"
            elif ce_dist <= buf:
                status = f" | CE SKIP (Buffer +{ce_dist:.1f} <= {buf:.0f})"
            elif c_close <= c_open:
                status = f" | CE SKIP ({candle_color} candle)"
            elif body_ratio < MIN_BODY_RATIO:
                status = f" | CE SKIP (Weak body {body_pct} < {int(MIN_BODY_RATIO * 100)}%)"
            else:
                status = " | CE SIGNAL!"
        elif pe_dist > 0:
            if alerted[name]["PE"]:
                status = " | PE DONE (Already alerted)"
            elif locked[name]["PE"]:
                status = " | PE LOCKED (First breakout was late)"
            elif pe_dist > max_dist:
                tag = ", now locked" if newly_locked_pe else ""
                status = f" | PE SKIP (Late -{pe_dist:.1f} > {max_dist:.0f}{tag})"
            elif pe_dist <= buf:
                status = f" | PE SKIP (Buffer -{pe_dist:.1f} <= {buf:.0f})"
            elif c_close >= c_open:
                status = f" | PE SKIP ({candle_color} candle)"
            elif body_ratio < MIN_BODY_RATIO:
                status = f" | PE SKIP (Weak body {body_pct} < {int(MIN_BODY_RATIO * 100)}%)"
            else:
                status = " | PE SIGNAL!"

        print(
            f"[{c_time}] {name} ({info['code']}): Close={c_close:.2f} [{candle_color}] "
            f"| ORB({len(first_30m)}/6) H={orb_high:.2f} L={orb_low:.2f} | Body={body_pct}{status}"
        )

        if newly_locked_ce:
            locked[name]["CE"] = True
            save_state(now.date())
        if newly_locked_pe:
            locked[name]["PE"] = True
            save_state(now.date())

        # Strong CE Breakout (buffer < distance <= max_dist + Green 60% Body)
        if (
            (buf < ce_dist <= max_dist)
            and (c_close > c_open)
            and (body_ratio >= MIN_BODY_RATIO)
            and not alerted[name]["CE"]
            and not locked[name]["CE"]
        ):
            msg = (
                f"🟢 <b>FCR STRONG BREAKOUT - {name} FUT (CE)</b>\n"
                f"Contract: <code>{info['code']}</code> | Candle: {c_time}\n"
                f"5m Close: <b>{c_close:.2f}</b> (Body: {body_pct})\n"
                f"30m High: <b>{orb_high:.2f}</b> (+{ce_dist:.2f} / Max {max_dist:.0f})\n"
                f"Tight SL (Candle Low): <b>{c_low:.2f}</b>\n"
                f"Entry: Next candle breaks {c_high:.2f}"
            )
            if send_telegram(msg):
                alerted[name]["CE"] = True
                save_state(now.date())
                print(f"{name} FCR Strong CE Alert Sent!")
            else:
                print(f"{name} CE Alert failed to send; will retry if next candle stays valid.")

        # Strong PE Breakdown (buffer < distance <= max_dist + Red 60% Body)
        if (
            (buf < pe_dist <= max_dist)
            and (c_close < c_open)
            and (body_ratio >= MIN_BODY_RATIO)
            and not alerted[name]["PE"]
            and not locked[name]["PE"]
        ):
            msg = (
                f"🔴 <b>FCR STRONG BREAKDOWN - {name} FUT (PE)</b>\n"
                f"Contract: <code>{info['code']}</code> | Candle: {c_time}\n"
                f"5m Close: <b>{c_close:.2f}</b> (Body: {body_pct})\n"
                f"30m Low: <b>{orb_low:.2f}</b> (-{pe_dist:.2f} / Max {max_dist:.0f})\n"
                f"Tight SL (Candle High): <b>{c_high:.2f}</b>\n"
                f"Entry: Next candle breaks {c_low:.2f}"
            )
            if send_telegram(msg):
                alerted[name]["PE"] = True
                save_state(now.date())
                print(f"{name} FCR Strong PE Alert Sent!")
            else:
                print(f"{name} PE Alert failed to send; will retry if next candle stays valid.")


print(f"🚀 FCR Live Futures Scanner Started (Pullback={ALLOW_PULLBACK_ALERT}, State={STATE_FILE})...")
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
        check_fcr()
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


