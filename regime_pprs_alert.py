import os
import sys
import requests
import numpy as np
import pandas as pd
import yfinance as yf
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")

TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()

INDICES = {
    "NIFTY 50": {"ticker": "^NSEI", "expiry_weekday": 1},     # Tuesday (Mon EOD -> Tue Expiry)
    "SENSEX": {"ticker": "^BSESN", "expiry_weekday": 3},      # Thursday (Wed EOD -> Thu Expiry)
    "BANK NIFTY": {"ticker": "^NSEBANK", "expiry_weekday": 1} # Monthly/Tue reference
}

VIX_TICKER = "^INDIAVIX"
GLOBAL_CUES = {
    "S&P 500 (US)": "^GSPC",
    "Nikkei 225 (JP)": "^N225"
}


def send_telegram(message: str):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        print("Telegram credentials missing! Printing message locally:\n")
        print(message)
        return
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": TELEGRAM_CHAT_ID,
        "text": message,
        "parse_mode": "HTML",
        "disable_web_page_preview": True
    }
    resp = requests.post(url, json=payload, timeout=15)
    if resp.status_code != 200:
        print(f"Telegram Error: {resp.status_code} - {resp.text}")
    else:
        print("Telegram alert sent successfully.")


def fetch_daily(ticker: str, period: str = "3mo") -> pd.DataFrame:
    df = yf.download(ticker, period=period, interval="1d", progress=False, auto_adjust=False)
    if df is None or df.empty:
        return pd.DataFrame()
    if isinstance(df.columns, pd.MultiIndex):
        df.columns = df.columns.get_level_values(0)
    df = df.dropna(subset=["Open", "High", "Low", "Close"]).copy()
    return df


def fetch_intraday(ticker: str) -> pd.DataFrame:
    df = yf.download(ticker, period="2d", interval="15m", progress=False, auto_adjust=False)
    if df is None or df.empty:
        return pd.DataFrame()
    if isinstance(df.columns, pd.MultiIndex):
        df.columns = df.columns.get_level_values(0)
    if df.index.tz is None:
        df.index = df.index.tz_localize("UTC").tz_convert(IST)
    else:
        df.index = df.index.tz_convert(IST)
    return df.dropna(subset=["Open", "High", "Low", "Close"]).copy()


def calc_indicators(df: pd.DataFrame) -> pd.DataFrame:
    df = df.copy()
    df["Range"] = df["High"] - df["Low"]
    df["Body"] = (df["Close"] - df["Open"]).abs()
    df["PctChg"] = df["Close"].pct_change() * 100

    prev_close = df["Close"].shift(1)
    tr = pd.concat([
        df["High"] - df["Low"],
        (df["High"] - prev_close).abs(),
        (df["Low"] - prev_close).abs()
    ], axis=1).max(axis=1)
    df["ATR14"] = tr.rolling(14).mean()

    sma20 = df["Close"].rolling(20).mean()
    std20 = df["Close"].rolling(20).std()
    df["BB_Width"] = (4 * std20) / sma20 * 100
    df["BB_Width_Min20"] = df["BB_Width"].rolling(20).min()
    df["NR7"] = df["Range"] <= df["Range"].rolling(7).min()
    return df


def calc_cpr(high: float, low: float, close: float):
    pivot = (high + low + close) / 3.0
    bc = (high + low) / 2.0
    tc = (pivot - bc) + pivot
    cpr_low = min(bc, tc)
    cpr_high = max(bc, tc)
    width_pct = abs(tc - bc) / close * 100.0
    return pivot, cpr_low, cpr_high, width_pct


def is_tomorrow_expiry(expiry_weekday: int, now_ist: datetime) -> bool:
    tomorrow = now_ist + timedelta(days=1)
    # Handle Friday -> Monday check if needed
    if tomorrow.weekday() == 5:  # Saturday -> Monday
        tomorrow += timedelta(days=2)
    return tomorrow.weekday() == expiry_weekday


def get_vix_info():
    vix_df = fetch_daily(VIX_TICKER, period="1mo")
    if len(vix_df) < 2:
        return None, None
    curr = float(vix_df["Close"].iloc[-1])
    prev = float(vix_df["Close"].iloc[-2])
    chg_pct = ((curr - prev) / prev) * 100.0
    return curr, chg_pct


