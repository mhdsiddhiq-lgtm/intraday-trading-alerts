import os
import re
import html
import logging
import urllib.parse
import xml.etree.ElementTree as ET
from datetime import datetime
from zoneinfo import ZoneInfo

import requests
import numpy as np
import pandas as pd
import yfinance as yf

# Silence noisy yfinance logs
logging.getLogger("yfinance").setLevel(logging.CRITICAL)

IST = ZoneInfo("Asia/Kolkata")

TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
}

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

# --- SECOND-ORDER NEWS CATALYST THEMES (Harshad-Style Event Radar) ---
CATALYST_THEMES = [
    {
        "name": "Tea Supply Shock (Cyclone / Flood / Crop Hit)",
        "query": '("tea" AND ("cyclone" OR "flood" OR "assam" OR "darjeeling" OR "shortage" OR "price surge" OR "crop loss")) when:2d',
        "must_have": ["tea"],
        "triggers": ["cyclone", "flood", "shortage", "drought", "crop", "price", "surge", "deficit", "output", "auction"],
        "impact": "Supply crunch -> Tea prices up (Positive for strong Tea players)",
        "stocks": ["TATACONSUM.NS", "CCL.NS", "JAYSHREETEA.NS"]
    },
    {
        "name": "Heatwave / Peak Power Demand",
        "query": '("heatwave" OR "peak power demand" OR "record summer") ("India" OR "IMD" OR "AC sales") when:2d',
        "must_have": ["heatwave", "power", "summer", "temperature"],
        "triggers": ["record", "surge", "shortage", "spike", "warning", "alert", "demand", "imd"],
        "impact": "High AC & Electricity demand (Positive for Cooling & Power stocks)",
        "stocks": ["VOLTAS.NS", "BLUESTARCO.NS", "TATAPOWER.NS"]
    },
    {
        "name": "Monsoon / Fertilizer / Sugar & Ethanol Shift",
        "query": '("monsoon" OR "sugar" OR "ethanol" OR "fertilizer") ("shortage" OR "export" OR "above normal" OR "deficit" OR "policy") "India" when:2d',
        "must_have": ["monsoon", "sugar", "ethanol", "fertilizer"],
        "triggers": ["above normal", "shortage", "deficit", "export", "quota", "price", "boost", "subsidy", "policy"],
        "impact": "Agro / Sugar / Ethanol margin shift",
        "stocks": ["COROMANDEL.NS", "BALRAMCHIN.NS", "TRIVENI.NS"]
    },
    {
        "name": "Crude Oil Spike (Upstream Positive / Paints Negative)",
        "query": '("brent crude" OR "crude oil") ("surges" OR "spikes" OR "jumps" OR "opec cut" OR "middle east") when:2d',
        "must_have": ["crude", "oil", "opec"],
        "triggers": ["surge", "spike", "jump", "cut", "supply", "disruption", "rally"],
        "impact": "Upstream Oil Positive | Paints, Tyres, Aviation Negative",
        "stocks": ["ONGC.NS", "OIL.NS"]
    },
    {
        "name": "Anti-Dumping / Import Duty / China+1 Boost",
        "query": '("anti-dumping" OR "safeguard duty" OR "import duty" OR "china plus one") ("steel" OR "chemical" OR "solar" OR "india") when:2d',
        "must_have": ["duty", "tariff", "anti-dumping", "china"],
        "triggers": ["imposes", "levies", "probes", "hike", "safeguard", "curb", "boost"],
        "impact": "Domestic protection -> Margin tailwind for Indian producers",
        "stocks": ["SRF.NS", "DEEPAKNTR.NS", "TATASTEEL.NS"]
    },
    {
        "name": "Defence Orders / DAC Approval",
        "query": '("defence" OR "DAC" OR "HAL" OR "BEL") ("order" OR "approval" OR "crore" OR "contract") "India" when:2d',
        "must_have": ["defence", "dac", "hal", "bel", "navy", "army"],
        "triggers": ["approval", "order", "contract", "crore", "deal", "procurement"],
        "impact": "Order-book boost for Defence PSUs",
        "stocks": ["HAL.NS", "BEL.NS", "MAZDOCK.NS"]
    },
    {
        "name": "RBI Rate Cut / Liquidity Boost",
        "query": '("RBI" OR "MPC") ("rate cut" OR "crr cut" OR "liquidity injection" OR "dovish") when:2d',
        "must_have": ["rbi", "mpc", "repo"],
        "triggers": ["rate cut", "crr cut", "liquidity", "dovish", "easing"],
        "impact": "Lower borrowing cost -> Positive for Banks, NBFCs & Realty",
        "stocks": ["HDFCBANK.NS", "SBIN.NS", "DLF.NS"]
    }
]


