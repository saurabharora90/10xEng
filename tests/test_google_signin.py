"""Real Google SDK signature/claim checks and application login/session boundaries."""

import time

import jwt
import pytest
import test_slack as slack_tests
from app_support import FENCE, create_app
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
from google_test_support import ADMIN, ALICE, BOB, CLIENT_ID, ORIGIN, UI
from google_test_support import google_login as google_login
from job_support import start_job
from starlette.websockets import WebSocketDisconnect

from mobile_dev import google_signin, live, ui_access

WORKER = "w" * 30


def login(client, fixture, account=ALICE, **claims):
    challenge = client.get("/auth/google/start")
    assert challenge.status_code == 200
    nonce = challenge.json()["nonce"]
    return client.post(
        "/auth/google/login",
        headers=ORIGIN,
        json={"nonce": nonce, "credential": fixture.assertion(account, nonce=nonce, **claims)},
    )


def test_login_cookie_is_opaque_secure_and_survives_new_application_instance(google_login):
    with google_login.client() as client:
        response = login(client, google_login)
        assert response.status_code == 200 and response.json() == {"ok": True}
        cookie = response.headers.get_list("set-cookie")[0]
        assert all(value in cookie for value in ("HttpOnly", "Secure", "SameSite=strict", "Path=/"))
        token = client.cookies[google_signin.COOKIE]
        assert google_signin.OPAQUE.fullmatch(token) and ALICE not in token
        with google_login.access().db.connect() as db:
            row = db.execute("SELECT * FROM browser_sessions").fetchone()
            assert (
                row["token_hash"] == google_signin.digest(token)
                and row["subject"] == "google-sub-" + ALICE
            )
            assert token not in str(dict(row))
        with google_login.client() as another_instance:
            another_instance.cookies.set(google_signin.COOKIE, token)
            viewer = another_instance.get("/api/preview-state").json()["viewer"]
            assert viewer == {"mode": "google", "email": ALICE, "admin": False}
        # A successful login rotates the old application cookie.
        assert login(client, google_login).status_code == 200
        with google_login.client() as other:
            other.cookies.set(google_signin.COOKIE, token)
            assert other.get("/api/preview-state").status_code == 401


@pytest.mark.parametrize(
    "claims",
    [
        {"iss": "https://evil.example"},
        {"aud": "wrong-client"},
        {"aud": [CLIENT_ID]},
        {"exp": 1},
        {"iat": int(time.time()) + 600},
        {"exp": True},
        {"exp": "future"},
        {"sub": ""},
        {"email": ""},
        {"email_verified": False},
        {"email_verified": "true"},
        {"hd": "other.example"},
        {"hd": None},
        {"nonce": "wrong-nonce"},
        {"exp": int(time.time()) + 7200},
    ],
)
def test_google_claims_fail_closed(google_login, claims):
    with google_login.client() as client:
        challenge = client.get("/auth/google/start").json()
        token_claims = {"nonce": challenge["nonce"], **claims}
        token = google_login.assertion(**token_claims)
        response = client.post(
            "/auth/google/login",
            headers=ORIGIN,
            json={"nonce": challenge["nonce"], "credential": token},
        )
        assert response.status_code in (401, 403)
        assert token not in response.text
        assert client.get("/api/preview-state").status_code == 401


def test_signature_wrong_key_algorithm_and_malformed_tokens(google_login):
    other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    for token in (
        "broken",
        "x" * 8193,
        jwt.encode({"email": ADMIN}, "attacker" * 8, algorithm="HS256"),
        google_login.assertion(signing=other),
    ):
        with google_login.client() as client:
            nonce = client.get("/auth/google/start").json()["nonce"]
            response = client.post(
                "/auth/google/login", headers=ORIGIN, json={"nonce": nonce, "credential": token}
            )
            assert response.status_code == 401 and token not in response.text


def test_login_challenge_is_cookie_bound_one_use_and_expires(google_login):
    with google_login.client() as client, google_login.client() as stranger:
        nonce = client.get("/auth/google/start").json()["nonce"]
        body = {"nonce": nonce, "credential": google_login.assertion(nonce=nonce)}
        assert stranger.post("/auth/google/login", headers=ORIGIN, json=body).status_code == 401
        assert client.post("/auth/google/login", headers=ORIGIN, json=body).status_code == 200
        assert client.post("/auth/google/login", headers=ORIGIN, json=body).status_code == 401
        nonce = client.get("/auth/google/start").json()["nonce"]
        google_login.clock["offset"] += 301
        assert (
            client.post(
                "/auth/google/login",
                headers=ORIGIN,
                json={"nonce": nonce, "credential": google_login.assertion(nonce=nonce)},
            ).status_code
            == 401
        )


def test_all_verified_work_domain_accounts_are_admitted(google_login):
    with google_login.client() as client:
        assert login(client, google_login, "new-colleague@example.com").status_code == 200
        assert login(client, google_login, "alice@other.com").status_code == 403
        assert login(client, google_login, ALICE, hd="other.com").status_code == 403
    with google_login.client() as client:
        assert login(client, google_login, "new-user@example.com").status_code == 200


