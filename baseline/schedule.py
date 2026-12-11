from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from .catalog import DRAW_CENTERS, DRAW_TIMEZONE

DRAW_ZONE = ZoneInfo(DRAW_TIMEZONE)


def timestamp(at=None):
    return (at or datetime.now(UTC)).astimezone(UTC).isoformat(timespec="seconds")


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


def seed_slots(db, *, only_if_needed=False):
    schedules = [
        (center["id"], DRAW_CENTERS[center["code"]].slot_times)
        for center in db.execute("SELECT id, code FROM draw_centers ORDER BY id")
        if center["code"] in DRAW_CENTERS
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
    if only_if_needed and rows and db.execute(
        "SELECT 1 FROM draw_slots WHERE draw_center_id = ? AND starts_at = ?", rows[-1]
    ).fetchone():
        return
    db.executemany(
        """INSERT INTO draw_slots (draw_center_id, starts_at) VALUES (?, ?)
           ON CONFLICT (draw_center_id, starts_at) DO NOTHING""",
        rows,
    )
