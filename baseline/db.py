import sqlite3
from contextlib import contextmanager
from pathlib import Path

from flask import current_app, g

from .catalog import DRAW_CENTERS
from .schedule import seed_slots, timestamp

SCHEMA = Path(__file__).with_name("schema.sql")
POSTGRES_SCHEMA = SCHEMA.with_name("schema.postgres.sql")


def get_db():
    if "db" not in g:
        if current_app.config["DEPLOYMENT"] == "local":
            g.db = sqlite3.connect(current_app.config["DATABASE"], timeout=10)
            g.db.row_factory = sqlite3.Row
            g.db.execute("PRAGMA foreign_keys = ON")
        else:
            from .postgres import connect

            g.db = connect(current_app.config["POSTGRES"])
    return g.db


def close_db(_error=None):
    db = g.pop("db", None)
    if db is not None:
        db.close()


@contextmanager
def transaction(db, *, write=False, order_scoped=False):
    if isinstance(db, sqlite3.Connection):
        with db:
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield
    else:
        with db.transaction():
            if write and not order_scoped:
                # Serialize legacy checkout and shared booking slots across services.
                db.execute("SELECT pg_advisory_xact_lock(4833090462597089569)")
            elif not write:
                db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            yield


def lock_order(db, order_id, member_id):
    lock = "" if isinstance(db, sqlite3.Connection) else " FOR UPDATE"
    return db.execute(
        "SELECT status FROM orders WHERE id = ? AND member_id = ?" + lock, (order_id, member_id)
    ).fetchone()


def initialize_reference_data(db):
    db.executemany(
        "INSERT INTO draw_centers (code, name) VALUES (?, ?) ON CONFLICT (code) DO NOTHING",
        [(code, center.name) for code, center in DRAW_CENTERS.items()],
    )
    seed_slots(db)


def initialize_postgres(db):
    with transaction(db, write=True):
        db.execute(POSTGRES_SCHEMA.read_text(encoding="utf-8"))
        initialize_reference_data(db)


def refresh_cloud_slots(db):
    if not isinstance(db, sqlite3.Connection):
        with db.transaction():
            seed_slots(db, only_if_needed=True)


def initialize_sqlite():
    db = get_db()
    with db:
        db.executescript("BEGIN IMMEDIATE;\n" + SCHEMA.read_text(encoding="utf-8"))
        columns = db.execute("PRAGMA table_info(appointments)").fetchall()
        if not any(column["name"] == "slot_id" for column in columns):
            db.execute("ALTER TABLE appointments ADD COLUMN slot_id INTEGER REFERENCES draw_slots(id)")
        order_columns = db.execute("PRAGMA table_info(orders)").fetchall()
        if not any(column["name"] == "approved_at" for column in order_columns):
            db.execute("ALTER TABLE orders ADD COLUMN approved_at TEXT")
        measurements = db.execute("PRAGMA table_info(report_measurements)").fetchall()
        if not any(column["name"] == "display_order" for column in measurements):
            db.execute("ALTER TABLE report_measurements ADD COLUMN display_order INTEGER NOT NULL DEFAULT 0")
            db.execute("UPDATE report_measurements SET display_order = rowid")
        db.execute(
            """UPDATE orders SET status = 'approved', approved_at = COALESCE(approved_at, ?)
               WHERE status = 'awaiting_review'""",
            (timestamp(),),
        )
        db.execute("CREATE UNIQUE INDEX IF NOT EXISTS one_appointment_per_slot ON appointments(slot_id)")
        initialize_reference_data(db)
