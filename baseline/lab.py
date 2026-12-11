import json
import re
from dataclasses import dataclass
from hashlib import sha256

from .db import lock_order, transaction
from .fulfillment import WorkflowError, advance, collect_sample, import_report, publish_report
from .schedule import timestamp

MAX_REPORT_BYTES = 384 * 1024
MAX_MEASUREMENTS = 1000
KIT_ID = re.compile(r"DEMO-[A-Z0-9][A-Z0-9-]{5,39}")
REPORT_ID = re.compile(r"DEMO-[A-Z0-9][A-Z0-9-]{5,63}")
MEASUREMENT_CODE = re.compile(r"[a-z0-9][a-z0-9_.-]{0,47}")
MEASUREMENT_FIELDS = {"code", "name", "group", "value", "unit", "reference_low", "reference_high"}


@dataclass(frozen=True)
class LabPayload:
    kit_id: str
    lab_report_id: str
    digest: str
    measurements: list


def distinct_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate field")
        result[key] = value
    return result


def valid_id(value, pattern):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def valid_label(value, maximum):
    return isinstance(value, str) and 0 < len(value) <= maximum and value.isprintable() and value == value.strip()


def valid_value(value):
    return type(value) in (int, float) and -1e12 <= value <= 1e12


def valid_measurement(row):
    if not isinstance(row, dict) or set(row) != MEASUREMENT_FIELDS:
        return False
    low, high = row["reference_low"], row["reference_high"]
    return (
        valid_id(row["code"], MEASUREMENT_CODE)
        and valid_label(row["name"], 100)
        and valid_label(row["group"], 60)
        and valid_label(row["unit"], 32)
        and valid_value(row["value"])
        and (low is None or valid_value(low))
        and (high is None or valid_value(high))
        and (low is None or high is None or low <= high)
    )


def parse_report(raw):
    if len(raw) > MAX_REPORT_BYTES:
        raise WorkflowError("report_too_large", "Use a JSON report up to 384 KiB.", 413)
    try:
        payload = json.loads(raw.decode("utf-8"), object_pairs_hook=distinct_keys)
    except (ValueError, RecursionError):
        raise WorkflowError("invalid_json", "Upload a valid UTF-8 JSON report with unique field names.", 422) from None
    if (
        not isinstance(payload, dict)
        or set(payload) != {"schema_version", "synthetic", "kit_id", "lab_report_id", "measurements"}
        or type(payload["schema_version"]) is not int
        or payload["schema_version"] != 1
        or payload["synthetic"] is not True
        or not valid_id(payload["kit_id"], KIT_ID)
        or not valid_id(payload["lab_report_id"], REPORT_ID)
    ):
        raise WorkflowError("invalid_report", "Use the version 1 synthetic report format and valid demo IDs.", 422)
    rows = payload["measurements"]
    if not isinstance(rows, list) or not 1 <= len(rows) <= MAX_MEASUREMENTS:
        raise WorkflowError("invalid_measurement_count", "Include between 1 and 1,000 measurements.", 422)
    codes = set()
    for index, row in enumerate(rows, start=1):
        if not valid_measurement(row) or row["code"] in codes:
            raise WorkflowError("invalid_measurement", f"Check the fields and unique code in measurement {index}.", 422)
        codes.add(row["code"])
        for key in ("value", "reference_low", "reference_high"):
            if row[key] is not None:
                row[key] = float(row[key])
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    return LabPayload(payload["kit_id"], payload["lab_report_id"], sha256(canonical).hexdigest(), rows)


def require_order(db, member_id, order_id):
    order = lock_order(db, order_id, member_id)
    if order is None:
        raise WorkflowError("order_not_found", "Order not found.", 404)
    return order["status"]


def audit(db, order_id, action, actor, at):
    db.execute(
        "INSERT INTO lab_audit_events (order_id, action, actor, occurred_at) VALUES (?, ?, ?, ?)",
        (order_id, action, actor, at),
    )


def receive_kit(db, member_id, order_id, kit_id, actor):
    if not valid_id(kit_id, KIT_ID):
        raise WorkflowError("invalid_kit", "Enter a synthetic kit ID such as DEMO-KIT-001.", 422)
    with transaction(db, write=True, order_scoped=True):
        status = require_order(db, member_id, order_id)
        kit = db.execute("SELECT kit_id FROM lab_kits WHERE order_id = ?", (order_id,)).fetchone()
        if kit is not None and kit["kit_id"] == kit_id:
            return
        if kit is not None or status not in {"approved", "booked", "collected"}:
            raise WorkflowError("kit_unavailable", "This order cannot accept a new kit.")
        inserted = db.execute(
            "INSERT INTO lab_kits (order_id, kit_id) VALUES (?, ?) ON CONFLICT (kit_id) DO NOTHING",
            (order_id, kit_id),
        )
        if not inserted.rowcount:
            raise WorkflowError("kit_in_use", "That kit ID is already registered.")
        at = timestamp()
        if status != "collected":
            collect_sample(db, order_id, at)
        audit(db, order_id, "received", actor, at)


def import_lab_report(db, member_id, order_id, payload, actor):
    with transaction(db, write=True, order_scoped=True):
        status = require_order(db, member_id, order_id)
        kit = db.execute("SELECT kit_id FROM lab_kits WHERE order_id = ?", (order_id,)).fetchone()
        if kit is None or kit["kit_id"] != payload.kit_id:
            raise WorkflowError("kit_mismatch", "The report kit ID must match the received kit on this order.")
        existing = db.execute(
            "SELECT lab_report_id, payload_digest FROM lab_imports WHERE order_id = ?", (order_id,)
        ).fetchone()
        if existing is not None and existing["lab_report_id"] == payload.lab_report_id and existing["payload_digest"] == payload.digest:
            return
        if status != "collected" or existing is not None:
            raise WorkflowError("report_conflict", "This order already has results or is awaiting collection.")
        inserted = db.execute(
            """INSERT INTO lab_imports (order_id, lab_report_id, payload_digest) VALUES (?, ?, ?)
               ON CONFLICT (lab_report_id) DO NOTHING""",
            (order_id, payload.lab_report_id, payload.digest),
        )
        if not inserted.rowcount:
            raise WorkflowError("duplicate_report_id", "That lab report ID has already been used.")
        at = timestamp()
        import_report(db, order_id, {"summary": "Synthetic lab panel", "measurements": payload.measurements}, at)
        advance(db, order_id, "results_imported")
        audit(db, order_id, "imported", actor, at)


def publish_lab_report(db, member_id, order_id, actor):
    with transaction(db, write=True, order_scoped=True):
        status = require_order(db, member_id, order_id)
        imported = db.execute("SELECT 1 FROM lab_imports WHERE order_id = ?", (order_id,)).fetchone()
        if imported is None or status not in {"results_imported", "published"}:
            raise WorkflowError("missing_draft", "Import a report for the received kit before publishing.")
        if status == "published":
            return
        at = timestamp()
        audit(db, order_id, "published", actor, at)
        publish_report(db, order_id, at)
