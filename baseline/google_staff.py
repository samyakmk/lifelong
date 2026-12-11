import base64
import hashlib
import json
import secrets
from dataclasses import dataclass
from time import time
from urllib.parse import urlencode
from urllib.request import Request, urlopen

import jwt

GOOGLE_AUTHORIZE = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN = "https://oauth2.googleapis.com/token"
GOOGLE_ISSUERS = ("https://accounts.google.com", "accounts.google.com")
GOOGLE_KEYS = jwt.PyJWKClient("https://www.googleapis.com/oauth2/v3/certs", timeout=5)
FLOW_LIFETIME = 600


@dataclass(frozen=True, repr=False)
class StaffGoogleClient:
    client_id: str
    client_secret: str
    email: str

    @classmethod
    def from_settings(cls, settings):
        client_id = settings.get("LIFELONG_STAFF_GOOGLE_CLIENT_ID")
        client_secret = settings.get("LIFELONG_STAFF_GOOGLE_CLIENT_SECRET")
        email = settings.get("LIFELONG_STAFF_GOOGLE_EMAIL")
        if client_id and client_secret and email:
            return cls(client_id.strip(), client_secret.strip(), email.strip().casefold())
        return None

    def begin(self, redirect_uri):
        verifier = secrets.token_urlsafe(48)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        flow = {
            "state": secrets.token_urlsafe(32),
            "nonce": secrets.token_urlsafe(32),
            "verifier": verifier,
            "redirect_uri": redirect_uri,
            "created": time(),
        }
        params = {
            "client_id": self.client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": "openid email",
            "state": flow["state"],
            "nonce": flow["nonce"],
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "login_hint": self.email,
            "prompt": "select_account",
        }
        return flow, f"{GOOGLE_AUTHORIZE}?{urlencode(params)}"

    def complete(self, flow, code, state):
        if not (
            flow and code and state and state.isascii()
            and secrets.compare_digest(flow["state"], state)
            and 0 <= time() - flow["created"] <= FLOW_LIFETIME
        ):
            raise StaffGoogleError("This sign-in attempt expired. Start again.")
        return self.verify_token(self.exchange_code(flow, code), flow["nonce"])

    def exchange_code(self, flow, code):
        data = urlencode({
            "client_id": self.client_id,
            "client_secret": self.client_secret,
            "redirect_uri": flow["redirect_uri"],
            "code_verifier": flow["verifier"],
            "code": code,
            "grant_type": "authorization_code",
        }).encode()
        request = Request(GOOGLE_TOKEN, data=data, headers={"Content-Type": "application/x-www-form-urlencoded"})
        try:
            with urlopen(request, timeout=5) as response:
                return json.load(response)["id_token"]
        except (OSError, ValueError, KeyError, TypeError):
            raise StaffGoogleError("Google sign-in could not be completed. Try again.") from None

    def verify_token(self, token, nonce):
        try:
            key = GOOGLE_KEYS.get_signing_key_from_jwt(token).key
            claims = jwt.decode(
                token, key, algorithms=["RS256"], issuer=GOOGLE_ISSUERS, audience=self.client_id,
                options={"require": ["iss", "aud", "exp", "iat", "nonce", "sub", "email", "email_verified"],
                         "strict_aud": True},
            )
        except jwt.PyJWTError:
            raise StaffGoogleError("Google could not verify this sign-in. Try again.") from None
        if claims["nonce"] != nonce or claims.get("azp", self.client_id) != self.client_id:
            raise StaffGoogleError("This sign-in attempt expired. Start again.")
        if (
            claims["email_verified"] is not True or not isinstance(claims["email"], str)
            or claims["email"].casefold() != self.email
        ):
            raise StaffGoogleError("This Google account is not authorized to access staff.")
        return {"email": self.email, "expires": int(claims["exp"])}


class StaffGoogleError(Exception):
    pass
