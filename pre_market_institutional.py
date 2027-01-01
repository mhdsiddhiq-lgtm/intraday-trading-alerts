import os
import re
import html
import urllib.parse
import xml.etree.ElementTree as ET
from datetime import datetime
from zoneinfo import ZoneInfo

import requests
import pandas as pd
import yfinance as yf

IST = ZoneInfo("Asia/Kolkata")

TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
}

# --- Sentiment & Geopolitical Keyword Dictionaries ---
POS_WORDS = [
    "surge", "surges", "rally", "rallies", "jump", "jumps", "gain", "gains",
    "record high", "bullish", "rate cut", "dovish", "cooling inflation",
    "easing", "stimulus", "inflow", "net buyers", "bought", "strong growth",
    "gdp beats", "rebound", "gap up", "higher", "optimism", "ceasefire",
    "trade deal", "upgrade", "soft landing", "boost", "positive"
]

NEG_WORDS = [
    "crash", "plunge", "plunges", "slump", "tumble", "sell-off", "selloff",
    "bearish", "rate hike", "hawkish", "inflation rises", "hot inflation",
    "outflow", "net sellers", "sold", "recession", "slowdown", "gap down",
    "lower", "warning", "downgrade", "tariff", "tariffs", "sanctions",
    "default", "crisis", "fear", "panic", "pressure", "weakens", "fall", "falls"
]

GEO_HIGH_WORDS = [
    "war", "missile", "airstrike", "attack", "conflict", "border clash",
    "escalation", "red sea", "strait of hormuz", "oil spike", "sanctions",
    "trade war", "tariff threat", "retaliation", "nuclear", "military",
    "geopolitical tension", "middle east crisis", "ceasefire collapses"
]


def esc(text: str) -> str:
    return html.escape(str(text or "").strip())


def send_telegram(message: str):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        print("Telegram credentials missing! Printing locally:\n")
        print(message)
        return

    # Respect Telegram's 4096 char limit safely
    chunks = [message[i:i + 3900] for i in range(0, len(message), 3900)]
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    for chunk in chunks:
        payload = {
            "chat_id": TELEGRAM_CHAT_ID,
            "text": chunk,
            "parse_mode": "HTML",
            "disable_web_page_preview": True
        }
        resp = requests.post(url, json=payload, timeout=15)
        if resp.status_code != 200:
            print(f"Telegram Error: {resp.status_code} - {resp.text}")
        else:
            print("Telegram pre-market brief sent successfully.")


def fetch_quote(ticker: str):
    """Return (last_close, pct_change) safely using yfinance."""
    try:
        df = yf.download(ticker, period="7d", interval="1d", progress=False, auto_adjust=False)
        if df is None or df.empty:
            return None, None
        if isinstance(df.columns, pd.MultiIndex):
            df.columns = df.columns.get_level_values(0)
        df = df.dropna(subset=["Close"])
        if len(df) < 2:
            return None, None
        curr = float(df["Close"].iloc[-1])
        prev = float(df["Close"].iloc[-2])
        pct = ((curr - prev) / prev) * 100.0 if prev != 0 else 0.0
        return curr, pct
    except Exception as e:
        print(f"Quote fetch error for {ticker}: {e}")
        return None, None


def fetch_intraday_latest(ticker: str):
    """Get latest live price vs previous daily close (great for live Asia & US Futures)."""
    try:
        daily = yf.download(ticker, period="7d", interval="1d", progress=False, auto_adjust=False)
        intra = yf.download(ticker, period="2d", interval="15m", progress=False, auto_adjust=False)
        if daily is None or daily.empty:
            return None, None
        if isinstance(daily.columns, pd.MultiIndex):
            daily.columns = daily.columns.get_level_values(0)
        daily = daily.dropna(subset=["Close"])
        if len(daily) < 2:
            return None, None

        if intra is not None and not intra.empty:
            if isinstance(intra.columns, pd.MultiIndex):
                intra.columns = intra.columns.get_level_values(0)
            intra = intra.dropna(subset=["Close"])
            if not intra.empty:
                curr = float(intra["Close"].iloc[-1])
                # Compare with previous completed daily close
                today_utc = datetime.now(IST).date()
                last_daily_date = daily.index[-1].date()
                prev = float(daily["Close"].iloc[-2]) if last_daily_date >= today_utc else float(daily["Close"].iloc[-1])
                pct = ((curr - prev) / prev) * 100.0 if prev != 0 else 0.0
                return curr, pct

        return fetch_quote(ticker)
    except Exception as e:
        print(f"Intraday fetch error for {ticker}: {e}")
        return fetch_quote(ticker)


