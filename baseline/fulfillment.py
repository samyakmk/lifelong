import json
from datetime import UTC, datetime
from pathlib import Path

from .catalog import DRAW_CENTERS
from .orders import appointment_details, draw_center_details, latest_member_order, member_order
from .schedule import demo_collection_time, timestamp

FIXTURES = Path(__file__).with_name("fixtures")


class WorkflowError(Exception):
    def __init__(self, code, message, status=409):
        super().__init__(message)
        self.code = code
        self.status = status


FULFILLMENT_STEPS = {
    "collect": ("booked", "collected"),
    "import": ("collected", "results_imported"),
    "publish": ("results_imported", "published"),
}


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
    with db:
        db.execute("BEGIN IMMEDIATE")
        order = member_order(db, member_id, order_id)
        if order is None:
            raise WorkflowError("order_not_found", "Order not found.", 404)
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
        "INSERT INTO reports (order_id, summary, imported_at) VALUES (?, ?, ?)",
        (order_id, report["summary"], at),
    ).lastrowid
    db.executemany(
        """INSERT INTO report_measurements
           (report_id, code, name, group_name, value, unit, reference_low, reference_high)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        [
            (report_id, row["code"], row["name"], row["group"], row["value"], row["unit"],
             row.get("reference_low"), row.get("reference_high"))
            for row in report["measurements"]
        ],
    )


def apply_fulfillment_step(db, order_id, action, at, report=None):
    if action == "collect":
        db.execute("UPDATE orders SET collected_at = ? WHERE id = ?", (at, order_id))
    elif action == "import":
        import_report(db, order_id, report if report is not None else fixture("sample-report.json"), at)
    elif action == "publish":
        updated = db.execute(
            "UPDATE reports SET published_at = ? WHERE order_id = ? AND published_at IS NULL",
            (at, order_id),
        )
        if not updated.rowcount:
            raise WorkflowError("missing_draft", "Import a report draft before publishing.")
    advance(db, order_id, FULFILLMENT_STEPS[action][1])


def publish_due_demo_reports(db, member_id=None):
    pending = """SELECT o.id, a.created_at FROM orders o JOIN appointments a ON a.order_id = o.id
                 WHERE o.status IN ('booked', 'collected', 'results_imported')"""
    params = ()
    if member_id is not None:
        pending += " AND o.member_id = ?"
        params = (member_id,)

    now = datetime.now(UTC)
    due = []
    for order in db.execute(pending, params):
        collected_at = demo_collection_time(order["created_at"])
        if collected_at <= now:
            due.append((order["id"], collected_at.isoformat(timespec="milliseconds")))
    if not due:
        return

    processed_at = now.isoformat(timespec="milliseconds")
    with db:
        db.execute("BEGIN IMMEDIATE")
        for order_id, collected_at in due:
            status = db.execute("SELECT status FROM orders WHERE id = ?", (order_id,)).fetchone()["status"]
            for action, at in (("collect", collected_at), ("import", processed_at), ("publish", processed_at)):
                before, after = FULFILLMENT_STEPS[action]
                if status == before:
                    apply_fulfillment_step(db, order_id, action, at)
                    status = after
