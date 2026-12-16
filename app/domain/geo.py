from datetime import date, datetime, time
import math
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")
WEEKDAY_NAMES = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


def ist_now() -> datetime:
    return datetime.now(IST)


def ist_today() -> date:
    return ist_now().date()


def haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def is_fssai_valid(valid_until: date | None) -> bool:
    """Bug 7 & NFR-018: FSSAI validity date must be present and not expired in IST."""
    return valid_until is not None and valid_until >= ist_today()


def _parse_clock(raw: str) -> time | None:
    cleaned = raw.strip().upper()
    for fmt in ("%I:%M %p", "%I:%M%p", "%H:%M"):
        try:
            return datetime.strptime(cleaned, fmt).time()
        except ValueError:
            continue
    return None


def is_within_operating_hours(operating_hours: str, current_time: time | None = None) -> bool:
    """FR-016 & FR-034: Validate current IST time against 'HH:MM AM - HH:MM PM' or 'HH:MM - HH:MM'."""
    if not operating_hours or "-" not in operating_hours:
        return True
    parts = operating_hours.split("-", 1)
    start_t = _parse_clock(parts[0])
    end_t = _parse_clock(parts[1])
    if start_t is None or end_t is None:
        return True
    now_t = current_time or ist_now().time()
    if start_t <= end_t:
        return start_t <= now_t <= end_t
    # Overnight window (e.g., 08:00 PM - 02:00 AM)
    return now_t >= start_t or now_t <= end_t


def match_meal_slot(requested_slot: str, allowed_slots: list[str]) -> str | None:
    """Match 'Lunch' or 'Lunch 1:00 PM' against a kitchen/item's configured meal_slots."""
    req = requested_slot.strip().lower()
    for slot in allowed_slots:
        s = slot.strip().lower()
        if req == s or req.startswith(f"{s} "):
            return slot
    return None