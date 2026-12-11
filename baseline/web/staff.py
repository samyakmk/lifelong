from time import time

from flask import Blueprint, abort, current_app, g, redirect, render_template, request, session, url_for

from ..catalog import INTAKE_QUESTIONS
from ..db import get_db, transaction
from ..fulfillment import WorkflowError
from ..google_staff import StaffGoogleError
from ..lab import LAB_INTAKE_STATUSES, MAX_REPORT_BYTES, import_lab_report, parse_report, publish_lab_report, receive_kit
from ..orders import ORDER_STEPS, member_orders
from ..results import reference_text, staff_reports
from .live import render_live_page
from .security import change_identity, valid_form

staff = Blueprint("staff", __name__, url_prefix="/staff")
LEGACY_DRAW_TIMES = {"morning": "Morning", "afternoon": "Afternoon", "flexible": "Either works"}
ORDER_PROGRESS = {
    "awaiting_review": "Awaiting order approval",
    "approved": "Awaiting member booking",
    "booked": "Awaiting specimen",
    "collected": "Awaiting lab report",
    "results_imported": "Awaiting publication",
    "published": "Report available",
}


@staff.before_request
def authorize():
    google = current_app.config["STAFF_GOOGLE"]
    staff_session = session.get("staff_google")
    g.staff = bool(
        google and staff_session and staff_session["email"] == google.email and time() < staff_session["expires"]
    )
    if staff_session and not g.staff:
        change_identity("staff_google")
    if not g.staff and request.endpoint not in {"staff.index", "staff.google_sign_in", "staff.google_callback"}:
        if request.method == "POST":
            abort(403)
        return redirect(url_for("staff.index"), code=303)
    if request.endpoint == "staff.upload_report":
        request.max_content_length = MAX_REPORT_BYTES + 16 * 1024
        request.max_form_parts = 4
    if not valid_form():
        return render_template(
            "staff/error.html", title="This form has expired",
            message="Open the staff queue to continue.",
        ), 400
    return None


@staff.errorhandler(WorkflowError)
def workflow_error(error):
    member_id = request.view_args["member_id"]
    order_id = request.view_args["order_id"]
    return render_template(
        "staff/error.html", title="Lab action couldn't be completed", message=str(error),
        back_url=url_for("staff.case", member_id=member_id, _anchor=f"order-{order_id}"),
    ), error.status


@staff.errorhandler(413)
def upload_too_large(_error):
    return render_template("staff/error.html", title="Report too large", message="Use a JSON report up to 384 KiB."), 413


@staff.get("")
def index():
    if not g.staff:
        return sign_in_page()
    queue = get_db().execute(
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


def sign_in_page(error=None, status=200):
    google = current_app.config["STAFF_GOOGLE"]
    if google is None:
        error, status = "Google sign-in hasn’t been configured for this server.", 503
    return render_template("staff/sign_in.html", google_enabled=google is not None, error=error), status


@staff.post("/google")
def google_sign_in():
    if g.staff:
        return redirect(url_for("staff.index"), code=303)
    google = current_app.config["STAFF_GOOGLE"]
    if google is None:
        return sign_in_page()
    scheme = "https" if current_app.config["DEPLOYMENT"] == "staff" else request.scheme
    redirect_uri = url_for("staff.google_callback", _external=True, _scheme=scheme)
    flow, location = google.begin(redirect_uri)
    session["staff_google_flow"] = flow
    return redirect(location, code=303)


@staff.get("/google/callback")
def google_callback():
    google = current_app.config["STAFF_GOOGLE"]
    flow = session.pop("staff_google_flow", None)
    if google is None:
        return sign_in_page()
    if request.args.get("error"):
        return sign_in_page("Google sign-in was canceled. Try again.", 403)
    try:
        identity = google.complete(flow, request.args.get("code"), request.args.get("state"))
    except StaffGoogleError as error:
        return sign_in_page(str(error), 403)
    change_identity("staff_google", identity)
    return redirect(url_for("staff.index"), code=303)


@staff.get("/members/<int:member_id>")
def case(member_id):
    if not 0 < member_id <= 2**63 - 1:
        abort(404)
    db = get_db()
    with transaction(db):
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
        lab_sources = {row["order_id"]: dict(row) for row in db.execute(
            """SELECT k.order_id, k.kit_id, i.lab_report_id FROM lab_kits k
               JOIN orders o ON o.id = k.order_id LEFT JOIN lab_imports i ON i.order_id = k.order_id
               WHERE o.member_id = ?""",
            (member_id,),
        )}
        audit_events = {}
        for row in db.execute(
            """SELECT e.order_id, e.action, e.actor, e.occurred_at FROM lab_audit_events e
               JOIN orders o ON o.id = e.order_id WHERE o.member_id = ?
               ORDER BY e.occurred_at, CASE e.action WHEN 'received' THEN 0 WHEN 'imported' THEN 1 ELSE 2 END""",
            (member_id,),
        ):
            audit_events.setdefault(row["order_id"], []).append(row)
    return render_live_page(
        "staff/case.html", (member, intake, consents, orders, reports, lab_sources, audit_events),
        member=member, intake=intake, consents=consents, orders=orders, reports=reports,
        lab_sources=lab_sources, audit_events=audit_events,
        questions=INTAKE_QUESTIONS, draw_times=LEGACY_DRAW_TIMES, steps=ORDER_STEPS,
        reference_text=reference_text, lab_intake_statuses=LAB_INTAKE_STATUSES,
    )


def case_after_action(member_id, order_id):
    return redirect(url_for("staff.case", member_id=member_id, _anchor=f"order-{order_id}"), code=303)


@staff.url_value_preprocessor
def validate_order_path(_endpoint, values):
    if values and "order_id" in values and any(not 0 < value <= 2**63 - 1 for value in values.values()):
        abort(404)


@staff.post("/members/<int:member_id>/orders/<int:order_id>/receive-kit")
def register_kit(member_id, order_id):
    receive_kit(get_db(), member_id, order_id, request.form.get("kit_id", "").strip(), session["staff_google"]["email"])
    return case_after_action(member_id, order_id)


@staff.post("/members/<int:member_id>/orders/<int:order_id>/import")
def upload_report(member_id, order_id):
    reports = request.files.getlist("report")
    if len(reports) != 1 or not reports[0].filename:
        raise WorkflowError("missing_report", "Choose one synthetic JSON report to upload.", 422)
    payload = parse_report(reports[0].stream.read(MAX_REPORT_BYTES + 1))
    import_lab_report(get_db(), member_id, order_id, payload, session["staff_google"]["email"])
    return case_after_action(member_id, order_id)


@staff.post("/members/<int:member_id>/orders/<int:order_id>/import-sample")
def import_sample(member_id, order_id):
    import_lab_report(get_db(), member_id, order_id, payload=None, actor=session["staff_google"]["email"])
    return case_after_action(member_id, order_id)


@staff.post("/members/<int:member_id>/orders/<int:order_id>/publish")
def release_report(member_id, order_id):
    publish_lab_report(get_db(), member_id, order_id, session["staff_google"]["email"])
    return case_after_action(member_id, order_id)


@staff.post("/sign-out")
def sign_out():
    change_identity("staff_google")
    session.pop("staff_google_flow", None)
    return redirect(url_for("staff.index"), code=303)
