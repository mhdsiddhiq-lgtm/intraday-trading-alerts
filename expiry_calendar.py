import os
from datetime import date, datetime, timedelta, timezone

IST = timezone(timedelta(hours=5, minutes=30))
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
HOLIDAYS_FILE = os.path.join(BASE_DIR, "holidays.txt")

NIFTY_EXPIRY_WEEKDAY = 1   # Tuesday (Monday=0, Tuesday=1, ..., Thursday=3)
SENSEX_EXPIRY_WEEKDAY = 3  # Thursday


def load_holidays():
    holidays = set()
    if not os.path.exists(HOLIDAYS_FILE):
        return holidays
    with open(HOLIDAYS_FILE, "r", encoding="utf-8") as f:
        for raw in f:
            line = raw.split("#", 1)[0].strip()
            if not line:
                continue
            try:
                holidays.add(date.fromisoformat(line))
            except ValueError:
                print(f"⚠️ Skipping invalid date in holidays.txt: {line}")
    return holidays


def is_trading_day(d, holidays=None):
    if holidays is None:
        holidays = load_holidays()
    return d.weekday() < 5 and d not in holidays


def is_effective_expiry(target_date, regular_weekday, holidays=None):
    if holidays is None:
        holidays = load_holidays()
    if not is_trading_day(target_date, holidays):
        return False
    # Current & next week check (back-to-back holidays prev Friday-ku shift aanalum work aagum)
    week_monday = target_date - timedelta(days=target_date.weekday())
    for offset in (0, 7):
        reg_expiry = week_monday + timedelta(days=offset + regular_weekday)
        eff = reg_expiry
        for _ in range(10):
            if is_trading_day(eff, holidays):
                break
            eff -= timedelta(days=1)
        if eff == target_date:
            return True
    return False


def get_expiry_status(target_date=None):
    if target_date is None:
        target_date = datetime.now(IST).date()
    holidays = load_holidays()
    trading = is_trading_day(target_date, holidays)
    nifty_exp = is_effective_expiry(target_date, NIFTY_EXPIRY_WEEKDAY, holidays)
    sensex_exp = is_effective_expiry(target_date, SENSEX_EXPIRY_WEEKDAY, holidays)
    return {
        "date": target_date,
        "is_trading_day": trading,
        "nifty_expiry": nifty_exp,
        "sensex_expiry": sensex_exp,
    }


if __name__ == "__main__":
    st = get_expiry_status()
    print(
        f"Date: {st['date']} | Trading Day: {st['is_trading_day']} "
        f"| NIFTY Expiry: {st['nifty_expiry']} | SENSEX Expiry: {st['sensex_expiry']}"
    )
