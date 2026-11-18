"""Native replies exercise signed intake, durable transactions, and the real API client."""

import concurrent.futures
import dataclasses
import json
import time
from types import SimpleNamespace

import httpx
import pytest
from job_support import start_job
from test_linear import configure, payload, signed, uid

from mobile_dev import (
    failures,
    linear,
    linear_client,
    linear_replies,
    provider_sdk,
    provider_work,
    replies,
    repository_config,
    session_lifecycle,
    store,
)

CAPS = ["platform:darwin", "agent:claude", "simulator:ios"]


@pytest.fixture
def setup(tmp_path, monkeypatch, sdk_process):
    configure(tmp_path, monkeypatch)
    secret = tmp_path / "client-secret"
    secret.write_text("client-secret-not-a-real-credential")
    auth = linear_client.Config(secret, uid(2), uid(1), uid(3))
    config = linear_replies.Config(auth, "https://mobile.example")
    clock = [1000.0]
    monkeypatch.setattr(linear_replies, "time", SimpleNamespace(time=lambda: clock[0]))
    monkeypatch.setattr(
        linear_client, "time", SimpleNamespace(time=lambda: clock[0], monotonic=time.monotonic)
    )
    db = store.Store()
    integration = linear.Linear.from_env(None, sdk_process)

    def ingest(value, target=None):
        body = json.dumps(value).encode()
        integration.ingest(body, signed(body)["Linear-Signature"], target or db)

    ingest(payload())
    calls, activities = [], {}
    behavior = {}

    def handle(request):
        assert str(request.url) == "https://api.linear.app/oauth/token"
        return httpx.Response(
            200,
            json={
                "access_token": "not-a-real-token-for-linear",
                "token_type": "Bearer",
                "expires_in": 3600,
                "scope": "read write app:mentionable app:assignable",
            },
        )

    def call(operation, **parameters):
        calls.append({"operation": operation, "variables": parameters})
        if operation == "linear.identity":
            return {
                "id": behavior.get("user", uid(3)),
                "app": True,
                "active": True,
                "organization": {"id": uid(1)},
            }
        if operation == "linear.update_session":
            if behavior.get("link_hook"):
                behavior.pop("link_hook")()
            response = behavior.get("link_response")
            if response is not None:
                if response.status_code == 429:
                    raise provider_sdk.APIError("linear", "rate_limited", 429, clock[0] + 120)
                return {"success": True, "sessionId": response.json()["sessionId"]}
            return {"success": True, "sessionId": parameters["id"]}
        assert operation == "linear.create_activity"
        if behavior.get("create_errors"):
            error = behavior["create_errors"].pop(0)
            if error is not None:
                raise error
        if behavior.get("create_error"):
            raise behavior["create_error"]
        value = parameters["input"]
        identity = uid(1000 + len(activities))
        activities[identity] = {
            "id": identity,
            "content": value["content"],
            "agentSession": {"id": value["agentSessionId"]},
        }
        if behavior.get("lost_response"):
            raise provider_sdk.APIError("linear", "uncertain", 0, 0)
        return {"success": True, "activityId": identity}

    with httpx.Client(transport=httpx.MockTransport(handle)) as http:
        client = linear_client.Client(auth, http, SimpleNamespace(call=call))
        yield SimpleNamespace(
            db=db,
            config=config,
            client=client,
            clock=clock,
            calls=calls,
            activities=activities,
            behavior=behavior,
            ingest=ingest,
            delivery=linear_replies.Delivery(db, config, client),
        )


def session_id(s, native=10):
    with s.db.read() as connection:
        return connection.execute(
            "SELECT session FROM linear_sessions WHERE native_session=%s", (uid(native),)
        ).fetchone()["session"]


def advance(s, seconds=1):
    s.clock[0] += seconds


def sent(s, operation):
    return [call for call in s.calls if call["operation"] == operation]


