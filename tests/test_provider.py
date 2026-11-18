"""A third signed adapter uses the real coordinator without scheduler or worker changes."""

import hashlib
import hmac
import json
import re
from typing import ClassVar

import fastapi
import pytest
from google_test_support import google_login as google_login
from job_support import start_job
from test_ui_access import ADMIN, ALICE, BOB

from mobile_dev import integrations, provider

SECRET = b"synthetic-provider-secret-not-a-real-credential"
LABELS = ["agent:claude", "platform:darwin", "simulator:ios"]


class Example:
    name: ClassVar[str] = "example"
    label: ClassVar[str] = "Example"
    max_body: ClassVar[int] = 1024
    enabled = True
    error = None

    @classmethod
    def from_env(cls, db, sdk):
        return cls() if cls.enabled else None

    @staticmethod
    def valid_actor(alias):
        return re.fullmatch(r"example:workspace:[a-z0-9-]{1,32}", alias) is not None

    def receive(self, body, headers, db):
        expected = hmac.new(SECRET, body, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(headers.get("x-example-signature", ""), expected):
            raise provider.InvalidRequest("Private verification details")
        if self.error is not None:
            raise self.error
        event = json.loads(body)
        for field in ("actor", "conversation", "event"):
            if not isinstance(event.get(field), str) or not re.fullmatch(
                r"[a-z0-9-]{1,32}", event[field]
            ):
                raise ValueError("Invalid event identifier")
        prompt = event["text"].strip()
        if not prompt:
            raise ValueError("Empty request")
        actor = "example:workspace:" + event["actor"]
        with db.connect() as connection:
            job = db.submit_in_transaction(
                connection,
                title=prompt[:120],
                owner=actor,
                source="example:workspace:" + event["conversation"],
                prompt=prompt,
                kind="agent",
                request_key="example:workspace:" + event["event"],
                requirements=LABELS,
            )
            db.add_participant(connection, job["session"], actor)


@pytest.fixture
def example(google_login):
    google_login.monkeypatch.setattr(integrations, "ADAPTERS", (*integrations.ADAPTERS, Example))
    google_login.monkeypatch.delenv("MOBILE_DEV_LOCAL_TEST_DRIVER", raising=False)
    return google_login


def send(client, event="first", conversation="thread", actor="alice", text="Fix the export"):
    body = json.dumps(dict(event=event, conversation=conversation, actor=actor, text=text)).encode()
    return client.post(
        "/integrations/example/events",
        content=body,
        headers={"X-Example-Signature": hmac.new(SECRET, body, hashlib.sha256).hexdigest()},
    )


def bind(client, example, actor, account):
    return client.post(
        "/api/access/bindings",
        headers=example.headers(ADMIN),
        json={"alias": "example:workspace:" + actor, "email": account},
    )


def test_third_adapter_deduplication_restart_affinity_and_browser_participation(example, request):
    example.monkeypatch.setenv("MOBILE_DEV_DATABASE_URL", request.getfixturevalue("database_url"))
    with example.client() as client:
        assert send(client).json() == {"ok": True}
        assert send(client).status_code == 200
        db = client.app.state.store
        assert len(db.snapshot()["jobs"]) == 1
        assert bind(client, example, "alice", ALICE).status_code == 200
        assert (
            len(
                client.get(
                    "/api/preview-state?source=example%3Aworkspace%3Athread",
                    headers=example.headers(ALICE),
                ).json()["sessions"]
            )
            == 1
        )
        assert (
            client.get(
                "/api/preview-state?source=example%3Aworkspace%3Athread",
                headers=example.headers(BOB),
            ).json()["sessions"]
            != []
        )
        first = start_job(db, "mac-a", "third adapter", capability_labels=LABELS)
        assert first["kind"] == "agent" and first["prompt"] == "Fix the export"
        db.finish(first["id"], "mac-a", first["lease"], "succeeded", "implemented")
    with example.client() as client:
        assert send(client).status_code == 200
        assert (
            send(client, "followup", actor="bob", text="Also handle empty input").status_code == 200
        )
        assert bind(client, example, "bob", BOB).status_code == 200
        db = client.app.state.store
        assert len(db.snapshot()["jobs"]) == 2
        assert start_job(db, "mac-b", "wrong Mac", capability_labels=LABELS) is None
        followup = start_job(db, "mac-a", "session owner", capability_labels=LABELS)
        assert followup["session"] == first["session"]
        assert followup["prompt"] == "Also handle empty input"
        sessions = client.get(
            "/api/preview-state?source=example%3Aworkspace%3Athread", headers=example.headers(BOB)
        ).json()["sessions"]
        assert len(sessions) == 1 and sessions[0]["writable"]
        assert send(client, "followup", text="Changed retry input").status_code == 409


def test_provider_actors_do_not_need_employee_links_or_share_a_person_quota(example):
    with example.client() as client:
        assert send(client).status_code == 200
        assert send(client, "second", "other-thread", "alice").status_code == 200
        db = client.app.state.store
        first = start_job(db, "mac-a", "test", capability_labels=LABELS)
        second = start_job(db, "mac-b", "test", capability_labels=LABELS)
        assert first is not None and second is not None
        assert first["session"] != second["session"]


@pytest.mark.parametrize("access", ["read", "deny"])
def test_third_provider_followups_obey_explicit_session_grants(example, access):
    with example.client() as client:
        assert send(client).status_code == 200
        job = client.app.state.store.snapshot()["jobs"][0]
        assert bind(client, example, "alice", ALICE).status_code == 200
        assert (
            client.post(
                f"/api/sessions/{job['session']}/access",
                headers=example.headers(ADMIN),
                json={"email": ALICE, "access": access},
            ).status_code
            == 200
        )
        assert send(client, "denied-followup", text="Another request").status_code == 403
        assert len(client.app.state.store.snapshot()["jobs"]) == 1


@pytest.mark.parametrize(
    ("error", "status"),
    [
        (provider.InvalidRequest("private"), 401),
        (ValueError("private"), 400),
        (RuntimeError("private"), 503),
        (OSError("private"), 503),
    ],
)
def test_provider_errors_are_sanitized_and_do_not_enqueue(example, error, status):
    example.monkeypatch.setattr(Example, "error", error)
    with example.client() as client:
        response = send(client)
        assert response.status_code == status and "private" not in response.text
        assert client.app.state.store.snapshot()["jobs"] == []


def test_provider_signature_body_limit_disabled_unknown_and_ingress_boundaries(example):
    with example.client() as client:
        assert client.post("/integrations/example/events", content=b"{}").status_code == 401
        assert (
            client.post(
                "/integrations/example/events", content=b"x" * (Example.max_body + 1)
            ).status_code
            == 413
        )
        assert client.post("/integrations/unknown/events").status_code == 404
        assert client.app.state.store.snapshot()["jobs"] == []
    example.monkeypatch.setattr(Example, "enabled", False)
    with example.client() as client:
        assert send(client).status_code == 404
    example.monkeypatch.setattr(Example, "enabled", True)


def test_duplicate_adapter_registration_is_rejected():
    with pytest.raises(ValueError, match="duplicate provider"):
        provider.mount(fastapi.FastAPI(), None, (Example, Example), None)


def test_actor_validation_stays_inside_the_registered_namespace(monkeypatch):
    monkeypatch.setattr(integrations, "ADAPTERS", (Example,))
    monkeypatch.setattr(Example, "valid_actor", lambda _alias: True)
    assert integrations.valid_actor("example:workspace:alice")
    assert not integrations.valid_actor("user:alice@example.com")
    assert not integrations.valid_actor("slack:T123:U123")
    assert not integrations.valid_actor(None)


def test_signed_provider_coexists_with_google_browser_login(example):
    with example.client() as client:
        assert send(client).status_code == 200
        assert (
            client.get("/api/preview-state?source=example%3Aworkspace%3Athread").status_code == 401
        )
        assert bind(client, example, "alice", ALICE).status_code == 200
        assert (
            client.get(
                "/api/preview-state?source=example%3Aworkspace%3Athread",
                headers=example.headers(ALICE),
            ).status_code
            == 200
        )
