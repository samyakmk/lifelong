from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from .catalog import DRAW_CENTERS, DRAW_TIMEZONE

DRAW_ZONE = ZoneInfo(DRAW_TIMEZONE)
DEMO_DRAW_DELAY_SECONDS = 15


def timestamp(at=None):
    return (at or datetime.now(UTC)).astimezone(UTC).isoformat(timespec="seconds")


def demo_collection_time(booked_at):
    booked = datetime.fromisoformat(booked_at)
    if booked.tzinfo is None:
        booked = booked.replace(tzinfo=UTC)
    return booked + timedelta(seconds=DEMO_DRAW_DELAY_SECONDS)


def draw_date(value):
    if "T" not in value:
        return value[:10]
    return datetime.fromisoformat(value).astimezone(DRAW_ZONE).date().isoformat()


def visit_time(value):
    if not value:
        return "—"
    if len(value) == 10:
        return datetime.fromisoformat(value).strftime("%b %d, %Y")
    at = datetime.fromisoformat(value)
    at = at if at.tzinfo else at.replace(tzinfo=UTC)
    local = at.astimezone(DRAW_ZONE)
    return f"{local:%b %d, %Y} · " + local.strftime("%I:%M %p %Z").lstrip("0")


def seed_slots(db):
    schedules = [
        (center_id, DRAW_CENTERS[code].slot_times)
        for center_id, code in db.execute("SELECT id, code FROM draw_centers ORDER BY id")
        if code in DRAW_CENTERS
    ]
    today = datetime.now(DRAW_ZONE).date()
    rows = []
    for days_ahead in range(1, 15):
        day = today + timedelta(days=days_ahead)
        if day.weekday() < 5:
            rows.extend(
                (center_id, timestamp(datetime.combine(day, clock, DRAW_ZONE)))
                for center_id, slot_times in schedules
                for clock in slot_times
            )
    db.executemany("INSERT OR IGNORE INTO draw_slots (draw_center_id, starts_at) VALUES (?, ?)", rows)