@pytest.mark.parametrize("state", ["sending", "ready"])
def test_expiry_retires_scrubbed_delivery_without_blocking_other_sessions(setup, state):
    s = setup
    assert s.delivery.step(session_id(s))
    session = s.db.snapshot()["sessions"][0]["id"]
    with s.db.connect() as connection:
        connection.execute("UPDATE session_lifecycle SET touched=0 WHERE session=%s", (session,))
        connection.execute(
            "UPDATE linear_replies SET state=%s,deadline=0,lease='old-delivery'", (state,)
        )
    session_lifecycle.expiry_candidates(s.db, "mac")
    with s.db.connect() as connection:
        assert connection.execute("SELECT * FROM linear_replies").fetchone() is None
    advance(s)
    calls = len(s.calls)
    assert not s.delivery.step(session_id(s))
    assert len(s.calls) == calls
    s.ingest(payload(native=11, issue=21))
    assert s.delivery.step(session_id(s, 11))


@pytest.mark.parametrize("cleaned", [False, True])
def test_expiry_during_metadata_prevents_activity_and_preserves_other_sessions(setup, cleaned):
    s = setup
    job = start_job(s.db, "mac", "test", capability_labels=CAPS)
    s.db.finish(job["id"], "mac", job["lease"], "succeeded", "Done")
    session = session_id(s)

    def expire():
        with s.db.connect() as db:
            db.execute("UPDATE session_lifecycle SET touched=0 WHERE session=%s", (session,))
        assert session_lifecycle.expiry_candidates(s.db, "mac")
        if cleaned:
            session_lifecycle.cleaned(s.db, "mac", session)

    s.behavior["link_hook"] = expire
    assert s.delivery.step(session)
    assert not s.activities
    assert not s.delivery.step(session)
    s.ingest(payload(native=11, issue=21))
    assert s.delivery.step(session_id(s, 11))
    assert len(s.activities) == 1


@pytest.mark.parametrize("repository", ["example/mobile-app", "example-team/mobile.app"])
def test_status_links_final_response_and_restart(setup, monkeypatch, repository):
    s = setup
    config = dataclasses.replace(repository_config.load(), repository=repository)
    monkeypatch.setattr(repository_config, "load", lambda: config)
    assert s.delivery.step(session_id(s))
    first = next(iter(s.activities.values()))
    assert first["content"]["type"] == "thought"
    assert "Finding an available Mac" in first["content"]["body"]
    assert "Issue context" not in first["content"]["body"]
    job = start_job(s.db, "mac", "test", capability_labels=CAPS)
    advance(s)
    assert s.delivery.step(session_id(s))
    running = list(s.activities.values())[-1]
    assert running["content"]["body"].startswith("Working on your task...")
    assert "simulator becomes available after testing" in running["content"]["body"]
    with s.db.connect() as connection:
        connection.execute(
            "UPDATE session_lifecycle SET pr_url=%s WHERE session=%s",
            (config.pull_url_prefix + "123", job["session"]),
        )
    response = f"Fixed preview navigation.\nDraft: https://github.com/{repository}/pull/123"
    s.db.finish(
        job["id"],
        "mac",
        job["lease"],
        "succeeded",
        response,
        summary="Fixed preview navigation.",
        summary_outcome="completed",
    )
    advance(s)
    assert s.delivery.step(session_id(s))
    last = list(s.activities.values())[-1]
    assert last["content"]["type"] == "response"
    assert "pull/123" in last["content"]["body"]
    assert response in last["content"]["body"]
    assert "Fixed preview navigation." in last["content"]["body"]
    assert f"https://github.com/{repository}/pull/123" in last["content"]["body"]
    assert "other/repo" not in last["content"]["body"]
    assert sent(s, "linear.update_session")[-1]["variables"]["input"]["externalUrls"] == [
        {"label": "View PR", "url": config.pull_url_prefix + "123"},
        {"label": "View session", "url": f"https://mobile.example/#session={job['session']}"},
    ]
    restarted = linear_replies.Delivery(store.Store(), s.config, s.client)
    advance(s)
    assert not restarted.step(session_id(s))
    assert len(s.activities) == 3
    assert linear_replies.status(s.db)[0]["state"] == "delivered"


@pytest.mark.parametrize("state", ["failed", "cancelled"])
def test_failure_results_are_not_forwarded(setup, state):
    s = setup
    job = start_job(s.db, "mac", "test", capability_labels=CAPS)
    s.db.finish(job["id"], "mac", job["lease"], state, "private command failure output")
    assert s.delivery.step(session_id(s))
    assert "private command" not in list(s.activities.values())[-1]["content"]["body"]