def fetch_google_news(query: str, limit: int = 5):
    """Fetch recent headlines from Google News RSS (free, no API key)."""
    encoded_q = urllib.parse.quote(query)
    url = f"https://news.google.com/rss/search?q={encoded_q}&hl=en-IN&gl=IN&ceid=IN:en"
    titles = []
    try:
        resp = requests.get(url, headers=HEADERS, timeout=12)
        if resp.status_code != 200:
            return []
        root = ET.fromstring(resp.content)
        for item in root.findall(".//item")[:limit]:
            title_el = item.find("title")
            if title_el is not None and title_el.text:
                # Strip publisher suffix after last " - " for cleaner display
                clean = title_el.text.rsplit(" - ", 1)[0].strip()
                if clean not in titles:
                    titles.append(clean)
    except Exception as e:
        print(f"RSS fetch error ({query}): {e}")
    return titles


def score_headlines(headlines: list, check_geo: bool = False):
    pos, neg, geo_hits = 0, 0, 0
    for h in headlines:
        low = h.lower()
        for w in POS_WORDS:
            if w in low:
                pos += 1
        for w in NEG_WORDS:
            if w in low:
                neg += 1
        if check_geo:
            for gw in GEO_HIGH_WORDS:
                if gw in low:
                    geo_hits += 1
    net = pos - neg
    if check_geo:
        if geo_hits >= 3:
            return "🔴 HIGH PRESSURE", -2
        elif geo_hits >= 1:
            return "🟠 MODERATE PRESSURE", -1
        return "🟢 CALM / LOW PRESSURE", 0

    if net >= 2:
        return "🟢 POSITIVE", 1
    elif net <= -2:
        return "🔴 NEGATIVE", -1
    return "🟡 NEUTRAL / MIXED", 0


def fmt_pct(pct):
    if pct is None:
        return "N/A"
    icon = "🟢" if pct > 0.15 else ("🔴" if pct < -0.15 else "⚪")
    return f"{icon} {pct:+.2f}%"


def analyze_gift_nifty():
    headlines = fetch_google_news('"GIFT Nifty" when:1d', limit=4)
    if not headlines:
        return "⚪ GIFT Nifty: No fresh headline yet (check US Futures & Asia below)", 0

    top = headlines[0]
    low = top.lower()
    bias = 0
    cue = "🟡 Flat / Mixed Open Indication"
    if any(k in low for k in ["gap up", "higher", "up ", "gains", "rises", "positive", "green", "firm"]):
        cue = "🟢 Positive / Gap-Up Indication"
        bias = 1
    elif any(k in low for k in ["gap down", "lower", "down ", "falls", "slips", "negative", "red", "weak", "muted"]):
        cue = "🔴 Negative / Gap-Down Indication"
        bias = -1

    # Extract point move if mentioned (e.g., "85 points" or "120 pts")
    pt_match = re.search(r"(\d{2,4})\s*(?:points|pts)", low)
    pt_note = f" (~{pt_match.group(1)} pts)" if pt_match else ""

    text = f"{cue}{pt_note}\n• <i>{esc(top[:125])}</i>"
    return text, bias


def analyze_fii_dii():
    headlines = fetch_google_news('("FII" AND "DII") ("crore" OR "bought" OR "sold") when:2d', limit=3)
    if not headlines:
        return "⚪ FII/DII Flow: Update unavailable in RSS", 0
    top = headlines[0]
    low = top.lower()
    score = 0
    if "fii" in low and ("buy" in low or "bought" in low):
        score = 1
    elif "fii" in low and ("sell" in low or "sold" in low or "offload" in low):
        score = -1
    return f"• <i>{esc(top[:135])}</i>", score