def esc(text: str) -> str:
    return html.escape(str(text or "").strip())


def to_float(val):
    """Safely extract scalar float from pandas/numpy objects."""
    if isinstance(val, (pd.Series, pd.DataFrame)):
        val = val.squeeze()
        if isinstance(val, (pd.Series, pd.DataFrame)):
            val = val.iloc[-1]
    return float(val)


def clean_yf_df(df: pd.DataFrame) -> pd.DataFrame:
    if df is None or df.empty:
        return pd.DataFrame()
    if isinstance(df.columns, pd.MultiIndex):
        df.columns = df.columns.get_level_values(0)
    df = df.loc[:, ~df.columns.duplicated()].copy()
    if "Close" not in df.columns:
        return pd.DataFrame()
    return df.dropna(subset=["Close"])


def send_telegram(sections: list):
    """Send message safely without ever breaking HTML tags across 4096-char splits."""
    sep = "\n\n━━━━━━━━━━━━━━━\n\n"
    full_msg = sep.join(sections)

    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        print("Telegram credentials missing! Printing locally:\n")
        print(full_msg)
        return

    chunks = []
    current = ""
    for sec in sections:
        candidate = sec if not current else current + sep + sec
        if len(candidate) <= 3800:
            current = candidate
        else:
            if current:
                chunks.append(current)
            current = sec[:3800]
    if current:
        chunks.append(current)

    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    for idx, chunk in enumerate(chunks, 1):
        payload = {
            "chat_id": TELEGRAM_CHAT_ID,
            "text": chunk,
            "parse_mode": "HTML",
            "disable_web_page_preview": True
        }
        resp = requests.post(url, json=payload, timeout=15)
        if resp.status_code != 200:
            print(f"Telegram Error (Part {idx}): {resp.status_code} - {resp.text}")
            plain_payload = {
                "chat_id": TELEGRAM_CHAT_ID,
                "text": html.unescape(re.sub(r"<[^>]+>", "", chunk)),
                "disable_web_page_preview": True
            }
            requests.post(url, json=plain_payload, timeout=15)
        else:
            print(f"Telegram alert part {idx}/{len(chunks)} sent successfully.")


def fetch_quote(ticker: str):
    try:
        df = clean_yf_df(yf.download(ticker, period="10d", interval="1d", progress=False, auto_adjust=False))
        if len(df) < 2:
            return None, None
        curr = to_float(df["Close"].iloc[-1])
        prev = to_float(df["Close"].iloc[-2])
        pct = ((curr - prev) / prev) * 100.0 if prev != 0 else 0.0
        return curr, pct
    except Exception as e:
        print(f"Quote error ({ticker}): {e}")
        return None, None


def fetch_intraday_latest(ticker: str):
    try:
        daily = clean_yf_df(yf.download(ticker, period="10d", interval="1d", progress=False, auto_adjust=False))
        # FIXED: period="5d" instead of invalid period="5"
        intra = clean_yf_df(yf.download(ticker, period="5d", interval="15m", progress=False, auto_adjust=False))
        if len(daily) < 2:
            return None, None
        if not intra.empty:
            curr = to_float(intra["Close"].iloc[-1])
            today_ist = datetime.now(IST).date()
            last_daily_date = pd.Timestamp(daily.index[-1]).date()
            prev = to_float(daily["Close"].iloc[-2]) if last_daily_date >= today_ist else to_float(daily["Close"].iloc[-1])
            pct = ((curr - prev) / prev) * 100.0 if prev != 0 else 0.0
            return curr, pct
        return fetch_quote(ticker)
    except Exception as e:
        print(f"Intraday error ({ticker}): {e}")
        return fetch_quote(ticker)