@pytest.mark.parametrize("finish_followup", [False, True])
def test_completed_responses_survive_queued_followup_and_restart(setup, finish_followup):
    s = setup
    first = start_job(s.db, "mac", "test", capability_labels=CAPS)
    s.db.finish(
        first["id"],
        "mac",
        first["lease"],
        "succeeded",
        "First response: which option?",
        summary="First response: which option?",
    )
    s.ingest(payload("prompted"))
    if finish_followup:
        second = start_job(s.db, "mac", "test", capability_labels=CAPS)
        s.db.finish(
            second["id"],
            "mac",
            second["lease"],
            "succeeded",
            "Second response",
            summary="Second response",
        )
    s.behavior["lost_response"] = True
    assert s.delivery.step(session_id(s))
    assert "First response" in list(s.activities.values())[-1]["content"]["body"]
    s.behavior.pop("lost_response")
    restarted = linear_replies.Delivery(store.Store(), s.config, s.client)
    advance(s, 61)
    assert restarted.step(session_id(s))  # Retry the unacknowledged response.
    assert len(s.activities) == 2
    if not finish_followup:
        second = start_job(s.db, "mac", "test", capability_labels=CAPS)
        s.db.finish(
            second["id"],
            "mac",
            second["lease"],
            "succeeded",
            "Second response",
            summary="Second response",
        )
    advance(s)
    assert restarted.step(session_id(s))
    assert "Second response" in list(s.activities.values())[-1]["content"]["body"]
    advance(s)
    assert not restarted.step(session_id(s))
    assert len(s.activities) == 3


def test_only_verified_native_bindings_and_correct_app_are_used(setup):
    s = setup
    forged = s.db.submit(
        "forged", "owner", f"linear:{uid(1)}:{uid(2)}:{uid(99)}", "secret", "agent", "forged"
    )
    s.ingest(payload(native=11, issue=21))
    for target in (session_id(s), session_id(s, 11), forged["session"]):
        s.delivery.step(target)
        advance(s)
    assert {a["agentSession"]["id"] for a in s.activities.values()} == {uid(10), uid(11)}
    assert len(s.activities) == 2


def test_concurrent_claims_and_expiry_preserve_delivery_id_and_fence_old_sender(setup):
    s = setup
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        items = list(pool.map(lambda _: s.delivery.claim(session_id(s)), range(16)))
    (item,) = [item for item in items if isinstance(item, dict)]
    assert not s.delivery.finish({**item, "lease": "wrong"}, "delivered")
    advance(s, 61)
    recovered = s.delivery.claim(session_id(s))
    assert recovered["lease"] != item["lease"]
    assert not s.delivery.current(item)
    assert not s.delivery.finish(item, "delivered")
    assert s.delivery.finish(recovered, "ready", delay=60)


def test_stop_during_link_update_prevents_stale_activity_and_waits_for_worker(setup):
    s = setup
    job = start_job(s.db, "mac", "test", capability_labels=CAPS)
    s.behavior["link_hook"] = lambda: s.ingest(payload("prompted", signal="stop", second=2))
    assert s.delivery.step(session_id(s))
    assert not s.activities
    advance(s)
    assert not s.delivery.step(session_id(s))
    s.db.finish(job["id"], "mac", job["lease"], "cancelled", "stopped")
    assert s.delivery.step(session_id(s))
    final = next(iter(s.activities.values()))
    assert final["content"]["type"] == "response" and "stopped" in final["content"]["body"]


def test_rate_limit_is_shared_across_replicas_and_native_sessions(setup):
    s = setup
    s.ingest(payload(native=11, issue=21))
    s.behavior["link_response"] = httpx.Response(429, headers={"Retry-After": "120"})
    assert s.delivery.step(session_id(s))
    advance(s, 60)
    restarted = linear_replies.Delivery(store.Store(), s.config, s.client)
    before = len(s.calls)
    deferred = restarted.step(session_id(s, 11))
    assert isinstance(deferred, provider_work.Deferred) and deferred.until > s.clock[0]
    assert len(s.calls) == before
    advance(s, 61)
    s.behavior.clear()
    assert restarted.step(session_id(s, 11))
    assert list(s.activities.values())[-1]["agentSession"]["id"] == uid(11)