def test_browser_credentials_do_not_bypass_workers_and_webhooks(google_login):
    slack_tests.configure(google_login.path, google_login.monkeypatch)
    with google_login.client() as client:
        assert login(client, google_login, ADMIN).status_code == 200
        assert client.get("/worker/status?worker=mac").status_code == 401
        assert client.post("/integrations/slack/events", json={}).status_code == 401
        assert slack_tests.send(client, slack_tests.payload()).status_code == 200
        for headers in (
            {"authorization": "Bearer " + UI},
            {"x-goog-iap-jwt-assertion": "spoof"},
            {"x-goog-authenticated-user-email": ADMIN},
        ):
            with google_login.client() as outsider:
                outsider.cookies.set("mobile_dev", UI)
                assert outsider.get("/api/preview-state", headers=headers).status_code == 401
        assert client.post("/login", json={"token": UI}).status_code == 404


def test_csrf_logout_session_expiry_and_open_websocket_revocation(google_login, monkeypatch):
    monkeypatch.setattr(live, "REFRESH_SECONDS", 0.1)
    monkeypatch.setattr(live, "AUTHORIZATION_SECONDS", 0.5)
    with google_login.client() as client:
        assert login(client, google_login).status_code == 200
        token = client.cookies[google_signin.COOKIE]
        policy = google_login.access()
        principal = policy.authenticate({}, {google_signin.COOKIE: token})
        job = client.app.state.store.submit(
            "test", "user:" + ALICE, "local", "test", "diagnostic", "logout"
        )
        start_job(client.app.state.store, "mac", "test")
        for origin in (None, "https://evil.example", "null"):
            headers = {} if origin is None else {"origin": origin}
            assert client.post("/logout", headers=headers, json={}).status_code == 403
            assert (
                client.post(
                    "/api/sessions/" + job["session"], headers=headers, json={"state": "closed"}
                ).status_code
                == 403
            )
        with (
            client.websocket_connect(
                "/worker/live/" + job["session"] + "?worker=mac",
                headers={"Authorization": "Bearer " + WORKER, **FENCE},
            ) as _producer,
            client.websocket_connect(
                "/api/sessions/" + job["session"] + "/live", headers=ORIGIN
            ) as viewer,
        ):
            assert viewer.receive_json() == {"controller": True}
            assert client.post("/logout", headers=ORIGIN, json={}).status_code == 200
            with pytest.raises(WebSocketDisconnect):
                viewer.receive_json()
        assert not policy.session(principal, job["session"])
        client.cookies.set(google_signin.COOKIE, token)
        assert client.get("/api/preview-state").status_code == 401
        assert login(client, google_login, BOB).status_code == 200
        google_login.clock["offset"] += google_signin.SESSION_SECONDS + 1
        assert client.get("/api/preview-state").status_code == 401


@pytest.mark.parametrize("replacement", ["cookie", "eviction"])
def test_replaced_login_closes_existing_viewers_before_later_signout(google_login, replacement):
    with google_login.client() as client:
        assert login(client, google_login).status_code == 200
        token = client.cookies[google_signin.COOKIE]
        db = client.app.state.store
        job = db.submit("test", "user:" + ALICE, "rotation", "test", "diagnostic", "rotation")
        start_job(db, "mac", "test")
        if replacement == "eviction":
            # Make this the oldest retained session, while keeping its login valid.
            with db.connect() as connection:
                connection.execute(
                    "UPDATE browser_sessions SET expires=%s WHERE token_hash=%s",
                    (time.time() + 60, google_signin.digest(token)),
                )
            for _ in range(19):
                google_login.headers(ALICE)
            client.cookies.clear()
        with client.websocket_connect(
            "/worker/live/" + job["session"] + "?worker=mac",
            headers={"Authorization": "Bearer " + WORKER, **FENCE},
        ) as producer:
            with client.websocket_connect(
                "/api/sessions/" + job["session"] + "/live",
                headers={**ORIGIN, "cookie": google_signin.COOKIE + "=" + token},
            ) as previous:
                assert previous.receive_json() == {"controller": True}
                producer.receive_json()
                assert login(client, google_login).status_code == 200
                with pytest.raises(WebSocketDisconnect):
                    previous.receive_json()
            # The replacement login still works, and its own sign-out closes it.
            with client.websocket_connect(
                "/api/sessions/" + job["session"] + "/live", headers=ORIGIN
            ) as current:
                assert current.receive_json() == {"controller": True}
                client.post("/logout", headers=ORIGIN, json={}).raise_for_status()
                with pytest.raises(WebSocketDisconnect):
                    current.receive_json()