def build_report():
    now_ist = datetime.now(IST)
    score = 0  # Composite institutional score

    lines = [
        f"🏛️ <b>INSTITUTIONAL PRE-MARKET DESK BRIEF</b>",
        f"🕒 {now_ist.strftime('%a, %d %b %Y | %I:%M %p IST')}"
    ]

    # 1. GIFT NIFTY
    gift_text, gift_score = analyze_gift_nifty()
    score += gift_score * 2
    lines.append(f"<b>1️⃣ GIFT NIFTY & OPENING CUE</b>\n{gift_text}")

    # 2. US OVERNIGHT CLOSE & LIVE US FUTURES
    us_lines = []
    us_map = [
        ("S&P 500", "^GSPC", False),
        ("Nasdaq 100", "^NDX", False),
        ("Dow Jones", "^DJI", False),
        ("S&P Futures (Live)", "ES=F", True),
        ("Nasdaq Futures (Live)", "NQ=F", True),
        ("US VIX", "^VIX", False),
    ]
    for label, ticker, is_live in us_map:
        val, pct = fetch_intraday_latest(ticker) if is_live else fetch_quote(ticker)
        if val is not None:
            us_lines.append(f"• {label}: <b>{val:,.1f}</b> ({fmt_pct(pct)})")
            if ticker in ("^GSPC", "ES=F"):
                if pct >= 0.6:
                    score += 1
                elif pct <= -0.6:
                    score -= 1
            if ticker == "^VIX" and pct >= 8.0:
                score -= 1
    lines.append("<b>2️⃣ US MARKETS & LIVE FUTURES</b>\n" + ("\n".join(us_lines) if us_lines else "• Data unavailable"))

    # 3. ASIAN MARKETS (LIVE)
    asia_lines = []
    asia_pcts = []
    for label, ticker in [("Nikkei 225", "^N225"), ("Hang Seng", "^HSI"), ("KOSPI", "^KS11")]:
        val, pct = fetch_intraday_latest(ticker)
        if val is not None:
            asia_lines.append(f"• {label}: <b>{val:,.0f}</b> ({fmt_pct(pct)})")
            asia_pcts.append(pct)
    if asia_pcts:
        avg_asia = sum(asia_pcts) / len(asia_pcts)
        if avg_asia >= 0.5:
            score += 1
        elif avg_asia <= -0.5:
            score -= 1
    lines.append("<b>3️⃣ ASIAN MARKETS (LIVE)</b>\n" + ("\n".join(asia_lines) if asia_lines else "• Data unavailable"))

    # 4. INSTITUTIONAL MACRO RADAR (Yields, Dollar, Rupee, Oil, Gold, India VIX)
    macro_lines = []
    macro_alerts = []

    tnx_v, tnx_p = fetch_quote("^TNX")
    if tnx_v is not None:
        macro_lines.append(f"• US 10Y Yield: <b>{tnx_v:.2f}%</b> ({fmt_pct(tnx_p)})")
        if tnx_p >= 1.8:
            score -= 1
            macro_alerts.append("⚠️ US Bond Yield spike (FII Outflow Risk)")

    dxy_v, dxy_p = fetch_intraday_latest("DX-Y.NYB")
    if dxy_v is not None:
        macro_lines.append(f"• Dollar Index (DXY): <b>{dxy_v:.2f}</b> ({fmt_pct(dxy_p)})")
        if dxy_p >= 0.45:
            score -= 1
            macro_alerts.append("⚠️ Strong Dollar (EM Pressure)")

    inr_v, inr_p = fetch_intraday_latest("INR=X")
    if inr_v is not None:
        macro_lines.append(f"• USD/INR: <b>₹{inr_v:.2f}</b> ({fmt_pct(inr_p)})")
        if inr_p >= 0.30:
            score -= 1
            macro_alerts.append("⚠️ Rupee Weakening")

    oil_v, oil_p = fetch_intraday_latest("BZ=F")
    if oil_v is not None:
        macro_lines.append(f"• Brent Crude: <b>${oil_v:.2f}</b> ({fmt_pct(oil_p)})")
        if oil_p >= 2.0:
            score -= 1
            macro_alerts.append("⚠️ Crude Oil Surge (India Inflation / RBI Pressure)")

    gold_v, gold_p = fetch_intraday_latest("GC=F")
    if gold_v is not None:
        macro_lines.append(f"• Gold: <b>${gold_v:,.1f}</b> ({fmt_pct(gold_p)})")
        if gold_p >= 1.2:
            macro_alerts.append("⚠️ Safe-Haven Gold Spike (Risk-Off Cue)")

    ivix_v, ivix_p = fetch_quote("^INDIAVIX")
    if ivix_v is not None:
        macro_lines.append(f"• India VIX: <b>{ivix_v:.2f}</b> ({fmt_pct(ivix_p)})")

    if macro_alerts:
        macro_lines.append("\n".join(macro_alerts))
    lines.append("<b>4️⃣ MACRO & FII PRESSURE RADAR</b>\n" + ("\n".join(macro_lines) if macro_lines else "• Data unavailable"))

    # 5. GLOBAL, RBI & GEOPOLITICAL SENTIMENT (3:30 PM -> 8:30 AM News)
    global_news = fetch_google_news('("Wall Street" OR "US Fed" OR "global markets" OR "US tariffs") when:1d', limit=4)
    rbi_news = fetch_google_news('("RBI" OR "Reserve Bank of India" OR "India inflation" OR "Sensex" OR "Nifty") when:1d', limit=4)
    geo_news = fetch_google_news('("India" OR "Middle East" OR "crude oil" OR "US trade") ("geopolitical" OR "war" OR "tariff" OR "border" OR "sanctions" OR "crisis") when:1d', limit=4)

    g_label, g_score = score_headlines(global_news, check_geo=False)
    r_label, r_score = score_headlines(rbi_news, check_geo=False)
    geo_label, geo_score = score_headlines(geo_news, check_geo=True)
    fii_text, fii_score = analyze_fii_dii()

    score += g_score + r_score + geo_score + fii_score

    news_block = [
        f"• Global Mindset: <b>{g_label}</b>",
        f"• RBI / India Vibe: <b>{r_label}</b>",
        f"• Geopolitical Pressure: <b>{geo_label}</b>",
        f"• FII/DII Cue:\n{fii_text}"
    ]

    key_headlines = []
    if rbi_news:
        key_headlines.append(f"🇮🇳 {esc(rbi_news[0][:115])}")
    if global_news:
        key_headlines.append(f"🌐 {esc(global_news[0][:115])}")
    if geo_news and geo_score < 0:
        key_headlines.append(f"⚔️ {esc(geo_news[0][:115])}")

    if key_headlines:
        news_block.append("<b>Top Headlines (Overnight):</b>\n" + "\n".join(key_headlines))

    lines.append("<b>5️⃣ NEWS, RBI & GEOPOLITICAL PULSE</b>\n" + "\n".join(news_block))

    # 6. FINAL INSTITUTIONAL VERDICT
    if score >= 3:
        verdict = "🟢 <b>BULLISH / RISK-ON BIAS</b>"
        plan = "இன்று பாசிட்டிவ் சூழல் — Gap-Up ஆனாலும் 9:15–9:45 Dip/ORB Breakout-ல Call side கவனம் செலுத்தலாம்."
    elif score <= -3:
        verdict = "🔴 <b>BEARISH / RISK-OFF PRESSURE</b>"
        plan = "நெகட்டிவ்/பிரஷர் சூழல் — Rally-ல Selling வரலாம்; Call வாங்க அவசரப்படாதீங்க, Breakdown & Stop-Loss ஸ்ட்ரிக்டா ஃபாலோ பண்ணுங்க."
    else:
        verdict = "🟡 <b>MIXED / NEUTRAL BIAS</b>"
        plan = "கலவையான சிக்னல் — முதல் 30 நிமிஷம் (ORB / PDH-PDL) பிரேக் ஆகும் வரை வெயிட் பண்ணி ட்ரேட் எடுங்க."

    lines.append(
        f"<b>6️⃣ INSTITUTIONAL VERDICT (Score: {score:+d})</b>\n"
        f"{verdict}\n"
        f"• <i>Action Plan: {plan}</i>"
    )

    return "\n\n━━━━━━━━━━━━━━━\n\n".join(lines)


def main():
    report = build_report()
    send_telegram(report)


if __name__ == "__main__":
    main()