@pytest.mark.parametrize("existing_session", [False, True])
def test_runner_drains_independent_sessions_without_artificial_cooldown(
    setup, monkeypatch, existing_session
):
    s = setup
    monkeypatch.setattr(provider_work, "time", SimpleNamespace(time=lambda: s.clock[0]))
    runner = replies.Replies([replies.Adapter("linear", s.delivery.step)], s.db)
    try:
        assert runner.deliver_one("linear")
        if existing_session:
            advance(s, 1)
            while runner.deliver_one("linear"):
                pass
            assert runner.queue.next("linear") is None
        s.ingest(payload(native=11, issue=21))
        if existing_session:
            assert runner.deliver_one("linear")
            job = start_job(s.db, "mac", "test", capability_labels=CAPS)
            s.db.finish(
                job["id"],
                "mac",
                job["lease"],
                "succeeded",
                "Finished the original task.",
                summary="Finished the original task.",
                summary_outcome="completed",
            )
            s.ingest(payload("prompted", activity=31, second=2))
        before = len(s.activities)
        assert runner.deliver_one("linear")
        assert len(s.activities) == before + (2 if existing_session else 1)
        advance(s, 1)
        while runner.deliver_one("linear"):
            pass
        assert len(s.activities) == before + (2 if existing_session else 1)
        if existing_session:
            assert any(
                "Finished the original task" in a["content"]["body"] for a in s.activities.values()
            )
    finally:
        runner.close()


def test_queued_followup_enqueues_delivery_without_a_mac_or_job_update(setup, monkeypatch):
    s = setup
    monkeypatch.setattr(provider_work, "time", SimpleNamespace(time=lambda: s.clock[0]))
    runner = replies.Replies([replies.Adapter("linear", s.delivery.step)], s.db)
    try:
        assert runner.deliver_one("linear")
        advance(s, 1)
        while runner.deliver_one("linear"):
            pass
        assert runner.queue.next("linear") is None
        s.ingest(payload("prompted", activity=31, second=2))
        assert runner.queue.next("linear").session == session_id(s)
        assert all(job["state"] == "queued" for job in s.db.snapshot()["jobs"])
    finally:
        runner.close()


def test_runner_drains_coalesced_completed_responses_without_new_source_updates(setup, monkeypatch):
    s = setup
    monkeypatch.setattr(provider_work, "time", SimpleNamespace(time=lambda: s.clock[0]))
    for index, summary in enumerate(("First response.", "Second response.")):
        if index:
            s.ingest(payload("prompted", activity=31, second=2))
        job = start_job(s.db, "mac", "test", capability_labels=CAPS)
        s.db.finish(
            job["id"],
            "mac",
            job["lease"],
            "succeeded",
            summary,
            summary=summary,
            summary_outcome="completed",
        )
    runner = replies.Replies([replies.Adapter("linear", s.delivery.step)], s.db)
    try:
        for _ in range(5):
            while runner.deliver_one("linear"):
                pass
            if runner.queue.delay("linear") is None:
                break
            advance(s, 1)
        assert runner.queue.delay("linear") is None
        responses = [item["content"]["body"] for item in s.activities.values()]
        assert len(responses) == 2
        assert "First response." in responses[0] and "Second response." in responses[1]
    finally:
        runner.close()


def test_wrong_app_identity_never_reaches_mutations(setup):
    s = setup
    s.behavior["user"] = uid(99)
    with pytest.raises(linear_client.APIError, match="identity_mismatch"):
        s.delivery.step(session_id(s))
    assert not sent(s, "linear.update_session") and not sent(s, "linear.create_activity")
    row = linear_replies.status(s.db)[0]
    assert row["state"] == "ready" and "identity_mismatch" in row["error"]


