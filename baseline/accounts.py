import re
from dataclasses import dataclass

from werkzeug.security import check_password_hash, generate_password_hash

from .catalog import CONSENT_TEXT, CONSENT_VERSION, DEFAULT_DRAW_CENTER_CODE, INTAKE_QUESTIONS, PLAN
from .db import transaction
from .schedule import timestamp

EMAIL = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")


@dataclass(frozen=True)
class Signup:
    email: str
    name: str
    password: str
    goal: str
    prior_testing: str


class EmailInUse(Exception):
    pass


def normalize_email(value):
    return value.strip().lower()


def validate_signup(fields):
    name = " ".join(fields.get("name", "").split())
    email = normalize_email(fields.get("email", ""))
    password = fields.get("password", "")
    errors = {}

    if len(email) > 254 or "\x00" in email or not EMAIL.fullmatch(email):
        errors["email"] = "Enter a valid demo email address."
    if not 1 <= len(name) <= 100 or "\x00" in name:
        errors["name"] = "Enter a name of up to 100 characters."
    if not 1 <= len(password) <= 128:
        errors["password"] = "Enter a password of up to 128 characters."
    for key, (question, choices) in INTAKE_QUESTIONS.items():
        if fields.get(key) not in choices:
            errors[key] = f"Choose an answer for “{question}”"
    if fields.get("consent") != "yes":
        errors["consent"] = "Confirm demo consent to place your order."
    if errors:
        return None, errors
    return Signup(email, name, password, fields["goal"], fields["prior_testing"]), {}


def authenticate_member(db, email, password):
    if "\x00" in email or not 1 <= len(password) <= 128:
        return None
    member = db.execute(
        "SELECT id, password_hash FROM members WHERE email = ?", (normalize_email(email),)
    ).fetchone()
    if member is not None and check_password_hash(member["password_hash"], password):
        return member["id"]
    return None


def create_member(db, signup, checkout_key):
    password_hash = generate_password_hash(signup.password)
    # Serialize the retry lookup and all five writes, including concurrent POSTs.
    with transaction(db, write=True):
        prior = db.execute(
            """SELECT m.id, m.email, m.password_hash
               FROM purchases p JOIN members m ON m.id = p.member_id
               WHERE p.checkout_key = ?""",
            (checkout_key,),
        ).fetchone()
        if prior is not None:
            if prior["email"] == signup.email and check_password_hash(
                prior["password_hash"], signup.password
            ):
                return prior["id"]
            raise EmailInUse
        if db.execute("SELECT 1 FROM members WHERE email = ?", (signup.email,)).fetchone():
            raise EmailInUse

        member_id = db.execute(
            "INSERT INTO members (name, email, password_hash) VALUES (?, ?, ?) RETURNING id",
            (signup.name, signup.email, password_hash),
        ).fetchone()["id"]
        db.execute(
            """INSERT INTO intakes (member_id, goal, prior_testing, draw_time)
               VALUES (?, ?, ?, '')""",
            (member_id, signup.goal, signup.prior_testing),
        )
        db.execute(
            "INSERT INTO consents (member_id, version, consent_text) VALUES (?, ?, ?)",
            (member_id, CONSENT_VERSION, CONSENT_TEXT),
        )
        purchase_id = db.execute(
            """INSERT INTO purchases (member_id, checkout_key, plan_code, amount_cents)
               VALUES (?, ?, ?, ?) RETURNING id""",
            (member_id, checkout_key, PLAN.code, PLAN.amount_cents),
        ).fetchone()["id"]
        db.execute(
            """INSERT INTO orders (member_id, purchase_id, kind, draw_center_id, status, approved_at)
               VALUES (?, ?, 'baseline', (SELECT id FROM draw_centers WHERE code = ?), 'approved', ?)""",
            (member_id, purchase_id, DEFAULT_DRAW_CENTER_CODE, timestamp()),
        )
    return member_id
