import json
from datetime import UTC, datetime
from pathlib import Path

from .catalog import DRAW_CENTERS, PLAN
from .db import lock_order, transaction
from .orders import appointment_details, draw_center_details, latest_member_order, member_order
from .schedule import timestamp

FIXTURES = Path(__file__).with_name("fixtures")


class WorkflowError(Exception):
    def __init__(self, code, message, status=409):
        super().__init__(message)
        self.code = code
        self.status = status


def fixture(name):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def advance(db, order_id, status):
    db.execute("UPDATE orders SET status = ? WHERE id = ?", (status, order_id))


def save_appointment(db, order_id, slot):
    db.execute(
        "INSERT INTO appointments (order_id, slot_id, starts_at, created_at) VALUES (?, ?, ?, ?)",
        (order_id, slot["id"], slot["starts_at"], datetime.now(UTC).isoformat(timespec="milliseconds")),
    )
    advance(db, order_id, "booked")


def create_follow_up_order(db, member_id, center_id, *, checkout_key, amount_cents):
    purchase_id = db.execute(
        """INSERT INTO purchases (member_id, checkout_key, plan_code, amount_cents)
           VALUES (?, ?, ?, ?) RETURNING id""",
        (member_id, checkout_key, PLAN.code, amount_cents),
    ).fetchone()["id"]
    db.execute(
        """INSERT INTO orders (member_id, purchase_id, draw_center_id, kind, status, approved_at)
           VALUES (?, ?, ?, 'follow_up', 'approved', ?)""",
        (member_id, purchase_id, center_id, timestamp()),
    )


def start_follow_up(db, member_id, completed_order_id):
    with transaction(db, write=True):
        order = latest_member_order(db, member_id)
        # The completed order also identifies the form so retries cannot start another test.
        if order and order["id"] == completed_order_id and order["status"] == "published":
            create_follow_up_order(
                db, member_id, order["draw_center_id"],
                checkout_key=f"follow-up:{completed_order_id}", amount_cents=0,
            )


def available_slots(db, member_id, order_id=None, *, center_code=None):
    order = (
        latest_member_order(db, member_id) if order_id is None else member_order(db, member_id, order_id)
    )
    if order is None and order_id is not None:
        raise WorkflowError("order_not_found", "Order not found.", 404)
    availability = {
        "order_id": order["id"] if order else None,
        "status": order["status"] if order else None,
        "draw_center": draw_center_details(order["draw_center_code"], order["draw_center"]) if order else None,
        "slots": [],
    }
    if order and order["status"] == "approved":
        if center_code is not None:
            availability["draw_center"] = draw_center_details(center_code, DRAW_CENTERS[center_code].name)
        availability["slots"] = [
            dict(slot) for slot in db.execute(
                """SELECT s.id, s.starts_at FROM draw_slots s
                   JOIN draw_centers c ON c.id = s.draw_center_id
                   WHERE c.code = ? AND s.starts_at > ?
                   AND NOT EXISTS (SELECT 1 FROM appointments a WHERE a.slot_id = s.id)
                   ORDER BY s.starts_at""",
                (center_code or order["draw_center_code"], timestamp()),
            )
        ]
    return availability


def book_slot(db, member_id, order_id, slot_id, *, center_code=None):
    with transaction(db, write=True):
        if lock_order(db, order_id, member_id) is None:
            raise WorkflowError("order_not_found", "Order not found.", 404)
        order = member_order(db, member_id, order_id)
        selected_center = center_code or order["draw_center_code"]
        existing = appointment_details(order)
        if existing:
            if existing["slot_id"] == slot_id and selected_center == order["draw_center_code"]:
                return existing
            raise WorkflowError("already_booked", "This order already has an appointment.")
        if order["status"] != "approved":
            raise WorkflowError("order_not_approved", "This order must be approved before booking.")

        slot = db.execute(
            """SELECT s.id, s.starts_at, s.draw_center_id FROM draw_slots s
               JOIN draw_centers c ON c.id = s.draw_center_id
               WHERE s.id = ? AND c.code = ? AND s.starts_at > ?
               AND NOT EXISTS (SELECT 1 FROM appointments a WHERE a.slot_id = s.id)""",
            (slot_id, selected_center, timestamp()),
        ).fetchone()
        if slot is None:
            raise WorkflowError("slot_unavailable", "This slot is unavailable. Choose another time.")
        if slot["draw_center_id"] != order["draw_center_id"]:
            db.execute("UPDATE orders SET draw_center_id = ? WHERE id = ?", (slot["draw_center_id"], order_id))
        save_appointment(db, order["id"], slot)
        return appointment_details(member_order(db, member_id, order_id))


def import_report(db, order_id, report, at):
    report_id = db.execute(
        "INSERT INTO reports (order_id, summary, imported_at) VALUES (?, ?, ?) RETURNING id",
        (order_id, report["summary"], at),
    ).fetchone()["id"]
    db.executemany(
        """INSERT INTO report_measurements
           (report_id, code, name, group_name, value, unit, reference_low, reference_high, display_order)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        [
            (report_id, row["code"], row["name"], row["group"], row["value"], row["unit"],
             row.get("reference_low"), row.get("reference_high"), position)
            for position, row in enumerate(report["measurements"])
        ],
    )


def collect_sample(db, order_id, at):
    db.execute("UPDATE orders SET status = 'collected', collected_at = ? WHERE id = ?", (at, order_id))

def publish_report(db, order_id, at):
    updated = db.execute(
        "UPDATE reports SET published_at = ? WHERE order_id = ? AND published_at IS NULL",
        (at, order_id),
    )
    if not updated.rowcount:
        raise WorkflowError("missing_draft", "Import a report draft before publishing.")
    advance(db, order_id, "published")