def analyze_index_eod(name: str, meta: dict, vix_val, vix_chg, now_ist: datetime):
    df = fetch_daily(meta["ticker"], period="3mo")
    if len(df) < 25:
        return None
    df = calc_indicators(df)

    t0 = df.iloc[-1]  # Today
    t1 = df.iloc[-2]  # Yesterday
    t2 = df.iloc[-3]  # 2 days ago

    close = float(t0["Close"])
    high = float(t0["High"])
    low = float(t0["Low"])
    rng = float(t0["Range"])
    atr = float(t0["ATR14"]) if not np.isnan(t0["ATR14"]) else rng
    pct0 = float(t0["PctChg"])
    nr7 = bool(t0["NR7"])
    bb_squeeze = float(t0["BB_Width"]) <= float(t0["BB_Width_Min20"]) * 1.08

    pivot, cpr_low, cpr_high, cpr_width_pct = calc_cpr(high, low, close)
    exp_tmrw = is_tomorrow_expiry(meta["expiry_weekday"], now_ist)

    alerts = []

    # ---------------------------------------------------------
    # PHASE 1: BIG MOVE RADAR (Pre-Explosion / Volatility Coil)
    # ---------------------------------------------------------
    phase1_reasons = []
    if nr7 and bb_squeeze:
        phase1_reasons.append("NR7 + BB Squeeze (Pressure Cooker Coiling)")
    elif nr7:
        phase1_reasons.append("NR7 Narrowest 7-Day Range (Explosion Loading)")

    if vix_chg is not None and vix_chg >= 8.0 and abs(pct0) <= 0.7:
        phase1_reasons.append(f"Silent VIX Jump (+{vix_chg:.1f}%) — Smart Money Hedging!")

    # Strong Marubozu / Trend Acceleration
    close_pos = (close - low) / rng if rng > 0 else 0.5
    if rng >= 1.4 * atr and (close_pos >= 0.88 or close_pos <= 0.12):
        direction = "BULLISH BREAKOUT" if close_pos >= 0.88 else "BEARISH BREAKDOWN"
        phase1_reasons.append(f"Strong Momentum Close ({direction}, {rng/atr:.1f}x ATR)")

    if phase1_reasons:
        alerts.append(
            f"🚀 <b>[PHASE 1: BIG MOVE RADAR]</b>\n"
            f"• " + "\n• ".join(phase1_reasons) +
            f"\n• <i>Plan: நாளை 9:15–9:45 ORB (PDH {high:.0f} / PDL {low:.0f}) உடைக்கும் திசையில் ட்ரெண்ட் பிடிக்கவும்.</i>"
        )

    # ---------------------------------------------------------
    # PHASE 2: PPRS (Panic-Pause Reversal Scanner)
    # ---------------------------------------------------------
    for lag_label, panic_row in [("Yesterday (T-1)", t1), ("2 Days Ago (T-2)", t2)]:
        p_pct = float(panic_row["PctChg"])
        p_rng = float(panic_row["Range"])
        p_atr = float(panic_row["ATR14"]) if not np.isnan(panic_row["ATR14"]) else p_rng
        p_low = float(panic_row["Low"])
        p_high = float(panic_row["High"])

        is_big_crash = (p_pct <= -1.4) or (p_rng >= 1.7 * p_atr and float(panic_row["Close"]) < float(panic_row["Open"]))
        is_big_rally = (p_pct >= 1.4) or (p_rng >= 1.7 * p_atr and float(panic_row["Close"]) > float(panic_row["Open"]))
        is_pause_today = rng <= (0.55 * p_rng)

        if is_big_crash and is_pause_today and close >= p_low:
            tag = "🔥 HIGH-PRIORITY EXPIRY GAMMA BTST (CALL)" if exp_tmrw else "⚡ PPRS CALL REVERSAL WATCH"
            alerts.append(
                f"🔄 <b>[PHASE 2: PPRS] {tag}</b>\n"
                f"• Panic Crash {lag_label}: {p_pct:.2f}% (Range {p_rng:.0f} pts)\n"
                f"• Today's Pause: Compressed to {(rng/p_rng)*100:.0f}% & Low Held ({p_low:.0f})\n"
                f"• Expiry Tomorrow: <b>{'YES ✅' if exp_tmrw else 'No'}</b>\n"
                f"• <i>Plan: 1–2% ரிஸ்க்ல Cheap OTM CE (Spot+1.5% ~ {close*1.015:.0f} CE) பார்க்கலாம்.</i>"
            )
            break

        if is_big_rally and is_pause_today and close <= p_high:
            tag = "🔥 HIGH-PRIORITY EXPIRY GAMMA BTST (PUT)" if exp_tmrw else "⚡ PPRS PUT REVERSAL WATCH"
            alerts.append(
                f"🔄 <b>[PHASE 2: PPRS] {tag}</b>\n"
                f"• Panic Rally {lag_label}: +{p_pct:.2f}% (Range {p_rng:.0f} pts)\n"
                f"• Today's Pause: Compressed to {(rng/p_rng)*100:.0f}% & High Held ({p_high:.0f})\n"
                f"• Expiry Tomorrow: <b>{'YES ✅' if exp_tmrw else 'No'}</b>\n"
                f"• <i>Plan: 1–2% ரிஸ்க்ல Cheap OTM PE (Spot-1.5% ~ {close*0.985:.0f} PE) பார்க்கலாம்.</i>"
            )
            break

    # ---------------------------------------------------------
    # PHASE 3: SIDEWAYS / THETA TRAP FORECAST
    # ---------------------------------------------------------
    inside_bar = (high <= float(t1["High"])) and (low >= float(t1["Low"]))
    low_vix = (vix_val is not None and vix_val <= 14.5 and (vix_chg is None or vix_chg <= 2.0))
    wide_cpr = cpr_width_pct >= 0.45

    if wide_cpr or (inside_bar and low_vix and not phase1_reasons):
        reasons = []
        if wide_cpr:
            reasons.append(f"Wide CPR Tomorrow ({cpr_width_pct:.2f}% | Zone: {cpr_low:.0f}–{cpr_high:.0f})")
        if low_vix:
            reasons.append(f"Low/Calm India VIX ({vix_val:.2f})")
        if inside_bar:
            reasons.append("Inside Day Consolidation")
        alerts.append(
            f"😴 <b>[PHASE 3: SIDEWAYS / THETA TRAP]</b>\n"
            f"• " + "\n• ".join(reasons) +
            f"\n• <i>Plan: நாளை Option Buying-ல கவனமா இருங்க; CPR-க்கு உள்ள மாட்டினா No-Trade!</i>"
        )

    if not alerts:
        alerts.append(
            f"📊 <b>Normal Market Regime</b> (Close: {close:.0f} | {pct0:+.2f}% | CPR Width: {cpr_width_pct:.2f}%)\n"
            f"• PDH: {high:.0f} | PDL: {low:.0f} | Pivot: {pivot:.0f}"
        )

    return f"<b>📌 {name}</b> (Spot: {close:.1f} | {pct0:+.2f}%)\n" + "\n\n".join(alerts)


