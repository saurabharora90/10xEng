"""Real Google-library RSA verification with only Google's certificate transport replaced."""

import json
import time
from types import SimpleNamespace

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

from mobile_dev import google_signin, store, ui_access

UI = "u" * 30
CLIENT_ID = "123456789-test.apps.googleusercontent.com"
ALICE, BOB, ADMIN = "alice@example.com", "bob@example.com", "admin@example.com"
ORIGIN = {"origin": "https://testserver"}


@pytest.fixture
def google_login(tmp_path, monkeypatch):
    for key, value in {
        "MOBILE_DEV_UI_AUTH": "google",
        "MOBILE_DEV_GOOGLE_CLIENT_ID": CLIENT_ID,
        "MOBILE_DEV_PUBLIC_URL": "https://testserver",
        "MOBILE_DEV_GOOGLE_DOMAIN": "example.com",
        "MOBILE_DEV_GOOGLE_ADMINS": ADMIN,
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("MOBILE_DEV_REDIS_URL", raising=False)
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public = (
        private.public_key()
        .public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
        .decode()
    )
    calls, clock = [], {"offset": 0.0}
    real_time = time.time
    fake_time = SimpleNamespace(time=lambda: real_time() + clock["offset"])
    monkeypatch.setattr(google_signin, "time", fake_time)
    monkeypatch.setattr(ui_access, "time", fake_time)
    behavior = {"status": 200, "keys": {"first": public}}

    def certificates(self, url, method="GET", **kwargs):
        assert url == "https://www.googleapis.com/oauth2/v1/certs"
        calls.append(url)
        return SimpleNamespace(
            status=behavior["status"], data=json.dumps(behavior["keys"]).encode()
        )

    monkeypatch.setattr(google_signin.Browser, "google_request", certificates)

    def assertion(account=ALICE, *, nonce="", signing=None, kid="first", **overrides):
        now = int(real_time())
        claims = {
            "iss": "https://accounts.google.com",
            "aud": CLIENT_ID,
            "iat": now,
            "exp": now + 600,
            "sub": "google-sub-" + account,
            "email": account,
            "email_verified": True,
            "hd": "example.com",
            "nonce": nonce,
        }
        claims.update(overrides)
        return jwt.encode(claims, signing or private, algorithm="RS256", headers={"kid": kid})

    def access():
        return ui_access.Access.from_env(store.Store(), UI)

    def headers(account=ALICE):
        policy = access()
        nonce = policy.google.begin()
        claims = policy.google.login(assertion(account, nonce=nonce), nonce, nonce)
        assert policy.allowed(claims["email"])
        token, _, _ = policy.google.issue(claims)
        return {"cookie": google_signin.COOKIE + "=" + token, **ORIGIN}

    class BrowserClient(TestClient):
        def websocket_connect(self, url, **kwargs):
            if url.startswith("/"):
                url = "wss://testserver" + url
            return super().websocket_connect(url, **kwargs)

    def client():
        # Deferred to avoid a fixture/module import cycle.
        from app_support import create_app

        return BrowserClient(create_app(UI), base_url="https://testserver")

    return SimpleNamespace(
        client=client,
        headers=headers,
        assertion=assertion,
        access=access,
        behavior=behavior,
        calls=calls,
        clock=clock,
        path=tmp_path,
        public=public,
        private=private,
        monkeypatch=monkeypatch,
    )
