import re
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

from werkzeug.security import generate_password_hash

from baseline import create_app
from baseline.db import get_db
from baseline.demo_identity import PREPARED_EMAIL, PREPARED_PASSWORD, STAFF_EMAIL, STAFF_PASSWORD
from baseline.fulfillment import apply_fulfillment_step
from baseline.seed import seed_prepared_member

PREFIX = "/api/v1"
MEMBER_PASSWORD = "demo"
LDL_QUESTION = "What changed in my LDL cholesterol since my first test?"


def hidden(response, field):
    return re.search(rb'name="' + field.encode() + rb'" value="([^"]+)"', response.data)[1].decode()


class FulfillmentTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.app = create_app(directory.name)
        self.app.testing = True
        self.client = self.app.test_client()
        self.staff = self.app.test_client()

    def enroll(self, name="Jordan Rowan", email="jordan@example.test"):
        browser = self.app.test_client()
        form = browser.get("/join")
        response = browser.post("/join", data={
            "csrf_token": hidden(form, "csrf_token"),
            "checkout_key": hidden(form, "checkout_key"),
            "email": email, "name": name, "password": MEMBER_PASSWORD,
            "goal": "establish_baseline", "prior_testing": "no",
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
        page = self.staff.get("/staff")
        response = self.staff.post("/staff", data={
            "csrf_token": hidden(page, "csrf_token"), "email": STAFF_EMAIL, "password": STAFF_PASSWORD,
        })
        self.assertEqual(response.status_code, 303)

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

    def test_staff_default_password_updates_in_existing_demo_database(self):
        old_password = "BaselineStaffDemo-27!"
        with self.app.app_context():
            db = get_db()
            with db:
                db.execute(
                    "UPDATE staff_users SET password_hash = ? WHERE email = ?",
                    (generate_password_hash(old_password), STAFF_EMAIL),
                )
        staff = create_app(self.app.instance_path).test_client()
        for password, status in ((old_password, 401), ("staff", 303)):
            page = staff.get("/staff")
            response = staff.post("/staff", data={
                "csrf_token": hidden(page, "csrf_token"), "email": STAFF_EMAIL, "password": password,
            })
            self.assertEqual(response.status_code, status)
        self.assertIn(b"Fulfillment", staff.get("/staff").data)

    def test_demo_report_publishes_after_fifteen_seconds_without_staff(self):
        browser, auth, _, order_id = self.enroll()
        slot = self.client.get(PREFIX + "/member/slots", headers=auth).json["slots"][0]
        booked_at = datetime(2026, 11, 24, 12, 0, 0, 123000, tzinfo=UTC)
        deadline = booked_at + timedelta(seconds=15)

        with (
            patch("baseline.fulfillment.datetime", wraps=datetime) as clock,
            patch("baseline.orders.datetime", new=clock),
        ):
            clock.now.return_value = booked_at
            booked = self.booking(auth, order_id, slot["id"])
            self.assertEqual(booked.status_code, 200)
            self.assertIn(b"live-page.js", browser.get("/member/book").data)

            clock.now.return_value = deadline - timedelta(milliseconds=1)
            dashboard = self.client.get(PREFIX + "/member", headers=auth).json
            self.assertEqual(dashboard["order"]["status"], "booked")
            self.assertIsNone(dashboard["order"]["collected_at"])
            self.assertEqual(dashboard["demo_collection_wait_ms"], 1)
            self.assertEqual(self.client.get(PREFIX + "/member/reports", headers=auth).json, {
                "reports": [], "demo_collection_wait_ms": 1,
            })
            pending = browser.get("/member/results")
            self.assertIn(b"Reports pending", pending.data)
            self.assertIn(b"live-page.js", pending.data)

            self.assertEqual(self.booking(auth, order_id, slot["id"]).json, booked.json)
            restarted = create_app(self.app.instance_path).test_client()

            clock.now.return_value = deadline
            results = restarted.get(PREFIX + "/member/reports", headers=auth).json
            self.assertIsNone(results["demo_collection_wait_ms"])
            report, = results["reports"]
            self.assertEqual(report["order_id"], order_id)
            self.assertEqual(report["published_at"], deadline.isoformat(timespec="milliseconds"))
            self.assertTrue(report["measurements"])
            dashboard = restarted.get(PREFIX + "/member", headers=auth).json
            self.assertEqual(dashboard["order"]["status"], "published")
            self.assertEqual(dashboard["order"]["collected_at"], deadline.isoformat(timespec="milliseconds"))
            self.assertEqual(dashboard["appointment"], booked.json["appointment"])
            self.assertIsNone(dashboard["demo_collection_wait_ms"])

        self.assertIn(b"Open Results", browser.get("/member").data)
        self.assertIn(b"136 mg/dL", browser.get("/member/results").data)
        self.assertEqual(self.client.get(PREFIX + "/member/reports", headers=auth).json["reports"], [report])

    def test_failed_demo_publication_rolls_back_and_concurrent_retries_publish_once(self):
        browser, auth, _, order_id = self.enroll()
        slot = self.client.get(PREFIX + "/member/slots", headers=auth).json["slots"][0]
        with patch("baseline.fulfillment.datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime.now(UTC) - timedelta(seconds=20)
            self.assertEqual(self.booking(auth, order_id, slot["id"]).status_code, 200)

        with self.app.app_context():
            get_db().execute(
                """CREATE TRIGGER fail_publication BEFORE UPDATE OF published_at ON reports
                   BEGIN SELECT RAISE(ABORT, 'test publication failure'); END"""
            )
        with self.assertRaises(sqlite3.IntegrityError):
            browser.get("/member/results")
        with self.app.app_context():
            db = get_db()
            status = db.execute("SELECT status, collected_at FROM orders WHERE id = ?", (order_id,)).fetchone()
            self.assertEqual(tuple(status), ("booked", None))
            self.assertEqual(db.execute("SELECT COUNT(*) FROM reports").fetchone()[0], 0)
            db.execute("DROP TRIGGER fail_publication")

        def get_reports(_):
            return self.app.test_client().get(PREFIX + "/member/reports", headers=auth).json["reports"]

        with ThreadPoolExecutor(max_workers=2) as executor:
            first, second = executor.map(get_reports, range(2))
        self.assertEqual(len(first), 1)
        self.assertEqual(first, second)

    def test_automatic_publication_keeps_legacy_drafts_and_other_accounts_private(self):
        booked_at = datetime.now(UTC)
        clock = self.enterContext(patch("baseline.fulfillment.datetime", wraps=datetime))
        clock.now.return_value = booked_at
        prepared = self.prepared()
        browser, auth, member_id, order_id = self.enroll()
        self.staff_login()
        queue = self.staff.get("/staff")
        self.assertIn(b"Jordan Rowan", queue.data)
        self.assertIn(b"Casey Harper", queue.data)
        self.assertIn(b"Ready to book", queue.data)
        self.assertIn(b"Awaiting member booking", queue.data)
        self.assertNotIn(b"Approve order", queue.data)

        self.assertIn(b"Schedule your draw", browser.get("/member").data)

        availability = self.client.get(PREFIX + "/member/slots", headers=auth).json
        self.assertEqual(availability["status"], "approved")
        slot = availability["slots"][0]
        booked = self.booking(auth, order_id, slot["id"])
        replay = self.booking(auth, order_id, slot["id"])
        self.assertEqual(booked.status_code, 200)
        self.assertEqual(replay.json, booked.json)
        self.assertEqual(booked.json["appointment"]["starts_at"], slot["starts_at"])
        other_slot = availability["slots"][1]["id"]
        self.assertEqual(self.booking(auth, order_id, other_slot).json["error"]["code"], "already_booked")
        self.assertIn(b"Draw appointment", browser.get("/member").data)

        with self.app.app_context():
            db = get_db()
            with db:
                for step in ("collect", "import"):
                    apply_fulfillment_step(db, order_id, step, booked_at.isoformat())
        case = self.staff.get(f"/staff/members/{member_id}")
        self.assertIn(b"Draft", case.data)
        self.assertIn(b"136 mg/dL", case.data)
        self.assertNotIn(b"Publish results", case.data)
        with self.app.app_context():
            db = get_db()
            draft = db.execute("SELECT id, published_at FROM reports WHERE order_id = ?", (order_id,)).fetchone()
            self.assertIsNone(draft["published_at"])
            self.assertEqual(db.execute("SELECT COUNT(*) FROM appointments WHERE order_id = ?", (order_id,)).fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM reports WHERE order_id = ?", (order_id,)).fetchone()[0], 1)

        for resource in ("reports", "trends", "insights"):
            self.assertEqual(self.client.get(f"{PREFIX}/member/{resource}", headers=auth).json[resource], [])
        answer = self.client.post(PREFIX + "/member/chat", headers=auth, json={"question": "What is my latest LDL?"})
        self.assertEqual(answer.json["kind"], "insufficient_data")
        self.assertEqual(answer.json["sources"], [])
        for headers in (auth, prepared):
            self.assertEqual(self.client.get(f"{PREFIX}/member/reports/{draft['id']}", headers=headers).status_code, 404)

        clock.now.return_value = booked_at + timedelta(seconds=15)
        own = self.client.get(f"{PREFIX}/member/reports/{draft['id']}", headers=auth).json["report"]
        self.assertIsNotNone(own["published_at"])
        other = self.client.get(PREFIX + "/member/reports", headers=prepared).json["reports"]
        self.assertEqual(len(other), 2)
        self.assertEqual(self.client.get(f"{PREFIX}/member/reports/{draft['id']}", headers=prepared).status_code, 404)
        self.assertEqual(self.client.get(f"{PREFIX}/member/reports/{other[0]['id']}", headers=auth).status_code, 404)
        self.assertEqual(len(self.client.get(PREFIX + "/member/trends", headers=auth).json["trends"][0]["points"]), 1)
        self.assertEqual(self.client.get(PREFIX + "/member/insights", headers=auth).json["insights"], [])
        answer = self.client.post(PREFIX + "/member/chat", headers=auth, json={"question": "What is my latest LDL?"})
        self.assertEqual([point["value"] for point in answer.json["sources"]], [136])
        self.assertIn(b"Your report is published", browser.get("/member").data)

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
        for step in ("approve", "collect", "import", "publish"):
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
        booked_at = datetime.now(UTC)
        clock = self.enterContext(patch("baseline.fulfillment.datetime", wraps=datetime))
        clock.now.return_value = booked_at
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

        clock.now.return_value = booked_at + timedelta(seconds=15)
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
