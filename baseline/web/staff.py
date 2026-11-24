from flask import Blueprint, abort, g, redirect, render_template, request, session, url_for

from ..catalog import INTAKE_QUESTIONS
from ..db import get_db
from ..demo_identity import authenticate_staff
from ..fulfillment import publish_due_demo_reports
from ..orders import ORDER_STEPS, member_orders
from ..results import reference_text, staff_reports
from .live import render_live_page
from .security import change_identity, valid_form

staff = Blueprint("staff", __name__, url_prefix="/staff")
LEGACY_DRAW_TIMES = {"morning": "Morning", "afternoon": "Afternoon", "flexible": "Either works"}
ORDER_PROGRESS = {
    "awaiting_review": "Awaiting order approval",
    "approved": "Awaiting member booking",
    "booked": "Sample report pending",
    "collected": "Preparing sample report",
    "results_imported": "Awaiting publication",
    "published": "Report available",
}


@staff.before_request
def authorize():
    g.staff = get_db().execute(
        "SELECT id, email FROM staff_users WHERE id = ?", (session.get("staff_id"),)
    ).fetchone()
    if request.endpoint != "staff.index" and g.staff is None:
        if request.method == "POST":
            abort(403)
        return redirect(url_for("staff.index"), code=303)
    if not valid_form():
        return render_template(
            "staff/error.html", title="This form has expired",
            message="Open the staff queue to continue.",
        ), 400
    if g.staff is not None and request.endpoint != "staff.sign_out":
        publish_due_demo_reports(get_db())
    return None


@staff.route("", methods=["GET", "POST"])
def index():
    db = get_db()
    if g.staff is None:
        email, error = "", None
        if request.method == "POST":
            email = request.form.get("email", "")
            staff_id = authenticate_staff(db, email, request.form.get("password", ""))
            if staff_id is not None:
                change_identity("staff_id", staff_id)
                return redirect(url_for("staff.index"), code=303)
            error = "That staff email and password didn’t match."
        return render_template("staff/sign_in.html", email=email, error=error), 401 if error else 200

    if request.method == "POST":
        return redirect(url_for("staff.index"), code=303)
    queue = db.execute(
        """SELECT m.id, m.name, m.email, o.id AS order_id, o.status, o.kind,
                  (SELECT COUNT(*) FROM orders p WHERE p.member_id = m.id AND p.status = 'published')
                     AS published_draws
           FROM members m
           LEFT JOIN orders o ON o.id = (SELECT MAX(lo.id) FROM orders lo WHERE lo.member_id = m.id)
           ORDER BY CASE o.status
                        WHEN 'awaiting_review' THEN 0 WHEN 'results_imported' THEN 1
                        WHEN 'collected' THEN 2 WHEN 'booked' THEN 3
                        WHEN 'approved' THEN 4 ELSE 5 END,
                    o.id DESC, m.id DESC"""
    ).fetchall()
    return render_live_page("staff/queue.html", queue, queue=queue, steps=ORDER_STEPS, progress=ORDER_PROGRESS)


@staff.get("/members/<int:member_id>")
def case(member_id):
    if not 0 < member_id <= 2**63 - 1:
        abort(404)
    db = get_db()
    with db:
        db.execute("BEGIN")
        member = db.execute(
            "SELECT id, name, email, created_at FROM members WHERE id = ?", (member_id,)
        ).fetchone()
        if member is None:
            abort(404)
        intake = db.execute("SELECT * FROM intakes WHERE member_id = ?", (member_id,)).fetchone()
        consents = db.execute(
            "SELECT version, accepted_at FROM consents WHERE member_id = ? ORDER BY id", (member_id,)
        ).fetchall()
        orders = member_orders(db, member_id)
        reports = {report["order_id"]: report for report in staff_reports(db, member_id)}
    return render_live_page(
        "staff/case.html", (member, intake, consents, orders, reports),
        member=member, intake=intake, consents=consents, orders=orders, reports=reports,
        questions=INTAKE_QUESTIONS, draw_times=LEGACY_DRAW_TIMES, steps=ORDER_STEPS,
        reference_text=reference_text,
    )


@staff.post("/sign-out")
def sign_out():
    change_identity("staff_id")
    return redirect(url_for("staff.index"), code=303)