def test_question_uses_awaiting_input_and_followup_does_not_repeat_completion(setup):
    s = setup
    first = start_job(s.db, "mac", "test", capability_labels=CAPS)
    s.db.finish(
        first["id"],
        "mac",
        first["lease"],
        "succeeded",
        "Which screen should I change?",
        summary="Which screen should I change?",
        summary_outcome="needs_input",
    )
    assert s.delivery.step(session_id(s))
    question = list(s.activities.values())[-1]["content"]
    assert question["type"] == "elicitation"
    assert question["body"].startswith("Needs your input.\n\nWhich screen should I change?")
    assert "View PR" not in question["body"] and "View recording" not in question["body"]
    advance(s)
    assert not s.delivery.step(session_id(s))
    s.ingest(payload("prompted"))
    assert s.delivery.step(session_id(s))
    assert list(s.activities.values())[-1]["content"]["type"] == "thought"
    advance(s)
    second = start_job(s.db, "mac", "test", capability_labels=CAPS)
    assert s.delivery.step(session_id(s))
    s.db.finish(
        second["id"],
        "mac",
        second["lease"],
        "succeeded",
        "Updated the requested screen.",
        summary="Updated the requested screen.",
        summary_outcome="completed",
    )
    advance(s)
    assert s.delivery.step(session_id(s))
    assert list(s.activities.values())[-1]["content"]["body"].startswith(
        "Completed.\n\nUpdated the requested screen."
    )
    advance(s)
    assert not s.delivery.step(session_id(s))
    assert question == next(iter(s.activities.values()))["content"]


@pytest.mark.parametrize("outcome", ["completed", "needs_input", "incomplete"])
def test_saved_preview_and_recording_links_share_slack_presentation(setup, outcome):
    s = setup
    job = start_job(s.db, "mac", "test", capability_labels=CAPS)
    with s.db.connect() as connection:
        connection.execute(
            "UPDATE session_lifecycle SET pr_url=%s,build=%s WHERE session=%s",
            (
                "https://github.com/example/mobile-app/pull/123",
                json.dumps({"job_id": job["id"]}),
                job["session"],
            ),
        )
    with s.db.connect() as connection:
        connection.execute(
            "INSERT INTO proofs(id,session,job,name,sha256,size,created,url) "
            "VALUES(%s,%s,%s,'after.mp4',%s,1024,1000,%s)",
            ("proof-one", job["session"], job["id"], "a" * 64, "gs://private-proof/after.mp4"),
        )
    s.db.finish(
        job["id"],
        "mac",
        job["lease"],
        "succeeded",
        "private transcript",
        summary="Fixed the screen.",
        summary_outcome=outcome,
    )
    assert s.delivery.step(session_id(s))
    final = list(s.activities.values())[-1]["content"]
    assert "Try the installed changes in the session’s live simulator." in final["body"]
    assert "[View recording](https://mobile.example/recordings/proof-one)" in final["body"]
    assert sent(s, "linear.update_session")[-1]["variables"]["input"]["externalUrls"][-1] == {
        "label": "View recording",
        "url": "https://mobile.example/recordings/proof-one",
    }
    # Later preview state changes must not send another completion for this turn.
    with s.db.connect() as connection:
        connection.execute(
            "UPDATE session_lifecycle SET build='' WHERE session=%s", (job["session"],)
        )
    advance(s)
    assert not s.delivery.step(session_id(s))


def test_failed_turn_does_not_get_lost_when_followup_is_queued(setup):
    s = setup
    job = start_job(s.db, "mac", "test", capability_labels=CAPS)
    s.db.finish(job["id"], "mac", job["lease"], "failed", "private failure output")
    s.ingest(payload("prompted"))
    assert s.delivery.step(session_id(s))
    assert list(s.activities.values())[-1]["content"]["type"] == "error"
    advance(s)
    assert s.delivery.step(session_id(s))
    assert list(s.activities.values())[-1]["content"]["type"] == "thought"