def fetch_google_news(query: str, limit: int = 5):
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
                clean = title_el.text.rsplit(" - ", 1)[0].strip()
                if clean not in titles:
                    titles.append(clean)
    except Exception as e:
        print(f"RSS error ({query[:30]}): {e}")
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
    if check_geo:
        if geo_hits >= 3:
            return "🔴 HIGH PRESSURE", -2
        elif geo_hits >= 1:
            return "🟠 MODERATE PRESSURE", -1
        return "🟢 CALM / LOW PRESSURE", 0
    net = pos - neg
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


def calc_rsi(close_series: pd.Series, period: int = 14) -> float:
    delta = close_series.diff()
    gain = delta.clip(lower=0)
    loss = -delta.clip(upper=0)
    avg_gain = gain.ewm(alpha=1 / period, min_periods=period, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1 / period, min_periods=period, adjust=False).mean()
    rs = avg_gain / avg_loss.replace(0, np.nan)
    rsi = 100 - (100 / (1 + rs))
    val = rsi.iloc[-1]
    return float(val) if pd.notna(val) else 50.0


def evaluate_stock_risk_filter(symbol: str):
    """5-Layer Risk Filter for Event-Driven Stock Picks."""
    short_sym = symbol.replace(".NS", "")
    try:
        df = clean_yf_df(yf.download(symbol, period="4mo", interval="1d", progress=False, auto_adjust=False))
        if len(df) < 30:
            return f"  • {short_sym}: ⚪ Insufficient data"

        close = df["Close"]
        cmp = to_float(close.iloc[-1])
        chg_5d = ((cmp / to_float(close.iloc[-6])) - 1.0) * 100.0 if len(df) >= 6 else 0.0
        rsi = calc_rsi(close, 14)
        dma50 = to_float(close.rolling(50).mean().iloc[-1]) if len(df) >= 50 else to_float(close.mean())
        avg_vol = to_float(df["Volume"].tail(20).mean()) if "Volume" in df.columns else 0.0

        # Lightweight fundamental risk check
        mcap_cr, dte, profitable = None, None, None
        try:
            info = yf.Ticker(symbol).info or {}
            mcap = info.get("marketCap")
            if mcap:
                mcap_cr = mcap / 1e7  # INR to Crores
            raw_dte = info.get("debtToEquity")
            if raw_dte is not None:
                dte = raw_dte / 100.0 if raw_dte > 10 else raw_dte
            net_inc = info.get("netIncomeToCommon")
            if net_inc is not None:
                profitable = net_inc > 0
        except Exception:
            pass

        red_flags = []
        warn_flags = []

        # 1. Liquidity check
        if avg_vol < 100000:
            red_flags.append("Low Vol")
        # 2. Chase / Overbought check
        if rsi > 72 or chg_5d >= 15.0:
            red_flags.append(f"Already Pumped (RSI {rsi:.0f}, 5D {chg_5d:+.1f}%)")
        elif rsi > 66 or chg_5d >= 10.0:
            warn_flags.append(f"Extended (RSI {rsi:.0f})")
        # 3. Trend check
        if cmp < dma50 * 0.97:
            warn_flags.append("Below 50DMA")
        # 4. Fundamental Shield
        if mcap_cr is not None and mcap_cr < 1000:
            warn_flags.append(f"MicroCap ₹{mcap_cr:.0f}Cr")
        if dte is not None and dte > 1.5:
            warn_flags.append(f"High Debt ({dte:.1f})")
        if profitable is False:
            red_flags.append("Loss-Making")

        if red_flags:
            badge = "❌ AVOID"
            reason = ", ".join(red_flags)
        elif warn_flags:
            badge = "⚠️ CAUTION"
            reason = ", ".join(warn_flags)
        else:
            badge = "✅ PASS (Early Zone)"
            reason = f"RSI {rsi:.0f} | 5D {chg_5d:+.1f}% | Vol OK"

        return f"  • <b>{short_sym}</b> ₹{cmp:,.1f} → <b>{badge}</b> <i>({esc(reason)})</i>"
    except Exception as e:
        print(f"Risk filter error ({symbol}): {e}")
        return f"  • {short_sym}: ⚪ Risk check error"


