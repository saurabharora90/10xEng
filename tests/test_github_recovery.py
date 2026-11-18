"""Durable notification recovery, shared SDK quota and confirmed-target invariants."""

import time
from types import SimpleNamespace

import pytest
from test_github_mentions import event, send
from test_github_mentions import integration as integration

from mobile_dev import (
    failures,
    github_app,
    github_replies,
    github_sessions,
    provider_work,
    replies,
)


@pytest.fixture
def scene(integration, monkeypatch):
    db, session, pr, behavior, messages, requests, client, delivery = integration
    clock = [time.time()]
    monkeypatch.setattr(
        github_replies, "time", SimpleNamespace(time=lambda: clock[0], monotonic=time.monotonic)
    )
    monkeypatch.setattr(github_app, "time", SimpleNamespace(time=lambda: clock[0]))
    assert send(client, event()).status_code == 200
    return SimpleNamespace(
        db=db,
        session=session,
        pr=pr,
        behavior=behavior,
        messages=messages,
        requests=requests,
        client=client,
        delivery=delivery,
        clock=clock,
    )


def test_expired_delivery_keeps_recovery_work_at_the_lease_boundary(scene, monkeypatch):
    s = scene
    assert s.delivery.claim(s.session)
    with s.db.read() as connection:
        deadline = connection.execute("SELECT deadline FROM github_requests").fetchone()["deadline"]
    s.clock[0] = deadline
    monkeypatch.setattr(provider_work, "time", SimpleNamespace(time=lambda: s.clock[0]))
    runner = replies.Replies([replies.Adapter("github", s.delivery.step)], s.db)
    try:
        assert runner.deliver_one("github")
        pending = github_replies.status(s.db)[0]
        assert pending["state"] == "delivered"
        assert len(s.messages) == 1
        assert runner.queue.next("github") is None
    finally:
        runner.close()


def test_sdk_rate_limit_pauses_other_sessions_and_survives_sender_restart(scene):
    s = scene
    delay = 120
    s.behavior["quota"] = True
    assert s.delivery.step(s.session)
    assert not s.messages
    with s.db.read() as connection:
        quota = connection.execute("SELECT next_at FROM github_delivery_limits").fetchone()[
            "next_at"
        ]
    assert quota >= s.clock[0] + delay - 1
    assert github_replies.status(s.db)[0]["retry_at"] == quota

    other = s.db.submit("Other", "owner", "other", "Another task", "agent", "github:other")
    with s.db.connect() as connection:
        github_sessions.associate(
            connection,
            other["session"],
            s.db.repository_config.repository,
            s.db.repository_config.branch(other["session"]),
            43,
        )
        connection.execute("INSERT INTO github_requests(job,pr) VALUES(%s,43)", (other["id"],))
    restarted = github_replies.Delivery(s.db, s.delivery.app, s.delivery.public_url)
    before = len(s.requests)
    assert restarted.step(other["session"])
    deferred = restarted.step(other["session"])
    assert isinstance(deferred, provider_work.Deferred) and deferred.until == quota
    assert len(s.requests) == before
    s.clock[0] = quota + 1
    s.behavior["quota"] = None
    assert restarted.step(s.session)
    assert restarted.step(other["session"])
    assert len(s.messages) == 2


def test_different_comment_ack_preserves_target_and_durable_error(scene, monkeypatch):
    s = scene
    assert s.delivery.step(s.session)
    canonical = s.messages[0]["id"]
    s.db.set_session_state(s.session, "closed")
    original = s.delivery.app.sdk.call

    def wrong_target(operation, **parameters):
        accepted = original(operation, **parameters)
        return {**accepted, "id": canonical + 1}

    monkeypatch.setattr(s.delivery.app.sdk, "call", wrong_target)
    with pytest.raises(failures.InvariantViolation, match="different comment"):
        s.delivery.step(s.session)
    pending = github_replies.status(s.db)[0]
    assert pending["comment"] == canonical and "different comment" in pending["error"]
    monkeypatch.setattr(s.delivery.app.sdk, "call", original)
    s.clock[0] += 31
    assert s.delivery.step(s.session)
    assert github_replies.status(s.db)[0]["state"] == "delivered"
    assert any("different comment" in event["message"] for event in s.db.snapshot()["events"])