def test_cancelled_queued_followup_cannot_hide_earlier_result(setup):
    s = setup
    first = start_job(s.db, "mac", "test", capability_labels=CAPS)
    s.ingest(payload("prompted"))
    second = s.db.snapshot()["jobs"][-1]
    s.db.cancel(second["id"])
    assert s.delivery.step(session_id(s))
    assert list(s.activities.values())[-1]["content"]["type"] == "thought"
    s.db.finish(
        first["id"],
        "mac",
        first["lease"],
        "succeeded",
        "Fixed the first request.",
        summary="Fixed the first request.",
        summary_outcome="completed",
    )
    advance(s)
    assert s.delivery.step(session_id(s))
    assert "Fixed the first request." in list(s.activities.values())[-1]["content"]["body"]
    advance(s)
    assert s.delivery.step(session_id(s))
    assert "stopped" in list(s.activities.values())[-1]["content"]["body"]


def test_interruption_status_does_not_acknowledge_a_recoverable_turn(setup):
    s = setup
    job = start_job(s.db, "mac", "test", capability_labels=CAPS)
    with s.db.connect() as connection:
        connection.execute("UPDATE jobs SET state='interrupted' WHERE id=%s", (job["id"],))
    assert s.delivery.step(session_id(s))
    assert list(s.activities.values())[-1]["content"]["type"] == "error"
    with s.db.connect() as connection:
        assert (
            connection.execute("SELECT response_rowid FROM linear_replies").fetchone()[
                "response_rowid"
            ]
            == 0
        )
    advance(s)
    assert not s.delivery.step(session_id(s))


def test_late_summary_is_delivered_while_a_newer_turn_is_running(setup):
    s = setup
    first = start_job(s.db, "mac", "test", capability_labels=CAPS)
    s.db.finish(first["id"], "mac", first["lease"], "succeeded", "Original report")
    assert s.delivery.step(first["session"])
    advance(s)
    s.ingest(payload("prompted"))
    later = start_job(s.db, "mac", "test", capability_labels=CAPS)
    assert later["id"] != first["id"]
    s.db.enrich(first["id"], "mac", first["lease"], "Which color?", "Which color?", "needs_input")
    assert s.delivery.step(first["session"])
    latest = list(s.activities.values())[-1]["content"]
    assert latest["type"] == "elicitation" and "Which color?" in latest["body"]
    advance(s)
    assert s.delivery.step(first["session"])  # The newer running turn still gets its status.
    advance(s)
    before = len(s.activities)
    assert not s.delivery.step(first["session"])
    assert len(s.activities) == before


def test_old_response_revision_cannot_hide_a_later_question(setup):
    s = setup
    first = start_job(s.db, "mac", "test", capability_labels=CAPS)
    s.db.finish(first["id"], "mac", first["lease"], "succeeded", "first report")
    assert s.delivery.step(first["session"])
    advance(s)
    s.ingest(payload("prompted"))
    second = start_job(s.db, "mac", "test", capability_labels=CAPS)
    s.db.finish(second["id"], "mac", second["lease"], "succeeded", "second report")
    assert s.delivery.step(first["session"])
    advance(s)
    s.db.enrich(first["id"], "mac", first["lease"], "first report with corrected findings")
    s.db.enrich(
        second["id"], "mac", second["lease"], "Which option?", "Which option?", "needs_input"
    )
    before = len(s.activities)
    assert s.delivery.step(first["session"])
    assert len(s.activities) == before + 1
    assert (
        "first report with corrected findings" in list(s.activities.values())[-1]["content"]["body"]
    )
    assert s.delivery.step(first["session"])
    latest = list(s.activities.values())[-1]["content"]
    assert latest["type"] == "elicitation" and "Which option?" in latest["body"]


def test_stop_before_create_enqueues_a_notification_without_a_job(setup):
    s = setup
    s.ingest(payload("prompted", native=11, issue=21, signal="stop", second=2))
    with s.db.read() as connection:
        binding = connection.execute(
            "SELECT session FROM linear_sessions WHERE native_session=%s", (uid(11),)
        ).fetchone()
        target = binding["session"]
        assert not connection.execute("SELECT 1 FROM jobs WHERE session=%s", (target,)).fetchone()
        assert connection.execute(
            "SELECT 1 FROM provider_work WHERE surface='linear' AND session=%s", (target,)
        ).fetchone()
    assert s.delivery.step(target)
    assert "stopped before work started" in list(s.activities.values())[-1]["content"]["body"]