def scan_second_order_catalysts():
    """Harshad-Style Event Radar + 5-Layer Risk Filter."""
    triggered_blocks = []

    for theme in CATALYST_THEMES:
        headlines = fetch_google_news(theme["query"], limit=4)
        matched_headline = None
        for h in headlines:
            low = h.lower()
            has_core = any(k in low for k in theme["must_have"])
            has_trig = any(t in low for t in theme["triggers"])
            if has_core and has_trig:
                matched_headline = h
                break

        if matched_headline:
            stock_lines = [evaluate_stock_risk_filter(sym) for sym in theme["stocks"]]
            block = (
                f"🔥 <b>{esc(theme['name'])}</b>\n"
                f"• News: <i>{esc(matched_headline[:120])}</i>\n"
                f"• Logic: {esc(theme['impact'])}\n"
                f"• <b>Risk-Filtered Watchlist:</b>\n" + "\n".join(stock_lines)
            )
            triggered_blocks.append(block)
            if len(triggered_blocks) >= 3:
                break

    if not triggered_blocks:
        return (
            "<b>7️⃣ SECOND-ORDER CATALYST RADAR (News + Risk Filter)</b>\n"
            "• ⚪ இன்று பெரிய Supply-Shock / Policy Catalyst நியூஸ் எதுவும் சிக்கவில்லை (No forced trades!)."
        )

    return (
        "<b>7️⃣ SECOND-ORDER CATALYST RADAR (News + Risk Filter)</b>\n"
        + "\n\n".join(triggered_blocks)
    )


def analyze_gift_nifty():
    headlines = fetch_google_news('"GIFT Nifty" when:1d', limit=4)
    if not headlines:
        return "⚪ GIFT Nifty: Fresh headline not available yet", 0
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
    pt_match = re.search(r"(\d{2,4})\s*(?:points|pts)", low)
    pt_note = f" (~{pt_match.group(1)} pts)" if pt_match else ""
    return f"{cue}{pt_note}\n• <i>{esc(top[:125])}</i>", bias


def analyze_fii_dii():
    headlines = fetch_google_news('("FII" AND "DII") ("crore" OR "bought" OR "sold") when:2d', limit=3)
    if not headlines:
        return "• FII/DII Flow: Update unavailable in RSS", 0
    top = headlines[0]
    low = top.lower()
    score = 0
    if "fii" in low and ("buy" in low or "bought" in low):
        score = 1
    elif "fii" in low and ("sell" in low or "sold" in low or "offload" in low):
        score = -1
    return f"• <i>{esc(top[:135])}</i>", score