def run_morning_scan(now_ist: datetime):
    vix_val, vix_chg = get_vix_info()
    lines = [f"🌅 <b>MORNING PRE-MARKET REGIME BRIEF</b>\n🕒 {now_ist.strftime('%d %b %Y, %I:%M %p IST')}"]
    if vix_val is not None:
        lines.append(f"🌡️ India VIX: <b>{vix_val:.2f}</b> ({vix_chg:+.2f}%)")

    # Check Global Shock
    shock_notes = []
    for gname, gticker in GLOBAL_CUES.items():
        gdf = fetch_daily(gticker, period="10d")
        if len(gdf) >= 2:
            chg = (float(gdf["Close"].iloc[-1]) / float(gdf["Close"].iloc[-2]) - 1) * 100
            emoji = "🔥" if abs(chg) >= 1.2 else "🌐"
            shock_notes.append(f"{emoji} {gname}: <b>{chg:+.2f}%</b>")
            if abs(chg) >= 1.2:
                shock_notes.append("⚠️ <b>Global Shock Alert:</b> இன்று பெரிய Gap-Up/Gap-Down வாய்ப்பு அதிகம்!")
    if shock_notes:
        lines.append("\n".join(shock_notes))

    # Add Today's Key Levels (PDH, PDL, CPR)
    level_lines = []
    for name, meta in INDICES.items():
        df = fetch_daily(meta["ticker"], period="10d")
        if len(df) >= 1:
            last = df.iloc[-1]
            piv, cl, ch, cw = calc_cpr(float(last["High"]), float(last["Low"]), float(last["Close"]))
            regime = "Wide CPR (Sideways Risk)" if cw >= 0.45 else ("Narrow CPR (Big Move Risk)" if cw <= 0.22 else "Normal CPR")
            level_lines.append(
                f"<b>{name}:</b> PDH {last['High']:.0f} | PDL {last['Low']:.0f}\n"
                f"  CPR: {cl:.0f}–{ch:.0f} ({cw:.2f}% → {regime})"
            )
    if level_lines:
        lines.append("\n".join(level_lines))

    send_telegram("\n\n".join(lines))