def test_google_certificate_outage_is_sanitized_and_nonce_consumed(google_login):
    google_login.behavior["status"] = 503
    with google_login.client() as client:
        nonce = client.get("/auth/google/start").json()["nonce"]
        body = {"nonce": nonce, "credential": google_login.assertion(nonce=nonce)}
        response = client.post("/auth/google/login", headers=ORIGIN, json=body)
        assert response.status_code == 503 and response.json() == {"detail": "Identity unavailable"}
        assert client.get("/api/preview-state").status_code == 401
        calls = len(google_login.calls)
        google_login.behavior["status"] = 200
        assert client.post("/auth/google/login", headers=ORIGIN, json=body).status_code == 401
        assert len(google_login.calls) == calls


@pytest.mark.parametrize(
    "setting,value",
    [
        ("MOBILE_DEV_GOOGLE_CLIENT_ID", "wrong"),
        ("MOBILE_DEV_PUBLIC_URL", "http://testserver"),
        ("MOBILE_DEV_PUBLIC_URL", "https://testserver/path"),
        ("MOBILE_DEV_GOOGLE_DOMAIN", ""),
        ("MOBILE_DEV_GOOGLE_ADMINS", "outside@other.com"),
    ],
)
def test_invalid_google_configuration_fails_closed(google_login, setting, value):
    google_login.monkeypatch.setenv(setting, value)
    with pytest.raises(RuntimeError):
        ui_access.Access.from_env(None, UI)


def test_localhost_http_login_is_local_only_and_uses_distinct_cookies(google_login):
    google_login.monkeypatch.setenv("MOBILE_DEV_PUBLIC_URL", "http://localhost:8765")
    with TestClient(create_app(UI), base_url="http://localhost:8765") as client:
        challenge = client.get("/auth/google/start")
        assert "Secure" not in challenge.headers["set-cookie"]
        assert challenge.headers["referrer-policy"] == "no-referrer-when-downgrade"
        nonce = challenge.json()["nonce"]
        result = client.post(
            "/auth/google/login",
            headers={"origin": "http://localhost:8765"},
            json={"nonce": nonce, "credential": google_login.assertion(nonce=nonce)},
        )
        assert result.status_code == 200
        assert "mobile_dev_session" in client.cookies and google_signin.COOKIE not in client.cookies
        assert client.get("/api/preview-state").json()["viewer"]["email"] == ALICE
        assert (
            client.post("/logout", headers={"origin": "http://localhost:8765"}, json={}).status_code
            == 200
        )
        assert client.get("/api/preview-state").status_code == 401
    google_login.monkeypatch.setenv("K_SERVICE", "mobile-dev-api")
    with pytest.raises(RuntimeError):
        ui_access.Access.from_env(None, UI)


def test_untrusted_login_body_and_nonce_are_bounded_and_not_echoed(google_login):
    with google_login.client() as client:
        for payload, status in ((b"x" * 10001, 413), (b"not-json", 400), (b"[]", 400)):
            response = client.post(
                "/auth/google/login",
                headers={**ORIGIN, "content-type": "application/json"},
                content=payload,
            )
            assert response.status_code == status and "not-json" not in response.text
        assert (
            client.post(
                "/auth/google/login", headers=ORIGIN, data={"credential": "hidden"}
            ).status_code
            == 415
        )
        nonce = client.get("/auth/google/start").json()["nonce"]
        response = client.post(
            "/auth/google/login",
            headers={"origin": "https://evil.example"},
            json={"nonce": nonce, "credential": "hidden"},
        )
        assert response.status_code == 403 and not google_login.calls
    with pytest.raises(google_signin.Rejected):
        google_login.access().google.login("credential", "a" * 43, "é")


def test_local_token_mode_allows_public_reply_url(monkeypatch):
    monkeypatch.setenv("MOBILE_DEV_PUBLIC_URL", "https://coordinator.example.com")
    monkeypatch.setenv("MOBILE_DEV_UI_AUTH", "token")
    with TestClient(create_app(UI)) as client:
        assert (
            client.get("/api/preview-state", headers={"authorization": "Bearer " + UI}).status_code
            == 200
        )
        assert client.get("/").headers["referrer-policy"] == "no-referrer"


def test_persistent_app_cookie_outlives_google_assertion_and_expires_after_30_days(google_login):
    with google_login.client() as client:
        response = login(client, google_login)
        cookie = response.headers.get_list("set-cookie")[0]
        max_age = int(cookie.split("Max-Age=")[1].split(";")[0])
        assert google_signin.SESSION_SECONDS - 2 <= max_age <= google_signin.SESSION_SECONDS
        token = client.cookies[google_signin.COOKIE]
    # Reopening a tab/browser reuses the application cookie, not Google's one-hour assertion.
    google_login.clock["offset"] = 86400
    with google_login.client() as reopened:
        reopened.cookies.set(google_signin.COOKIE, token)
        assert reopened.get("/api/preview-state").status_code == 200
        google_login.clock["offset"] = google_signin.SESSION_SECONDS + 1
        assert reopened.get("/api/preview-state").status_code == 401