def build_report_sections():
    now_ist = datetime.now(IST)
    score = 0
    sections = []

    sections.append(
        f"🏛️ <b>INSTITUTIONAL PRE-MARKET DESK BRIEF</b>\n"
        f"🕒 {now_ist.strftime('%a, %d %b %Y | %I:%M %p IST')}"
    )

    # 1. GIFT NIFTY
    gift_text, gift_score = analyze_gift_nifty()
    score += gift_score * 2
    sections.append(f"<b>1️⃣ GIFT NIFTY &amp; OPENING CUE</b>\n{gift_text}")

    # 2. US MARKETS & LIVE FUTURES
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
            us_lines.append(f"• {esc(label)}: <b>{val:,.1f}</b> ({fmt_pct(pct)})")
            if pct is not None:
                if ticker in ("^GSPC", "ES=F"):
                    if pct >= 0.6:
                        score += 1
                    elif pct <= -0.6:
                        score -= 1
                if ticker == "^VIX" and pct >= 8.0:
                    score -= 1
    sections.append("<b>2️⃣ US MARKETS &amp; LIVE FUTURES</b>\n" + ("\n".join(us_lines) if us_lines else "• Data unavailable"))

    # 3. ASIAN MARKETS
    asia_lines, asia_pcts = [], []
    for label, ticker in [("Nikkei 225", "^N225"), ("Hang Seng", "^HSI"), ("KOSPI", "^KS11")]:
        val, pct = fetch_intraday_latest(ticker)
        if val is not None:
            asia_lines.append(f"• {esc(label)}: <b>{val:,.0f}</b> ({fmt_pct(pct)})")
            if pct is not None:
                asia_pcts.append(pct)
    if asia_pcts:
        avg_asia = sum(asia_pcts) / len(asia_pcts)
        if avg_asia >= 0.5:
            score += 1
        elif avg_asia <= -0.5:
            score -= 1
    sections.append("<b>3️⃣ ASIAN MARKETS (LIVE)</b>\n" + ("\n".join(asia_lines) if asia_lines else "• Data unavailable"))

    # 4. MACRO & FII PRESSURE RADAR
    macro_lines, macro_alerts = [], []
    macro_specs = [
        ("US 10Y Yield", "^TNX", False, "{:.2f}%", 1.8, "⚠️ US Bond Yield spike (FII Outflow Risk)", True),
        ("Dollar Index (DXY)", "DX-Y.NYB", True, "{:.2f}", 0.45, "⚠️ Strong Dollar (EM Pressure)", True),
        ("USD/INR", "INR=X", True, "₹{:.2f}", 0.30, "⚠️ Rupee Weakening", True),
        ("Brent Crude", "BZ=F", True, "${:.2f}", 2.0, "⚠️ Crude Surge (India Inflation / RBI Pressure)", True),
        ("Gold", "GC=F", True, "${:,.1f}", 1.2, "⚠️ Safe-Haven Gold Spike (Risk-Off Cue)", False),
        ("India VIX", "^INDIAVIX", False, "{:.2f}", 999, "", False),
    ]
    for label, ticker, is_live, fmt_str, thresh, alert_txt, penalize in macro_specs:
        val, pct = fetch_intraday_latest(ticker) if is_live else fetch_quote(ticker)
        if val is not None:
            macro_lines.append(f"• {esc(label)}: <b>{fmt_str.format(val)}</b> ({fmt_pct(pct)})")
            if pct is not None and pct >= thresh:
                if penalize:
                    score -= 1
                if alert_txt:
                    macro_alerts.append(alert_txt)
    if macro_alerts:
        macro_lines.append("\n".join(macro_alerts))
    sections.append("<b>4️⃣ MACRO &amp; FII PRESSURE RADAR</b>\n" + ("\n".join(macro_lines) if macro_lines else "• Data unavailable"))

    # 5. GLOBAL, RBI & GEOPOLITICAL NEWS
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
    sections.append("<b>5️⃣ NEWS, RBI &amp; GEOPOLITICAL PULSE</b>\n" + "\n".join(news_block))

    # 6. FINAL INSTITUTIONAL VERDICT
    if score >= 3:
        verdict = "🟢 <b>BULLISH / RISK-ON BIAS</b>"
        plan = "பாசிட்டிவ் சூழல் — 9:15–9:45 Dip அல்லது ORB Breakout-ல Call side கவனம் செலுத்தலாம்."
    elif score <= -3:
        verdict = "🔴 <b>BEARISH / RISK-OFF PRESSURE</b>"
        plan = "நெகட்டிவ் பிரஷர் — Rally-ல Selling வரலாம்; Breakdown &amp; Stop-Loss ஸ்ட்ரிக்டா ஃபாலோ பண்ணுங்க."
    else:
        verdict = "🟡 <b>MIXED / NEUTRAL BIAS</b>"
        plan = "கலவையான சிக்னல் — முதல் 30 நிமிஷம் (ORB / PDH-PDL) பிரேக் ஆகும் வரை வெயிட் பண்ணுங்க."

    sections.append(
        f"<b>6️⃣ INSTITUTIONAL VERDICT (Score: {score:+d})</b>\n"
        f"{verdict}\n"
        f"• <i>Action Plan: {plan}</i>"
    )

    # 7. HARSHAD-STYLE SECOND-ORDER CATALYST RADAR + RISK FILTER
    sections.append(scan_second_order_catalysts())

    return sections


def main():
    sections = build_report_sections()
    send_telegram(sections)


if __name__ == "__main__":
    main()
