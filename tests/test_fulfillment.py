import json
import re
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from io import BytesIO
from itertools import product
from unittest.mock import patch
from urllib.error import URLError

from baseline import create_app
from baseline.catalog import INTAKE_QUESTIONS
from baseline.db import get_db
from baseline.demo_identity import PREPARED_EMAIL, PREPARED_PASSWORD
from baseline.fulfillment import advance, collect_sample, fixture, import_report, publish_report
from baseline.lab import MAX_REPORT_BYTES
from baseline.seed import seed_prepared_member

PREFIX = "/api/v1"
MEMBER_PASSWORD = "demo"
LDL_QUESTION = "What changed in my LDL cholesterol since my first test?"
STAFF_EMAIL = "owner@example.test"


def hidden(response, field):
    return re.search(rb'name="' + field.encode() + rb'" value="([^"]+)"', response.data)[1].decode()


class FulfillmentTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.app = create_app(directory.name, staff_google_settings={
            "LIFELONG_STAFF_GOOGLE_CLIENT_ID": "test-client",
            "LIFELONG_STAFF_GOOGLE_CLIENT_SECRET": "test-secret",
            "LIFELONG_STAFF_GOOGLE_EMAIL": STAFF_EMAIL,
        })
        self.app.testing = True
        self.client = self.app.test_client()
        self.staff = self.app.test_client()

    def enroll(self, name="Jordan Rowan", email="jordan@example.test", *, goal="establish_baseline", prior_testing="no"):
        browser = self.app.test_client()
        form = browser.get("/join")
        response = browser.post("/join", data={
            "csrf_token": hidden(form, "csrf_token"),
            "checkout_key": hidden(form, "checkout_key"),
            "email": email, "name": name, "password": MEMBER_PASSWORD,
            "goal": goal, "prior_testing": prior_testing,
            "consent": "yes",
        })
        self.assertEqual(response.status_code, 303)
        auth = self.bearer(email, MEMBER_PASSWORD)
        member = self.client.get(PREFIX + "/member", headers=auth).json
        return browser, auth, member["member"]["id"], member["order"]["id"]

    def bearer(self, email, password):
        response = self.client.post(PREFIX + "/auth/sign-in", json={"email": email, "password": password})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        return {"Authorization": "Bearer " + response.json["access_token"]}

    def staff_login(self):
        with self.staff.session_transaction() as session:
            session["staff_google"] = {"email": STAFF_EMAIL, "expires": datetime.now(UTC).timestamp() + 3600}

    def lab_post(self, member_id, order_id, action, data=None):
        case_path = f"/staff/members/{member_id}"
        token = hidden(self.staff.get(case_path), "csrf_token")
        return self.staff.post(f"{case_path}/orders/{order_id}/{action}", data={"csrf_token": token, **(data or {})})

    def lab_payload(self, order_id):
        rows = fixture("sample-report.json")["measurements"]
        return {
            "schema_version": 1, "synthetic": True, "kit_id": f"DEMO-KIT-{order_id:03d}",
            "lab_report_id": f"DEMO-REPORT-{order_id:03d}",
            "measurements": [{"reference_low": None, "reference_high": None, **row} for row in rows],
        }

    def upload(self, member_id, order_id, payload):
        raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        return self.lab_post(member_id, order_id, "import", {"report": (BytesIO(raw), "lab.json")})

    def publish_lab(self, member_id, order_id):
        payload = self.lab_payload(order_id)
        self.assertEqual(self.lab_post(member_id, order_id, "receive-kit", {"kit_id": payload["kit_id"]}).status_code, 303)
        self.assertEqual(self.upload(member_id, order_id, payload).status_code, 303)
        self.assertEqual(self.lab_post(member_id, order_id, "publish").status_code, 303)

    def live_revision(self, client, path):
        response = client.head(path)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertEqual(response.data, b"")
        return response.headers["X-Lifelong-Revision"]

    def booking(self, auth, order_id, slot_id):
        return self.client.post(
            PREFIX + "/member/book", headers=auth, json={"order_id": order_id, "slot_id": slot_id}
        )

    def prepared(self):
        with self.app.app_context():
            db = get_db()
            first = seed_prepared_member(db)
            self.assertEqual(seed_prepared_member(db), first)
        return self.bearer(PREPARED_EMAIL, PREPARED_PASSWORD)

    def test_legacy_staff_password_and_session_do_not_authorize(self):
        self.assertEqual(self.staff.post("/staff", data={"username": "staff", "password": "staff"}).status_code, 405)
        with self.staff.session_transaction() as session:
            session["staff_id"] = 1
        self.assertIn(b"Sign in with Google", self.staff.get("/staff").data)
        self.assertEqual(self.staff.get("/staff/members/1").status_code, 303)

    def test_existing_report_measurements_keep_their_order_after_upgrade(self):
        auth = self.prepared()
        before = self.client.get(PREFIX + "/member/reports", headers=auth).json["reports"]
        self.assertTrue(before)
        with self.app.app_context():
            db = get_db()
            with db:
                db.execute("ALTER TABLE report_measurements DROP COLUMN display_order")
        restarted = create_app(self.app.instance_path).test_client()
        self.assertEqual(restarted.get(PREFIX + "/member/reports", headers=auth).json["reports"], before)

    def test_at_home_import_preview_replay_publish_and_member_isolation(self):
        self.staff_login()
        other_auth = self.prepared()
        browser, auth, member_id, order_id = self.enroll()
        case_path = f"/staff/members/{member_id}"
        case = self.staff.get(case_path)
        self.assertIn(b"Use demo report", case.data)
        self.assertIn(b"Import draft", case.data)
        self.assertEqual(self.lab_post(member_id, order_id, "publish").status_code, 409)
        payload = self.lab_payload(order_id)
        self.assertEqual(self.upload(member_id, order_id, payload).status_code, 303)
        self.assertEqual(self.upload(member_id, order_id, payload).status_code, 303)
        case = self.staff.get(case_path)
        self.assertIn(b"At-home kit", case.data)
        dashboard = self.client.get(PREFIX + "/member", headers=auth).json
        self.assertEqual(dashboard["order"]["status"], "results_imported")
        self.assertIsNone(dashboard["appointment"])
        self.assertIn(b"136 mg/dL", case.data)
        self.assertIn(b"Publish to member", case.data)
        with self.app.app_context():
            report_id = get_db().execute("SELECT id FROM reports WHERE order_id = ?", (order_id,)).fetchone()["id"]

        for resource in ("reports", "trends", "insights"):
            self.assertEqual(self.client.get(f"{PREFIX}/member/{resource}", headers=auth).json[resource], [])
        report_url = f"{PREFIX}/member/reports/{report_id}"
        self.assertEqual(self.client.get(report_url, headers=auth).status_code, 404)
        self.assertNotIn(b"136 mg/dL", browser.get("/member/results").data)
        self.assertEqual(self.lab_post(member_id, order_id, "publish").status_code, 303)
        self.assertEqual(self.lab_post(member_id, order_id, "publish").status_code, 303)
        report = self.client.get(report_url, headers=auth).json["report"]
        self.assertIsNotNone(report["published_at"])
        self.assertEqual(len(report["measurements"]), len(payload["measurements"]))
        self.assertEqual(self.client.get(report_url, headers=other_auth).status_code, 404)
        self.assertIn(b"136 mg/dL", browser.get("/member/results").data)
        self.assertIn(b"Activity log", self.staff.get(case_path).data)
        with self.app.app_context():
            events = get_db().execute("SELECT action, actor FROM lab_audit_events WHERE order_id = ?", (order_id,))
            self.assertEqual(dict(map(tuple, events)), {key: STAFF_EMAIL for key in ("received", "imported", "published")})
        self.app.config["CHATGPT_API_KEY"] = "enabled-for-fixtures"
        with patch("baseline.chat.request_answer", side_effect=AssertionError("Uploaded values must stay local")):
            answer = self.client.post(PREFIX + "/member/chat", headers=auth, json={"question": "What is my latest LDL?"})
            self.assertEqual([point["value"] for point in answer.json["sources"]], [136])
            token = hidden(browser.get("/member/results?view=chat"), "csrf_token")
            response = browser.post("/member/results?view=chat", data={"csrf_token": token, "question": "What is my latest LDL?"})
            self.assertIn(b"136 mg/dL", response.data)

    def test_upload_requires_staff_csrf_and_valid_synthetic_payload(self):
        self.staff_login()
        browser, _, member_id, order_id = self.enroll()
        _, _, other_member, other_order = self.enroll(email="second@example.test")
        url = f"/staff/members/{member_id}/orders/{order_id}/import"
        payload = self.lab_payload(order_id)
        self.assertEqual(browser.post(url).status_code, 403)
        self.assertEqual(self.staff.post(url).status_code, 400)
        kit = {"kit_id": payload["kit_id"]}
        self.assertEqual(self.lab_post(other_member, order_id, "receive-kit", kit).status_code, 404)
        self.assertEqual(self.lab_post(member_id, order_id, "receive-kit", kit).status_code, 303)
        self.assertEqual(self.lab_post(other_member, other_order, "receive-kit", kit).status_code, 409)
        other_payload = self.lab_payload(other_order)
        self.assertEqual(self.lab_post(other_member, other_order, "receive-kit", {"kit_id": other_payload["kit_id"]}).status_code, 303)
        for invalid, status in (
            (b"wrong format", 422),
            (b'{"kit_id":"DEMO-AAA-001","kit_id":"DEMO-AAA-002"}', 422),
            (b"x" * (MAX_REPORT_BYTES + 1), 413),
            ({**payload, "synthetic": False}, 422),
            ({**payload, "schema_version": True}, 422),
            ({**payload, "patient": "unexpected"}, 422),
            ({**payload, "kit_id": float("nan")}, 422),
            ({**payload, "measurements": [payload["measurements"][0]] * 2}, 422),
            ({**payload, "measurements": [{**payload["measurements"][0], "value": float("nan")}]}, 422),
            ({**payload, "measurements": [{**payload["measurements"][0], "reference_low": 5, "reference_high": 4}]}, 422),
        ):
            with self.subTest(status=status):
                self.assertEqual(self.upload(member_id, order_id, invalid).status_code, status)
        with self.app.app_context():
            self.assertEqual(get_db().execute("SELECT count(*) FROM lab_imports").fetchone()[0], 0)
            self.assertEqual(get_db().execute("SELECT count(*) FROM reports").fetchone()[0], 0)
        without_ids = {key: value for key, value in payload.items() if key not in {"kit_id", "lab_report_id"}}
        self.assertEqual(self.upload(member_id, order_id, without_ids).status_code, 303)
        changed = {**payload, "measurements": [{**payload["measurements"][0], "value": 27}]}
        self.assertEqual(self.upload(member_id, order_id, changed).status_code, 409)
        self.assertEqual(self.upload(other_member, other_order, without_ids).status_code, 303)

    def test_demo_upload_accepts_existing_kit_and_reuses_file_across_orders(self):
        self.staff_login()
        _, _, member_id, order_id = self.enroll(name="John Demo")
        kit_id = "DEMO-ALREADY-RECEIVED"
        self.assertEqual(self.lab_post(member_id, order_id, "receive-kit", {"kit_id": kit_id}).status_code, 303)

        payload = self.lab_payload(order_id)
        for _ in range(2):
            self.assertEqual(self.upload(member_id, order_id, payload).status_code, 303)
        _, _, other_member, other_order = self.enroll(email="other@example.test")
        self.assertEqual(self.upload(other_member, other_order, payload).status_code, 303)
        with self.app.app_context():
            db = get_db()
            kit = db.execute("SELECT kit_id FROM lab_kits WHERE order_id = ?", (order_id,)).fetchone()
            self.assertEqual(kit["kit_id"], kit_id)
            self.assertEqual(db.execute("SELECT count(*) FROM lab_imports").fetchone()[0], 2)
        self.assertEqual(self.lab_post(member_id, order_id, "publish").status_code, 303)

    def test_built_in_demo_report_can_be_released_without_uploading_a_file(self):
        self.staff_login()
        browser, _, member_id, order_id = self.enroll()
        for _ in range(2):
            self.assertEqual(self.lab_post(member_id, order_id, "import-sample").status_code, 303)
        self.assertIn(b"Reports pending", browser.get("/member/results").data)
        self.assertEqual(self.lab_post(member_id, order_id, "publish").status_code, 303)
        self.assertIn(b"136 mg/dL", browser.get("/member/results").data)

    def test_failed_import_rolls_back_and_concurrent_replays_make_one_draft(self):
        _, auth, member_id, order_id = self.enroll()
        self.staff_login()
        payload = self.lab_payload(order_id)
        with self.app.app_context():
            db = get_db()
            with self.assertRaisesRegex(sqlite3.IntegrityError, "Missing lab import"):
                with db:
                    db.execute("INSERT INTO lab_kits (order_id, kit_id) VALUES (?, ?)", (order_id, payload["kit_id"]))
                    collect_sample(db, order_id, datetime.now(UTC).isoformat())
                    import_report(db, order_id, fixture("sample-report.json"), datetime.now(UTC).isoformat())
                    advance(db, order_id, "results_imported")
            db.execute(
                """CREATE TRIGGER fail_import BEFORE INSERT ON report_measurements
                   BEGIN SELECT RAISE(ABORT, 'test import failure'); END"""
            )
        with self.assertRaises(sqlite3.IntegrityError):
            self.upload(member_id, order_id, payload)
        with self.app.app_context():
            db = get_db()
            for table in ("reports", "lab_imports", "lab_kits", "lab_audit_events"):
                self.assertEqual(db.execute(f"SELECT count(*) FROM {table}").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT status FROM orders WHERE id = ?", (order_id,)).fetchone()["status"], "approved")
            db.execute("DROP TRIGGER fail_import")

        def upload_replay(_):
            staff = self.app.test_client()
            with staff.session_transaction() as session:
                session["staff_google"] = {"email": STAFF_EMAIL, "expires": datetime.now(UTC).timestamp() + 3600}
            case = staff.get(f"/staff/members/{member_id}")
            return staff.post(f"/staff/members/{member_id}/orders/{order_id}/import", data={
                "csrf_token": hidden(case, "csrf_token"), "report": (BytesIO(json.dumps(payload).encode()), "lab.json"),
            }).status_code

        with ThreadPoolExecutor(max_workers=2) as executor:
            self.assertEqual(list(executor.map(upload_replay, range(2))), [303, 303])
        with self.app.app_context():
            db = get_db()
            self.assertEqual(db.execute("SELECT count(*) FROM reports").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT count(*) FROM lab_imports").fetchone()[0], 1)
            with self.assertRaisesRegex(sqlite3.IntegrityError, "Missing lab import or release event"):
                with db:
                    publish_report(db, order_id, datetime.now(UTC).isoformat())
        self.assertEqual(self.client.get(PREFIX + "/member/reports", headers=auth).json["reports"], [])

    def test_member_and_staff_reads_do_not_generate_or_publish_reports(self):
        browser, auth, member_id, order_id = self.enroll()
        self.staff_login()
        slot = self.client.get(PREFIX + "/member/slots", headers=auth).json["slots"][0]
        booked_at = datetime.now(UTC) - timedelta(days=1)
        with patch("baseline.fulfillment.datetime", wraps=datetime) as clock:
            clock.now.return_value = booked_at
            self.assertEqual(self.booking(auth, order_id, slot["id"]).status_code, 200)
        self.assertIn(b"Awaiting specimen", self.staff.get("/staff").data)
        self.assertIn(b"Reports pending", browser.get("/member/results").data)
        self.assertEqual(self.client.get(PREFIX + "/member/reports", headers=auth).json, {
            "reports": [], "demo_collection_wait_ms": None,
        })
        with self.app.app_context():
            db = get_db()
            with db:
                collect_sample(db, order_id, booked_at.isoformat())
                import_report(db, order_id, fixture("sample-report.json"), booked_at.isoformat())
                advance(db, order_id, "results_imported")
        case = self.staff.get(f"/staff/members/{member_id}")
        self.assertIn(b"Draft", case.data)
        self.assertNotIn(b"Publish to member", case.data)
        self.assertEqual(self.lab_post(member_id, order_id, "publish").status_code, 409)
        self.assertEqual(self.client.get(PREFIX + "/member/reports", headers=auth).json["reports"], [])

    def test_prepared_trends_insights_and_answers_are_source_grounded(self):
        auth = self.prepared()
        result = self.client.get(PREFIX + "/member/reports", headers=auth).json
        reports = result["reports"]
        self.assertEqual([report["collection_date"] for report in reports], ["2025-04-10", "2025-10-16"])
        with self.app.app_context():
            db = get_db()
            for table in ("orders", "purchases", "appointments", "reports"):
                self.assertEqual(db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0], 2)

        trends = self.client.get(PREFIX + "/member/trends", headers=auth).json["trends"]
        ldl = next(item for item in trends if item["code"] == "ldl")
        self.assertEqual([point["value"] for point in ldl["points"]], [142, 104])
        self.assertEqual(ldl["change"], {"delta": -38, "direction": "decreased", "unit": "mg/dL"})
        insights = self.client.get(PREFIX + "/member/insights", headers=auth).json["insights"]
        self.assertEqual({item["change"]["direction"] for item in insights}, {"increased", "decreased", "stable"})
        self.assertIn("upper limit 129 mg/dL", next(item for item in insights if item["code"] == "ldl")["summary"])

        cases = (
            (LDL_QUESTION, "change", [142, 104]),
            ("What was my latest hemoglobin A1c?", "latest", [5.3]),
            ("Which values were outside the range on my first test?", "outside_range", [213, 142]),
            ("Should I take medication for my LDL?", "unsupported", []),
        )
        for question, kind, values in cases:
            with self.subTest(question=question):
                answer = self.client.post(PREFIX + "/member/chat", headers=auth, json={"question": question}).json
                self.assertEqual(answer["kind"], kind)
                self.assertEqual([point["value"] for point in answer["sources"]], values)
                self.assertTrue(answer["suggestions"])
                if kind == "change":
                    self.assertIn("decreased by 38 mg/dL", answer["answer"])
                    self.assertEqual([point["report_id"] for point in answer["sources"]], [report["id"] for report in reports])
        with self.app.app_context():
            db = get_db()
            with db:
                db.execute(
                    """UPDATE report_measurements SET unit = 'mmol/L', value = 2.69
                       WHERE report_id = ? AND code = 'ldl'""",
                    (reports[1]["id"],),
                )
        mixed = self.client.get(PREFIX + "/member/trends", headers=auth).json["trends"]
        self.assertEqual([item["change"] for item in mixed if item["code"] == "ldl"], [None, None])
        answer = self.client.post(PREFIX + "/member/chat", headers=auth, json={"question": LDL_QUESTION}).json
        self.assertEqual(answer["kind"], "insufficient_data")
        self.assertIn("different units", answer["answer"])

    def test_web_and_mobile_chat_use_the_same_model_and_published_sources(self):
        auth = self.prepared()
        self.app.config["CHATGPT_API_KEY"] = "test-key"
        _, other_auth, _, _ = self.enroll()
        question = "Put my early and recent LDL and HDL side by side."
        model_answer = {"kind": "explanation", "answer": "A model-written comparison.", "source_ids": [1, 2, 3, 4]}
        output = {"status": "completed", "output": [{"type": "message", "content": [
            {"type": "output_text", "text": json.dumps(model_answer)},
        ]}]}

        browser = self.app.test_client()
        login = browser.get("/member")
        self.assertEqual(browser.post("/member", data={
            "email": PREPARED_EMAIL, "password": PREPARED_PASSWORD, "csrf_token": hidden(login, "csrf_token"),
        }).status_code, 303)

        with patch("baseline.openai_chat.urlopen", side_effect=lambda *_args, **_kwargs: BytesIO(json.dumps(output).encode())) as provider:
            self.assertEqual(self.client.post(PREFIX + "/member/chat", json={"question": question}).status_code, 401)
            empty = self.client.post(PREFIX + "/member/chat", headers=other_auth, json={"question": "What is my latest LDL?"})
            self.assertEqual(empty.json["kind"], "insufficient_data")
            mobile = self.client.post(PREFIX + "/member/chat", headers=auth, json={"question": question}).json
            page = browser.get("/member/results?view=chat")
            web = browser.post("/member/results?view=chat", data={
                "question": question, "csrf_token": hidden(page, "csrf_token"),
            })

        self.assertEqual(provider.call_count, 2)
        self.assertEqual(mobile["mode"], "ai")
        self.assertEqual([point["value"] for point in mobile["sources"]], [142, 50, 104, 57])
        self.assertIn(b"A model-written comparison.", web.data)
        for call in provider.call_args_list:
            outbound = call.args[0]
            payload = json.loads(outbound.data)
            context = json.loads(payload["input"])
            self.assertEqual(context["question"], question)
            self.assertEqual(len(context["readings"]), 4)
            self.assertEqual(context["changes"][0], [1, 3, -38.0])
            self.assertNotIn(PREPARED_EMAIL, payload["input"])
            self.assertNotIn("Casey Harper", payload["input"])
            self.assertFalse(payload["store"])
            self.assertLessEqual(payload["max_output_tokens"], 350)

    def test_chat_falls_back_when_model_is_unavailable_or_cites_unknown_readings(self):
        auth = self.prepared()
        self.app.config["CHATGPT_API_KEY"] = "test-key"
        bad_answer = {"kind": "latest", "answer": "An invalid model answer.", "source_ids": [100]}
        output = {"status": "completed", "output": [{"type": "message", "content": [
            {"type": "output_text", "text": json.dumps(bad_answer)},
        ]}]}
        with (
            patch("baseline.openai_chat.urlopen", side_effect=[URLError("test network error"), BytesIO(json.dumps(output).encode())]),
            self.assertLogs("baseline.chat", level="WARNING"),
        ):
            for _ in range(2):
                result = self.client.post(PREFIX + "/member/chat", headers=auth, json={"question": LDL_QUESTION})
                self.assertEqual(result.status_code, 200)
                self.assertEqual(result.json["mode"], "report_lookup")
                self.assertIn("decreased by 38 mg/dL", result.json["answer"])

    def test_staff_authorization_cookie_csrf_and_resource_ownership(self):
        browser, auth, member_id, order_id = self.enroll()
        _, other_auth, _, _ = self.enroll("Robin Shaw", "robin@example.test")
        self.assertEqual(browser.get(f"/staff/members/{member_id}").status_code, 303)
        self.assertEqual(browser.head(f"/staff/members/{member_id}").status_code, 303)
        self.assertEqual(browser.get(PREFIX + "/member").status_code, 401)
        self.assertEqual(self.client.get(PREFIX + f"/member/slots?order_id={order_id}", headers=other_auth).status_code, 404)
        self.assertEqual(self.booking(other_auth, order_id, 1).status_code, 404)
        self.staff_login()
        staff_page = self.staff.get("/staff")
        for step in ("approve", "collect"):
            target = f"/staff/members/{member_id}/orders/{order_id}/{step}"
            self.assertEqual(self.staff.post(target, data={"csrf_token": hidden(staff_page, "csrf_token")}).status_code, 404)
        self.assertEqual(self.client.get(PREFIX + "/member", headers=auth).json["order"]["status"], "approved")
        self.assertEqual(self.staff.post("/staff/sign-out", data={"csrf_token": "invalid"}).status_code, 400)
        self.assertEqual(self.staff.post("/staff/sign-out", data={"csrf_token": hidden(staff_page, "csrf_token")}).status_code, 303)
        self.assertEqual(self.staff.get(f"/staff/members/{member_id}").status_code, 303)

    def test_tokens_are_hashed_revocable_and_expiring(self):
        _, auth, _, _ = self.enroll()
        token = auth["Authorization"].split()[1]
        with self.app.app_context():
            digest = get_db().execute("SELECT token_digest FROM member_tokens").fetchone()[0]
        self.assertNotIn(token, digest)
        self.assertEqual(len(digest), 64)
        self.assertEqual(self.client.post(PREFIX + "/auth/sign-out", headers=auth).status_code, 204)
        self.assertEqual(self.client.get(PREFIX + "/member", headers=auth).status_code, 401)
        active = self.bearer("jordan@example.test", MEMBER_PASSWORD)
        with self.app.app_context():
            db = get_db()
            with db:
                db.execute("UPDATE member_tokens SET expires_at = '2000-01-01T00:00:00+00:00'")
        self.assertEqual(self.client.get(PREFIX + "/member", headers=active).status_code, 401)

    def test_slot_contention_and_failed_status_update_leave_consistent_records(self):
        _, first_auth, _, first_order = self.enroll()
        _, second_auth, _, second_order = self.enroll("Robin Shaw", "robin@example.test")
        slot_id = self.client.get(PREFIX + "/member/slots", headers=first_auth).json["slots"][0]["id"]
        with self.app.app_context():
            db = get_db()
            db.execute(
                """CREATE TRIGGER fail_booking BEFORE UPDATE OF status ON orders
                   WHEN NEW.status = 'booked' BEGIN SELECT RAISE(ABORT, 'test booking failure'); END"""
            )
        with self.assertRaises(sqlite3.IntegrityError):
            self.booking(first_auth, first_order, slot_id)
        with self.app.app_context():
            db = get_db()
            self.assertEqual(db.execute("SELECT COUNT(*) FROM appointments").fetchone()[0], 0)
            db.execute("DROP TRIGGER fail_booking")

        def claim(values):
            headers, order_id = values
            response = self.app.test_client().post(
                PREFIX + "/member/book", headers=headers, json={"order_id": order_id, "slot_id": slot_id}
            )
            return response.status_code

        with ThreadPoolExecutor(max_workers=2) as executor:
            outcomes = list(executor.map(claim, [(first_auth, first_order), (second_auth, second_order)]))
        self.assertEqual(sorted(outcomes), [200, 409])
        with self.app.app_context():
            self.assertEqual(get_db().execute("SELECT COUNT(*) FROM appointments").fetchone()[0], 1)

    def test_browser_booking_and_publication_use_the_shared_fulfillment_records(self):
        self.staff_login()
        empty_queue = self.live_revision(self.staff, "/staff")
        browser, auth, member_id, order_id = self.enroll()
        case_path = f"/staff/members/{member_id}"
        queue_before = self.live_revision(self.staff, "/staff")
        case_before = self.live_revision(self.staff, case_path)
        home_before = self.live_revision(browser, "/member")
        self.assertNotEqual(empty_queue, queue_before)
        self.assertEqual(self.live_revision(self.staff, case_path), case_before)
        slots = self.client.get(PREFIX + "/member/slots", headers=auth).json["slots"]
        booking = browser.get("/member/book")
        self.assertIn(b"Alder Draw Center", booking.data)
        self.assertEqual(booking.headers["Cache-Control"], "no-store")
        form = {"order_id": order_id, "slot_id": slots[0]["id"]}
        self.assertEqual(browser.post("/member/book", data=form).status_code, 400)
        form["csrf_token"] = hidden(booking, "csrf_token")
        booked = browser.post("/member/book", data=form, follow_redirects=True)
        self.assertIn(b"Appointment booked", booked.data)
        self.assertIn(b"Before your draw", booked.data)
        self.assertEqual(browser.post("/member/book", data=form).status_code, 303)
        appointment = self.client.get(PREFIX + "/member", headers=auth).json["appointment"]
        self.assertEqual(appointment["starts_at"], slots[0]["starts_at"])
        self.assertEqual(appointment["slot_id"], slots[0]["id"])

        case_booked = self.live_revision(self.staff, case_path)
        self.assertNotEqual(queue_before, self.live_revision(self.staff, "/staff"))
        self.assertNotEqual(case_before, case_booked)
        home_booked = self.live_revision(browser, "/member")
        self.assertNotEqual(home_before, home_booked)
        case = self.staff.get(case_path)
        self.assertIn(b"Booked", case.data)
        self.assertIn(b"Alder Draw Center", case.data)
        self.assertNotIn(b"Mark collected", case.data)
        self.assertNotIn(b"Import sample results", case.data)
        self.assertIn(case_booked.encode(), case.data)
        pending = browser.get("/member/results")
        results_pending = self.live_revision(browser, "/member/results")
        self.assertIn(b"Reports pending", pending.data)
        self.assertNotIn(b"136 mg/dL", pending.data)
        self.assertEqual(browser.get("/member/results?draw=1").status_code, 404)

        self.publish_lab(member_id, order_id)
        self.assertNotEqual(case_booked, self.live_revision(self.staff, case_path))
        self.assertNotEqual(home_booked, self.live_revision(browser, "/member"))
        self.assertNotEqual(results_pending, self.live_revision(browser, "/member/results"))
        report = browser.get("/member/results?draw=1")
        self.assertIn(b"Clinician summary", report.data)
        self.assertIn(b"136 mg/dL", report.data)

    def test_api_booking_appears_on_web_and_other_member_cannot_change_it(self):
        browser, auth, _, order_id = self.enroll()
        other, _, _, _ = self.enroll("Robin Shaw", "robin@example.test")
        slot = self.client.get(PREFIX + "/member/slots", headers=auth).json["slots"][0]
        form = other.get("/member/book")
        denied = other.post("/member/book", data={
            "csrf_token": hidden(form, "csrf_token"), "order_id": order_id, "slot_id": slot["id"],
        })
        self.assertEqual(denied.status_code, 404)
        self.assertEqual(self.booking(auth, order_id, slot["id"]).status_code, 200)
        for path in ("/member", "/member/book"):
            page = browser.get(path)
            self.assertIn(slot["starts_at"].encode(), page.data)
            self.assertIn(b"Alder Quarter (demo)", page.data)
        self.assertNotIn(b"Appointment booked", other.get("/member/book").data)

    def test_draws_tab_can_book_repeated_follow_ups_and_preserve_prior_results(self):
        browser, auth, member_id, baseline_id = self.enroll()
        self.staff_login()
        tests_path = "/member/tests"
        follow_up_path = tests_path + "/follow-up"
        picker = browser.get(tests_path)
        token = hidden(picker, "csrf_token")
        self.assertIn(b'href="/member/tests" aria-current="page">Draws', picker.data)
        self.assertIn(b'href="/member/tests" aria-current="page">Draws', browser.get("/member/book").data)
        self.assertIn(b'href="/member/tests">Book a draw', browser.get("/member").data)
        self.assertNotIn(b"Book another draw", picker.data)
        self.assertEqual(self.app.test_client().get(tests_path).location, "/member")
        self.assertEqual(browser.post(follow_up_path, data={"completed_order_id": baseline_id}).status_code, 400)
        premature = {"csrf_token": token, "completed_order_id": baseline_id}
        self.assertEqual(browser.post(follow_up_path, data=premature).location, tests_path)
        self.assertEqual(self.client.get(PREFIX + "/member", headers=auth).json["order"]["id"], baseline_id)

        order_ids = []
        completed_form = None
        for _ in range(3):
            times = browser.get(tests_path + "?center=juniper")
            form = {"csrf_token": token, "order_id": hidden(times, "order_id"), "slot_id": hidden(times, "slot_id")}
            order_ids.append(int(form["order_id"]))
            booked = browser.post(tests_path + "?center=juniper", data=form, follow_redirects=True)
            self.assertIn(b"Appointment booked", booked.data)
            self.assertNotIn(b"Book another draw", booked.data)
            self.assertNotIn(b"Book another draw", browser.get("/member").data)
            before_publication = self.live_revision(browser, tests_path)
            reports = self.client.get(PREFIX + "/member/reports", headers=auth).json["reports"]
            self.assertEqual([report["order_id"] for report in reports], order_ids[:-1])

            self.publish_lab(member_id, order_ids[-1])
            self.assertNotEqual(before_publication, self.live_revision(browser, tests_path))
            ready = browser.get(tests_path)
            self.assertIn(b"Book another draw", ready.data)
            home = browser.get("/member")
            self.assertIn(b"Open Results", home.data)
            self.assertIn(b"Book another draw", home.data)
            self.assertIn(b'action="/member/tests/follow-up"', home.data)
            if completed_form:
                self.assertEqual(browser.post(follow_up_path, data=completed_form).location, tests_path)
                self.assertEqual(hidden(browser.get(tests_path), "completed_order_id"), form["order_id"])
            booking_page = home if len(order_ids) == 1 else ready
            completed_form = {"csrf_token": token, "completed_order_id": hidden(booking_page, "completed_order_id")}
            if len(order_ids) < 3:
                started = browser.post(follow_up_path, data=completed_form, follow_redirects=True)
                self.assertIn(b"Choose a draw center", started.data)
                self.assertEqual(browser.post(follow_up_path, data=completed_form).location, tests_path)

        reports = self.client.get(PREFIX + "/member/reports", headers=auth).json["reports"]
        self.assertEqual([report["order_id"] for report in reports], order_ids)
        self.assertEqual([report["kind"] for report in reports], ["baseline", "follow_up", "follow_up"])
        results = browser.get("/member/results")
        self.assertIn(b"3 published draws", results.data)
        self.assertIn(b'href="/member/tests">Draws', results.data)
        for report in reports:
            label = f"Report #{report['id']}".encode()
            self.assertIn(label, results.data)
            self.assertIn(b"Clinician summary", browser.get(f"/member/results?draw={report['id']}").data)

    def test_every_intake_option_allows_booking_another_draw(self):
        self.staff_login()
        answers = product(INTAKE_QUESTIONS["goal"][1], INTAKE_QUESTIONS["prior_testing"][1])
        for index, (goal, prior_testing) in enumerate(answers):
            with self.subTest(goal=goal, prior_testing=prior_testing):
                browser, auth, member_id, order_id = self.enroll(
                    email=f"intake-{index}@example.test", goal=goal, prior_testing=prior_testing,
                )
                slots = self.client.get(PREFIX + "/member/slots", headers=auth).json["slots"]
                self.assertEqual(self.booking(auth, order_id, slots[0]["id"]).status_code, 200)

                self.publish_lab(member_id, order_id)
                home = browser.get("/member")
                self.assertIn(b"Book another draw", home.data)
                self.assertEqual(hidden(home, "completed_order_id"), str(order_id))
                started = browser.post("/member/tests/follow-up", data={
                    "csrf_token": hidden(home, "csrf_token"), "completed_order_id": order_id,
                }, follow_redirects=True)
                self.assertIn(b"Choose a draw center", started.data)
                dashboard = self.client.get(PREFIX + "/member", headers=auth).json
                self.assertEqual(dashboard["order"]["kind"], "follow_up")
                self.assertEqual(dashboard["order"]["status"], "approved")

    def test_simultaneous_follow_up_requests_create_one_order_for_the_prepared_member(self):
        auth = self.prepared()
        member = self.client.get(PREFIX + "/member", headers=auth).json
        completed_order_id = member["order"]["id"]
        browser = self.app.test_client()
        login = browser.get("/member")
        browser.post("/member", data={
            "csrf_token": hidden(login, "csrf_token"), "email": PREPARED_EMAIL, "password": PREPARED_PASSWORD,
        })
        form = {
            "csrf_token": hidden(browser.get("/member/tests"), "csrf_token"),
            "completed_order_id": completed_order_id,
        }
        cookie_name = self.app.config["SESSION_COOKIE_NAME"]
        cookie = browser.get_cookie(cookie_name)

        def start_test(_):
            client = self.app.test_client()
            client.set_cookie(cookie_name, cookie.value)
            return client.post("/member/tests/follow-up", data=form).location

        with ThreadPoolExecutor(max_workers=2) as executor:
            self.assertEqual(list(executor.map(start_test, range(2))), ["/member/tests"] * 2)
        with self.app.app_context():
            db = get_db()
            rows = db.execute(
                """SELECT o.kind, o.status, p.amount_cents FROM orders o JOIN purchases p ON p.id = o.purchase_id
                   WHERE o.member_id = ? AND o.id > ?""",
                (member["member"]["id"], completed_order_id),
            ).fetchall()
            self.assertEqual([tuple(row) for row in rows], [("follow_up", "approved", 0)])
            self.assertEqual(seed_prepared_member(db), member["member"]["id"])

    def test_browser_selects_a_center_and_books_only_its_slots(self):
        browser, auth, member_id, order_id = self.enroll()
        picker = browser.get("/member/book")
        for name in (b"Alder Draw Center", b"Juniper Draw Center", b"Harbor Draw Center"):
            self.assertIn(name, picker.data)
        self.assertIn(b"3.2 mi", picker.data)
        self.assertNotIn(b'name="slot_id"', picker.data)
        self.assertEqual(browser.get("/member/book?center=unknown").status_code, 404)

        form_url = "/member/book?center=juniper"
        times = browser.get(form_url)
        self.assertIn(b"Available times", times.data)
        self.assertIn(b"Juniper Commons (demo)", times.data)
        juniper_slot = int(hidden(times, "slot_id"))
        default_slot = self.client.get(PREFIX + "/member/slots", headers=auth).json["slots"][0]["id"]
        self.assertNotEqual(juniper_slot, default_slot)
        form = {"csrf_token": hidden(times, "csrf_token"), "order_id": order_id, "slot_id": default_slot}
        self.assertEqual(browser.post(form_url, data=form).status_code, 409)
        before = self.client.get(PREFIX + "/member", headers=auth).json
        self.assertEqual(before["order"]["draw_center"], "Alder Draw Center")
        self.assertIsNone(before["appointment"])

        form["slot_id"] = juniper_slot
        confirmed = browser.post(form_url, data=form, follow_redirects=True)
        self.assertIn(b"Juniper Draw Center", confirmed.data)
        self.assertEqual(browser.post(form_url, data=form).status_code, 303)
        appointment = self.client.get(PREFIX + "/member", headers=auth).json["appointment"]
        self.assertEqual(appointment["slot_id"], juniper_slot)
        self.assertEqual(appointment["draw_center"]["name"], "Juniper Draw Center")
        self.assertIn(b"Juniper Draw Center", browser.get("/member").data)
        self.staff_login()
        self.assertIn(b"Juniper Draw Center", self.staff.get(f"/staff/members/{member_id}").data)

    def test_web_results_match_the_prepared_member_api_and_require_a_session(self):
        auth = self.prepared()
        self.assertEqual(self.client.get("/member/results").location, "/member")
        browser = self.app.test_client()
        sign_in = browser.get("/member")
        browser.post("/member", data={
            "csrf_token": hidden(sign_in, "csrf_token"),
            "email": PREPARED_EMAIL, "password": PREPARED_PASSWORD,
        })
        report = browser.get("/member/results")
        self.assertEqual(report.headers["Cache-Control"], "no-store")
        self.assertIn(b"Follow-up panel", report.data)
        self.assertIn(b"Oct 16, 2025", report.data)
        self.assertIn(b"Baseline panel", browser.get("/member/results?draw=1").data)
        trend = browser.get("/member/results?view=trends")
        self.assertIn(b'data-date="2025-04-10"', trend.data)
        self.assertIn(b'data-value="142.0"', trend.data)
        self.assertIn(b'data-date="2025-10-16"', trend.data)
        self.assertIn(b'data-value="104.0"', trend.data)
        self.assertIn(b"Decreased by 38 mg/dL", trend.data)
        self.assertIn(b"LDL cholesterol decreased by 38 mg/dL", browser.get("/member/results?view=insights").data)

        compose = browser.get("/member/results?view=chat")
        self.assertEqual(browser.post("/member/results", data={"question": LDL_QUESTION}).status_code, 400)
        answer = browser.post("/member/results?view=chat", data={
            "csrf_token": hidden(compose, "csrf_token"), "question": LDL_QUESTION,
        })
        api_answer = self.client.post(PREFIX + "/member/chat", headers=auth, json={"question": LDL_QUESTION})
        self.assertIn(api_answer.json["answer"].encode(), answer.data)
        self.assertIn(b'href="/member/results?draw=1"', answer.data)
        self.assertIn(b'href="/member/results?draw=2"', answer.data)
