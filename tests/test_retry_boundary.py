"""A retry becoming due during delivery must retain its durable wake-up."""

import time
from types import SimpleNamespace

import pytest
from test_github_mentions import integration as integration
from test_github_recovery import scene as github_scene  # noqa: F401 -- pytest fixture registration
from test_linear_replies import session_id
from test_linear_replies import setup as linear_scene  # noqa: F401 -- pytest fixture registration
from test_slack_replies import setup as slack_scene  # noqa: F401 -- pytest fixture registration

from mobile_dev import github_replies, linear_replies, provider_work, replies, slack_replies


@pytest.mark.parametrize("surface", ["github", "linear", "slack"])
def test_retry_maturing_during_attempt_is_delivered_without_another_event(
    request, monkeypatch, surface
):
    scene = request.getfixturevalue(surface + "_scene")
    delivery = scene.delivery
    retry_at = scene.clock[0] + 1
    if surface == "github":
        session = scene.session
        with scene.db.connect() as connection:
            connection.execute("UPDATE github_requests SET retry_at=%s", (scene.clock[0] + 1,))
        step = delivery.step
    elif surface == "linear":
        session = session_id(scene)
        item = delivery.claim(session)
        delivery.finish(item, "ready", delay=1, error="Temporary transport failure")
        scene.clock[0] += 0.5  # The shared request pacing has elapsed; the retry has not.
        step = delivery.step
    else:
        session = scene.job["session"]
        with scene.db.connect() as connection:
            connection.execute(
                "INSERT INTO slack_inputs(job,message_ts) VALUES(%s,%s)",
                (scene.job["id"], "1793521000.000001"),
            )
            connection.execute(
                "INSERT INTO slack_replies(job,channel,retry_at) VALUES(%s,'C123',%s)",
                (scene.job["id"], scene.clock[0] + 1),
            )
        step = delivery.step

    monkeypatch.setattr(provider_work, "time", SimpleNamespace(time=lambda: scene.clock[0]))

    def advancing_clock():
        observed = scene.clock[0]
        scene.clock[0] = max(observed, retry_at + 1)
        return observed

    module = {"github": github_replies, "linear": linear_replies, "slack": slack_replies}[surface]
    monkeypatch.setattr(
        module, "time", SimpleNamespace(time=advancing_clock, monotonic=time.monotonic)
    )
    runner = replies.Replies([replies.Adapter(surface, step)], scene.db)
    try:
        assert runner.deliver_one(surface)
        # The clock crossed the saved retry while the adapter inspected it.
        # No job mutation or new provider event rescues this work.
        assert runner.queue.next(surface).session == session
        assert runner.deliver_one(surface)
        if surface == "github":
            assert len(scene.messages) == 1
        elif surface == "linear":
            assert len(scene.activities) == 1
        else:
            assert sum(call.url.path.endswith("chat.postMessage") for call in scene.calls) == 1
    finally:
        runner.close()
