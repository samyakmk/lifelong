import hashlib
import re
import secrets
from datetime import UTC, datetime, timedelta

from flask import Blueprint, current_app, g, jsonify, request

from .accounts import EmailInUse, authenticate_member, create_member, validate_signup
from .catalog import CONSENT_TEXT, INTAKE_QUESTIONS, PLAN
from .chat import MAX_QUESTION_LENGTH, SUGGESTIONS, answer_question, valid_question
from .db import close_db, get_db, refresh_cloud_slots, transaction
from .fulfillment import WorkflowError, available_slots, book_slot
from .orders import member_dashboard
from .results import has_published_lab_import, insights, published_reports, trends
from .schedule import timestamp

api = Blueprint("api", __name__, url_prefix="/api/v1")
TOKEN_LIFETIME = timedelta(hours=24)
TOKEN_FORMAT = re.compile(r"[A-Za-z0-9_-]{43}")
REGISTRATION_FIELDS = ("name", "email", "password", *INTAKE_QUESTIONS, "consent")


def api_error(code, message, status):
    return jsonify(error={"code": code, "message": message}), status


def valid_id(value):
    return type(value) is int and 0 < value <= 2**63 - 1


def token_digest(token):
    return hashlib.sha256(token.encode("ascii")).hexdigest()


@api.before_request
def authorize():
    if request.endpoint in {"api.sign_in", "api.registration_form", "api.register"}:
        return None
    auth = request.authorization
    if auth is not None and auth.type == "bearer" and TOKEN_FORMAT.fullmatch(auth.token or ""):
        g.token_digest = token_digest(auth.token)
        g.api_member = get_db().execute(
            """SELECT m.id, m.name, m.email FROM member_tokens t JOIN members m ON m.id = t.member_id
               WHERE t.token_digest = ? AND t.revoked_at IS NULL AND t.expires_at > ?""",
            (g.token_digest, timestamp()),
        ).fetchone()
        if g.api_member is not None:
            return None
    response, status = api_error("unauthorized", "A valid member bearer token is required.", 401)
    response.headers["WWW-Authenticate"] = "Bearer"
    return response, status


@api.errorhandler(WorkflowError)
def workflow_error(error):
    return api_error(error.code, str(error), error.status)


@api.errorhandler(413)
def body_too_large(_error):
    return api_error("body_too_large", "The request body is too large.", 413)


def issue_session(db, member_id):
    token = secrets.token_urlsafe(32)
    expires_at = timestamp(datetime.now(UTC) + TOKEN_LIFETIME)
    with transaction(db, write=True):
        db.execute(
            "INSERT INTO member_tokens (token_digest, member_id, expires_at) VALUES (?, ?, ?)",
            (token_digest(token), member_id, expires_at),
        )
    return jsonify(access_token=token, token_type="Bearer", expires_at=expires_at)


@api.post("/auth/sign-in")
def sign_in():
    fields = request.get_json(silent=True)
    if not isinstance(fields, dict):
        return api_error("invalid_request", "Send an email and password as JSON.", 400)
    email, password = fields.get("email"), fields.get("password")
    if not isinstance(email, str) or not isinstance(password, str) or len(email) > 254:
        return api_error("invalid_request", "Send an email and password as JSON strings.", 400)
    db = get_db()
    member_id = authenticate_member(db, email, password)
    if member_id is None:
        return api_error("invalid_credentials", "That email and password didn’t match.", 401)
    return issue_session(db, member_id)


@api.get("/auth/register")
def registration_form():
    return jsonify(
        checkout_key=secrets.token_urlsafe(32),
        consent_text=CONSENT_TEXT,
        plan={"name": PLAN.name, "price": PLAN.price, "visits_per_year": PLAN.visits_per_year},
        questions=[
            {
                "key": key,
                "label": question,
                "choices": [{"value": value, "label": label} for value, label in choices.items()],
            }
            for key, (question, choices) in INTAKE_QUESTIONS.items()
        ],
    )


@api.post("/auth/register")
def register():
    fields = request.get_json(silent=True)
    if not isinstance(fields, dict) or any(
        not isinstance(fields.get(key, ""), str) for key in REGISTRATION_FIELDS
    ):
        return api_error("invalid_request", "Send registration fields as JSON strings.", 400)
    checkout_key = fields.get("checkout_key")
    if not isinstance(checkout_key, str) or not TOKEN_FORMAT.fullmatch(checkout_key):
        return api_error("invalid_request", "Open a fresh registration form to continue.", 400)

    signup, errors = validate_signup(fields)
    if errors:
        return api_error("invalid_registration", next(iter(errors.values())), 422)

    db = get_db()
    try:
        member_id = create_member(db, signup, f"mobile:{checkout_key}")
    except EmailInUse:
        return api_error("email_in_use", "An account is already using this email. Sign in to continue.", 409)
    return issue_session(db, member_id), 201


@api.post("/auth/sign-out")
def sign_out():
    db = get_db()
    with transaction(db, write=True):
        db.execute(
            "UPDATE member_tokens SET revoked_at = ? WHERE token_digest = ?",
            (timestamp(), g.token_digest),
        )
    return "", 204


@api.get("/member")
def dashboard():
    return jsonify(**member_dashboard(get_db(), g.api_member), demo_collection_wait_ms=None)


@api.get("/member/slots")
def slots():
    order_id = None
    raw = request.args.get("order_id")
    if raw is not None:
        if not raw.isascii() or not raw.isdecimal() or len(raw) > 19 or not valid_id(int(raw)):
            return api_error("invalid_request", "Use a positive integer order_id.", 400)
        order_id = int(raw)
    db = get_db()
    refresh_cloud_slots(db)
    return jsonify(available_slots(db, g.api_member["id"], order_id))


@api.post("/member/book")
def book():
    fields = request.get_json(silent=True)
    if not isinstance(fields, dict) or not all(valid_id(fields.get(key)) for key in ("order_id", "slot_id")):
        return api_error("invalid_request", "Send positive integer order_id and slot_id fields.", 400)
    appointment = book_slot(get_db(), g.api_member["id"], fields["order_id"], fields["slot_id"])
    return jsonify(appointment=appointment)


@api.get("/member/reports")
def reports():
    return jsonify(reports=published_reports(get_db(), g.api_member["id"]), demo_collection_wait_ms=None)


@api.get("/member/reports/<int:report_id>")
def report(report_id):
    matches = published_reports(get_db(), g.api_member["id"], report_id) if valid_id(report_id) else []
    if not matches:
        return api_error("report_not_found", "Report not found.", 404)
    return jsonify(report=matches[0])


@api.get("/member/trends")
def member_trends():
    return jsonify(trends=trends(published_reports(get_db(), g.api_member["id"])))


@api.get("/member/insights")
def member_insights():
    return jsonify(insights=insights(published_reports(get_db(), g.api_member["id"])))


@api.get("/member/chat")
def suggestions():
    return jsonify(suggestions=list(SUGGESTIONS))


@api.post("/member/chat")
def chat():
    fields = request.get_json(silent=True)
    question = fields.get("question") if isinstance(fields, dict) else None
    if not valid_question(question):
        return api_error("invalid_request", f"Enter a question of up to {MAX_QUESTION_LENGTH} characters.", 400)
    db = get_db()
    member_id = g.api_member["id"]
    with transaction(db):
        reports = published_reports(db, member_id)
        use_model = not has_published_lab_import(db, member_id)
    close_db()
    return jsonify(answer_question(
        reports, question.strip(), api_key=current_app.config["CHATGPT_API_KEY"] if use_model else None,
        model=current_app.config["CHAT_MODEL"],
    ))
