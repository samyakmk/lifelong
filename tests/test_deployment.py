import os
import re
import unittest
from datetime import UTC, datetime, timedelta
from importlib.util import find_spec
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs, urlencode, urlsplit

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa

from baseline import create_app
from baseline.google_staff import GOOGLE_KEYS, StaffGoogleClient

CLOUD_CONFIG = {
    "K_SERVICE": "lifelong-test",
    "FLASK_SECRET_KEY": "test-signing-key-for-cloud-deployment",
    "LIFELONG_TRUSTED_HOSTS": "lifelong.test",
    "DB_HOST": "unused",
    "DB_NAME": "lifelong",
    "DB_USER": "test",
    "DB_PASSWORD": "unused",
}
GOOGLE_CONFIG = {
    "LIFELONG_STAFF_GOOGLE_CLIENT_ID": "staff-test-client.apps.googleusercontent.com",
    "LIFELONG_STAFF_GOOGLE_CLIENT_SECRET": "test-client-secret",
    "LIFELONG_STAFF_GOOGLE_EMAIL": "owner@example.test",
}
HOST = "https://lifelong.test"


class CloudConfigurationTests(unittest.TestCase):
    def test_cloud_run_cannot_fall_back_to_sqlite(self):
        with patch.dict(os.environ, {"K_SERVICE": "lifelong-test"}, clear=True):
            with self.assertRaisesRegex(RuntimeError, "Cloud Run requires"):
                create_app()


@unittest.skipUnless(find_spec("psycopg"), "Cloud dependencies are optional locally")
class HostedRoutesTests(unittest.TestCase):
    def hosted_app(self, deployment, **settings):
        with patch.dict(os.environ, {**CLOUD_CONFIG, "LIFELONG_DEPLOYMENT": deployment, **settings}, clear=True):
            return create_app()

    def test_member_host_has_no_staff_routes_and_uses_secure_cookies(self):
        client = self.hosted_app("member").test_client()
        for path in ("/staff", "/staff/members/1", "/staff/sign-out", "/staff/google", "/staff/google/callback"):
            self.assertEqual(client.get(path, base_url=HOST).status_code, 404)
            self.assertEqual(client.post(path, base_url=HOST).status_code, 404)
        self.assertEqual(client.get("/join", base_url="https://other.test").status_code, 400)
        signup = client.get("/join", base_url=HOST)
        cookie = signup.headers["Set-Cookie"]
        self.assertIn("__Host-lifelong-member=", cookie)
        self.assertIn("Secure", cookie)
        self.assertNotIn("accounts.google.com", signup.headers["Content-Security-Policy"])

    def test_unconfigured_staff_has_no_password_fallback(self):
        client = self.hosted_app("staff", LIFELONG_STAFF_PASSWORD="old-deployed-password").test_client()
        self.assertEqual(client.get("/staff", base_url=HOST).status_code, 503)
        self.assertEqual(client.get("/staff/members/1", base_url=HOST).status_code, 303)

    def test_hosted_staff_requires_a_fresh_google_response_for_the_verified_owner(self):
        client = self.hosted_app("staff", **GOOGLE_CONFIG).test_client()
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        wrong_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        now = datetime.now(UTC)
        self.assertEqual(client.get("/member", base_url=HOST).status_code, 404)
        self.assertEqual(client.post("/staff/google", base_url=HOST).status_code, 400)

        def begin():
            page = client.get("/staff", base_url=HOST)
            self.assertIn("form-action 'self' https://accounts.google.com", page.headers["Content-Security-Policy"])
            csrf = re.search(rb'name="csrf_token" value="([^"]+)"', page.data)[1].decode()
            response = client.post("/staff/google", base_url=HOST, data={"csrf_token": csrf})
            self.assertEqual(response.status_code, 303)
            self.assertIn("Secure", response.headers["Set-Cookie"])
            location = urlsplit(response.headers["Location"])
            self.assertEqual(location.netloc, "accounts.google.com")
            query = parse_qs(location.query)
            self.assertEqual(query["redirect_uri"], [HOST + "/staff/google/callback"])
            self.assertEqual(query["scope"], ["openid email"])
            self.assertEqual(query["code_challenge_method"], ["S256"])
            return query["state"][0], query["nonce"][0]

        def callback(state):
            return client.get("/staff/google/callback?" + urlencode({"state": state, "code": "test-code"}), base_url=HOST)

        cases = (
            ({}, wrong_key, 403),
            ({"aud": "wrong-client"}, key, 403),
            ({"iss": "https://wrong.example.test"}, key, 403),
            ({"nonce": "wrong-nonce"}, key, 403),
            ({"email": "owner+other@example.test"}, key, 403),
            ({"email_verified": False}, key, 403),
            ({"exp": now - timedelta(seconds=30)}, key, 403),
            ({}, key, 303),
        )
        with patch.object(GOOGLE_KEYS, "get_signing_key_from_jwt", return_value=SimpleNamespace(key=key.public_key())):
            state, _ = begin()
            with patch.object(StaffGoogleClient, "exchange_code") as exchange:
                self.assertEqual(callback("wrong-state").status_code, 403)
                self.assertEqual(callback(state).status_code, 403)
                exchange.assert_not_called()
            for overrides, signing_key, expected in cases:
                with self.subTest(overrides=overrides, expected=expected):
                    state, nonce = begin()
                    claims = {
                        "iss": "https://accounts.google.com", "aud": GOOGLE_CONFIG["LIFELONG_STAFF_GOOGLE_CLIENT_ID"],
                        "sub": "google-account-subject", "iat": now, "exp": now + timedelta(minutes=5),
                        "nonce": nonce, "email": GOOGLE_CONFIG["LIFELONG_STAFF_GOOGLE_EMAIL"], "email_verified": True,
                        **overrides,
                    }
                    token = jwt.encode(claims, signing_key, algorithm="RS256")
                    with patch.object(StaffGoogleClient, "exchange_code", return_value=token):
                        self.assertEqual(callback(state).status_code, expected)
                    with client.session_transaction(base_url=HOST) as session:
                        self.assertEqual("staff_google" in session, expected == 303)
            self.assertEqual(callback(state).status_code, 403)