def test_unavailable_credential_reports_pending_and_recovers_after_fix(setup):
    s = setup
    secret = s.config.auth.secret_path
    original = secret.read_text()
    secret.write_text("")
    assert s.delivery.step(session_id(s))
    row = linear_replies.status(s.db)[0]
    assert row["state"] == "ready" and "credential_unavailable" in row["error"]
    assert not sent(s, "linear.update_session") and not sent(s, "linear.create_activity")
    secret.write_text(original)
    advance(s, 61)
    assert s.delivery.step(session_id(s))
    assert linear_replies.status(s.db)[0]["state"] == "delivered"
    assert len(sent(s, "linear.create_activity")) == 1


def test_confirmed_metadata_destination_conflict_stops_before_activity_send(setup):
    s = setup
    s.behavior["link_response"] = httpx.Response(
        200,
        json={"sessionId": uid(99)},
    )
    with pytest.raises(failures.InvariantViolation, match="metadata session mismatch"):
        s.delivery.step(session_id(s))
    row = linear_replies.status(s.db)[0]
    assert row["state"] == "ready" and "metadata session mismatch" in row["error"]
    assert not sent(s, "linear.create_activity")


def test_lost_reply_acknowledgement_may_duplicate_but_never_reexecutes_job(setup):
    s = setup
    s.behavior["lost_response"] = True
    assert s.delivery.step(session_id(s))
    assert linear_replies.status(s.db)[0]["state"] == "ready"
    jobs = s.db.snapshot()["jobs"]
    s.behavior.clear()
    advance(s, 61)
    assert s.delivery.step(session_id(s))
    assert linear_replies.status(s.db)[0]["state"] == "delivered"
    assert len(s.activities) == 2
    assert s.db.snapshot()["jobs"] == jobs


@pytest.mark.parametrize("retry_fails", [False, True])
def test_linear_content_rejection_retries_summary_and_retains_choice(setup, retry_fails):
    s = setup
    job = start_job(s.db, "mac", "test", capability_labels=CAPS)
    response = "## Findings\n\n| Item | Value |\n| --- | --- |\n| A | 2 |"
    s.db.finish(
        job["id"],
        "mac",
        job["lease"],
        "succeeded",
        response,
        summary="A has value 2.",
        summary_outcome="completed",
    )
    s.behavior["create_errors"] = [
        provider_sdk.APIError("linear", "content_rejected", 400, 0),
        provider_sdk.APIError("linear", "unavailable", 503, 0) if retry_fails else None,
    ]
    assert s.delivery.step(job["session"])
    attempts = sent(s, "linear.create_activity")
    assert len(attempts) == 2
    assert response in attempts[0]["variables"]["input"]["content"]["body"]
    fallback = attempts[1]["variables"]["input"]["content"]
    assert "A has value 2." in fallback["body"] and "Showing a summary" in fallback["body"]
    assert "View session" in fallback["body"]
    restarted = linear_replies.Delivery(store.Store(), s.config, s.client)
    advance(s, 31)
    if retry_fails:
        assert restarted.step(job["session"])
        assert sent(s, "linear.create_activity")[-1]["variables"]["input"]["content"] == fallback
    assert not restarted.step(job["session"])
    assert s.db.snapshot()["jobs"][0]["result"] == response


@pytest.mark.parametrize("kind", ["rejected", "unauthorized", "rate_limited", "uncertain"])
def test_linear_other_errors_do_not_trigger_summary_fallback(setup, kind):
    s = setup
    job = start_job(s.db, "mac", "test", capability_labels=CAPS)
    s.db.finish(
        job["id"], "mac", job["lease"], "succeeded", "Complete answer", summary="Short answer"
    )
    s.behavior["create_error"] = provider_sdk.APIError("linear", kind, 400, 0)
    assert s.delivery.step(job["session"])
    attempts = sent(s, "linear.create_activity")
    assert all(
        "Complete answer" in attempt["variables"]["input"]["content"]["body"]
        for attempt in attempts
    )
    assert len(attempts) == (2 if kind == "unauthorized" else 1)
    with s.db.read() as connection:
        assert (
            connection.execute("SELECT compact_fingerprint FROM linear_replies").fetchone()[
                "compact_fingerprint"
            ]
            == ""
        )
