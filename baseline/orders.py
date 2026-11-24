from dataclasses import dataclass
from datetime import UTC, datetime
from math import ceil

from .catalog import DRAW_CENTERS, DRAW_PREP, DRAW_TIMEZONE
from .schedule import DEMO_DRAW_DELAY_SECONDS, demo_collection_time


@dataclass(frozen=True)
class OrderStep:
    label: str
    next_title: str
    next_detail: str


ORDER_STEPS = {
    "awaiting_review": OrderStep(
        "Awaiting review",
        "Order review",
        "Booking opens when your demo order is confirmed.",
    ),
    "approved": OrderStep(
        "Ready to book",
        "Schedule your draw",
        "Your order is confirmed. Choose an available appointment for your draw.",
    ),
    "booked": OrderStep(
        "Booked",
        "Attend your draw",
        f"Your appointment is saved. Your sample report will be ready {DEMO_DRAW_DELAY_SECONDS} seconds after booking.",
    ),
    "collected": OrderStep(
        "Collected",
        "Lab processing",
        "Your sample has been collected. Results are pending.",
    ),
    "results_imported": OrderStep(
        "Results imported",
        "Report review",
        "Your sample report is being prepared for publication.",
    ),
    "published": OrderStep(
        "Published",
        "Review your results",
        "Your report is published and ready to review.",
    ),
}


ORDER_SELECT = """SELECT o.id, o.kind, o.status, o.created_at, o.approved_at, o.collected_at,
                        c.id AS draw_center_id, c.code AS draw_center_code, c.name AS draw_center,
                        p.amount_cents,
                        p.status AS purchase_status, a.id AS appointment_id, a.slot_id, a.starts_at,
                        a.created_at AS booked_at
                 FROM orders o
                 JOIN purchases p ON p.id = o.purchase_id AND p.member_id = o.member_id
                 JOIN draw_centers c ON c.id = o.draw_center_id
                 LEFT JOIN appointments a ON a.order_id = o.id
                 WHERE o.member_id = ?"""


def latest_member_order(db, member_id):
    return db.execute(
        ORDER_SELECT + " ORDER BY o.id DESC LIMIT 1", (member_id,)
    ).fetchone()


def member_order(db, member_id, order_id):
    return db.execute(ORDER_SELECT + " AND o.id = ?", (member_id, order_id)).fetchone()


def member_orders(db, member_id):
    return db.execute(ORDER_SELECT + " ORDER BY o.id", (member_id,)).fetchall()


def draw_center_details(code, name):
    center = DRAW_CENTERS.get(code)
    return {
        "name": name,
        "address": f"{center.area} (demo)" if center else "Demo draw center",
        "timezone": DRAW_TIMEZONE,
    }


def appointment_details(order):
    if order["appointment_id"] is None:
        return None
    return {
        "id": order["appointment_id"],
        "order_id": order["id"],
        "slot_id": order["slot_id"],
        "starts_at": order["starts_at"],
        "draw_center": draw_center_details(order["draw_center_code"], order["draw_center"]),
        "prep": DRAW_PREP,
    }


def demo_collection_wait_ms(order):
    if order and order["status"] in {"booked", "collected", "results_imported"} and order["booked_at"]:
        remaining = demo_collection_time(order["booked_at"]) - datetime.now(UTC)
        return max(0, ceil(remaining.total_seconds() * 1000))
    return None


def member_dashboard(db, member):
    order = latest_member_order(db, member["id"])
    dashboard = {
        "member": dict(member), "order": None, "next_step": None,
        "appointment": None, "demo_collection_wait_ms": demo_collection_wait_ms(order),
    }
    if order is not None:
        status = order["status"]
        step = ORDER_STEPS[status]
        dashboard["order"] = {
            key: order[key] for key in (
                "id", "kind", "status", "created_at", "collected_at", "amount_cents", "purchase_status"
            )
        }
        dashboard["order"].update(draw_center=order["draw_center"], status_label=step.label)
        dashboard["next_step"] = {"title": step.next_title, "detail": step.next_detail}
        dashboard["appointment"] = appointment_details(order)
    return dashboard