def run_intraday_sideways_check(now_ist: datetime):
    lines = [f"⏱️ <b>10:05 AM LIVE SIDEWAYS / BREAKOUT CHECK</b>\n🕒 {now_ist.strftime('%d %b %Y, %I:%M %p IST')}"]
    today_date = now_ist.date()

    for name, meta in INDICES.items():
        daily = fetch_daily(meta["ticker"], period="15d")
        intra = fetch_intraday(meta["ticker"])
        if len(daily) < 2 or intra.empty:
            continue

        # Previous completed trading day
        prev_day = daily.iloc[-2] if daily.index[-1].date() == today_date else daily.iloc[-1]
        pdh, pdl, pdc = float(prev_day["High"]), float(prev_day["Low"]), float(prev_day["Close"])
        _, cpr_low, cpr_high, cpr_w = calc_cpr(pdh, pdl, pdc)

        today_intra = intra[intra.index.date == today_date]
        if today_intra.empty:
            continue

        day_high = float(today_intra["High"].max())
        day_low = float(today_intra["Low"].min())
        ltp = float(today_intra["Close"].iloc[-1])
        move_pct = (ltp - pdc) / pdc * 100.0
        orb_range_pct = (day_high - day_low) / ltp * 100.0

        inside_pd = (day_high < pdh) and (day_low > pdl)
        near_cpr = (ltp >= cpr_low * 0.998) and (ltp <= cpr_high * 1.002)

        if abs(move_pct) >= 1.0 or ltp > pdh or ltp < pdl:
            side = "BREAKOUT 🟢" if ltp > pdh or move_pct > 0 else "BREAKDOWN 🔴"
            status = f"🚀 <b>ACTIVE BIG MOVE ({side})</b> | LTP: {ltp:.0f} ({move_pct:+.2f}%)"
        elif inside_pd and (cpr_w >= 0.45 or orb_range_pct <= 0.45 or near_cpr):
            status = f"😴 <b>CONFIRMED SIDEWAYS TRAP</b> | Stuck inside PDH/PDL (Range {orb_range_pct:.2f}%) — Avoid Option Buying!"
        else:
            status = f"⚖️ <b>Neutral / Waiting</b> | LTP: {ltp:.0f} ({move_pct:+.2f}%)"

        lines.append(f"<b>{name}:</b>\n{status}")

    send_telegram("\n\n".join(lines))


def run_eod_scan(now_ist: datetime):
    vix_val, vix_chg = get_vix_info()
    header = (
        f"🎯 <b>3-PHASE REGIME & PPRS ALERT (EOD / BTST)</b>\n"
        f"🕒 {now_ist.strftime('%d %b %Y, %I:%M %p IST')}\n"
        f"🌡️ India VIX: <b>{vix_val:.2f}</b> ({vix_chg:+.2f}%)" if vix_val else
        f"🎯 <b>3-PHASE REGIME & PPRS ALERT (EOD / BTST)</b>\n🕒 {now_ist.strftime('%d %b %Y, %I:%M %p IST')}"
    )
    sections = [header]
    for name, meta in INDICES.items():
        res = analyze_index_eod(name, meta, vix_val, vix_chg, now_ist)
        if res:
            sections.append(res)
    send_telegram("\n\n━━━━━━━━━━━━━━━\n\n".join(sections))


def main():
    now_ist = datetime.now(IST)
    mode = os.environ.get("RUN_MODE", "AUTO").upper()
    if len(sys.argv) > 1:
        mode = sys.argv[1].upper()

    if mode == "AUTO":
        hhmm = now_ist.hour * 100 + now_ist.minute
        if hhmm < 915:
            mode = "MORNING"
        elif hhmm < 1430:
            mode = "INTRADAY"
        else:
            mode = "EOD"

    print(f"Running Regime & PPRS Scanner in [{mode}] mode at {now_ist}")
    if mode == "MORNING":
        run_morning_scan(now_ist)
    elif mode == "INTRADAY":
        run_intraday_sideways_check(now_ist)
    else:
        run_eod_scan(now_ist)


if __name__ == "__main__":
    main()
