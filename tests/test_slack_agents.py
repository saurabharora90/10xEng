"""Native Slack agent state and signed Stop events use the real durable store."""

import concurrent.futures
import json
import time
from decimal import Decimal

import httpx
import pytest
import test_slack as slack_tests
from job_support import start_job
from slack_sdk_support import Web
from test_slack_replies import advance
from test_slack_replies import setup as setup

from mobile_dev import failures, provider, provider_work, slack, slack_api, slack_replies


@pytest.fixture
def native(setup):
    s = setup

    def handle(request):
        s.calls.append(request)
        if request.url.path.endswith("auth.test"):
            if s.behavior.get("identity_hook"):
                s.behavior["identity_hook"]()
            return httpx.Response(
                200,
                json=s.behavior.get("identity", {"ok": True, "team_id": "T123", "user_id": "U999"}),
            )
        if s.behavior.get("raise"):
            raise s.behavior["raise"]
        return httpx.Response(
            s.behavior["status"], json=s.behavior["result"], headers=s.behavior.get("headers", {})
        )

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        s.delivery = slack_replies.Delivery(
            s.db, s.config, slack_api.Client(s.config, web=Web(client))
        )
        assert s.delivery.step(s.job["session"])
        advance(s)
        yield s


def status_calls(s):
    return [
        json.loads(r.content) for r in s.calls if r.url.path.endswith("/agents.sessions.setStatus")
    ]


def test_loading_refresh_and_completed_card_before_native_completion(native):
    s = native
    assert s.delivery.sync_session(s.job["session"])
    assert status_calls(s)[-1]["status"] == "processing"
    assert status_calls(s)[-1]["thread_ts"] == "1793521000.000001"
    advance(s)
    deferred = s.delivery.sync_session(s.job["session"])
    assert isinstance(deferred, provider_work.Deferred) and deferred.until > s.clock[0]
    assert len(status_calls(s)) == 1
    advance(s, 1800)
    restarted = slack_replies.Delivery(s.db, s.config, s.delivery.client)
    assert restarted.sync_session(s.job["session"])  # Refresh well before Slack's one-hour timeout.
    job = start_job(s.db, "mac", "test")
    s.db.finish(
        job["id"],
        "mac",
        job["lease"],
        "succeeded",
        "Done",
        summary="Fixed it",
        summary_outcome="completed",
    )
    advance(s)
    assert restarted.sync_session(s.job["session"]) is False
    assert len(status_calls(s)) == 2  # Final message has not been delivered yet.
    assert restarted.step(s.job["session"])
    assert s.calls[-1].url.path.endswith("/chat.update")
    advance(s)
    assert restarted.sync_session(s.job["session"])
    assert status_calls(s)[-1]["status"] == "active"
    assert sum(r.url.path.endswith("/chat.postMessage") for r in s.calls) == 1


@pytest.mark.parametrize(
    "state,outcome,expected",
    [
        ("succeeded", "needs_input", "suspended"),
        ("succeeded", "incomplete", "active"),
        ("failed", "incomplete", "active"),
        ("cancelled", "", "active"),
    ],
)
def test_terminal_outcomes(native, state, outcome, expected):
    s = native
    job = start_job(s.db, "mac", "test")
    s.db.finish(
        job["id"],
        "mac",
        job["lease"],
        state,
        "Result",
        summary="Task update",
        summary_outcome=outcome,
    )
    assert s.delivery.step(s.job["session"])
    advance(s)
    assert s.delivery.sync_session(s.job["session"])
    assert status_calls(s)[-1]["status"] == expected


def test_queued_followup_keeps_session_processing_and_closed_sessions_clear_loading(native):
    s = native
    job = start_job(s.db, "mac", "test")
    s.db.finish(job["id"], "mac", job["lease"], "succeeded", "Done")
    s.db.submit(
        "follow-up",
        "requester",
        "slack:T123:C123:1793521000.000001",
        "More",
        "agent",
        "slack:T123:A123:Ev124",
    )
    assert s.delivery.sync_session(s.job["session"])
    assert status_calls(s)[-1]["status"] == "processing"
    s.db.set_session_state(job["session"], "closed")
    advance(s)
    assert s.delivery.sync_session(s.job["session"])
    assert status_calls(s)[-1]["status"] == "closed"


@pytest.mark.parametrize(
    "failure",
    [
        "timeout",
        "rate_limit",
        "server",
        "service_unavailable",
        "internal_error",
        "fatal_error",
        "request_timeout",
        "org_login_required",
        "team_added_to_org",
        "envelope_rate_limit",
        "not_authorized",
        "team_access_not_granted",
        "access_denied",
        "ekm_access_denied",
        "not_allowed_token_type",
    ],
)
def test_native_status_failures_retry_without_duplicate_message(native, failure):
    s = native
    if failure == "timeout":
        s.behavior["raise"] = httpx.ReadTimeout("unknown response")
    elif failure == "rate_limit":
        s.behavior.update(status=429, headers={"Retry-After": "30"})
    elif failure == "server":
        s.behavior["status"] = 503
    else:
        s.behavior.update(
            result={
                "ok": False,
                "error": "ratelimited" if failure == "envelope_rate_limit" else failure,
            },
            headers={"Retry-After": "30"},
        )
    assert s.delivery.sync_session(s.job["session"])
    with s.db.read() as db:
        row = db.execute("SELECT * FROM slack_agent_sessions").fetchone()
    assert row["error"] and row["status"] == ""
    advance(s, 3)
    before = len(status_calls(s))
    assert s.delivery.sync_session(s.job["session"]) is not True
    assert len(status_calls(s)) == before
    s.behavior.pop("raise", None)
    s.behavior.update(status=200, result={"ok": True})
    advance(s, 61)
    assert s.delivery.sync_session(s.job["session"])
    assert len(status_calls(s)) == 2
    assert sum(r.url.path.endswith("/chat.postMessage") for r in s.calls) == 1


@pytest.mark.parametrize(
    "result",
    [
        {"ok": False, "error": "feature_disabled"},
        {"ok": True, "warning": "missing_agent_session_stopped_event_subscription"},
        [],
    ],
)
def test_native_status_configuration_error_remains_pending_and_visible(native, result):
    s = native
    s.behavior["result"] = result
    assert s.delivery.sync_session(s.job["session"])
    with s.db.read() as db:
        row = db.execute("SELECT * FROM slack_agent_sessions").fetchone()
    assert row["retry_at"] > s.clock[0] and not row["lease"] and row["error"]
    assert len(status_calls(s)) == 1


def test_concurrent_native_status_claims_send_once(native):
    s = native
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda _: s.delivery.sync_session(s.job["session"]), range(4)))
    assert sum(result is True for result in results) == 1
    assert len(status_calls(s)) == 1


def test_native_claim_rechecks_state_after_authentication(native):
    s = native
    s.delivery.client.verified = None
    s.behavior["identity_hook"] = lambda: s.db.set_session_state(s.job["session"], "closed")
    assert s.delivery.sync_session(s.job["session"])
    assert not status_calls(s)
    s.behavior.pop("identity_hook")
    advance(s, 61)
    assert s.delivery.sync_session(s.job["session"])
    assert status_calls(s)[-1]["status"] == "closed"


def stop_event(s, **overrides):
    return slack_tests.payload(
        type="agent_session_stopped",
        thread_ts="1793521000.000001",
        event_ts=f"{time.time():.6f}",
        **overrides,
    )


def ingest(s, payload):
    body = json.dumps(payload).encode()
    headers = slack_tests.signed(body)
    secret = s.config.token_path.parent / "signing"
    secret.write_text(slack_tests.SECRET)
    adapter = slack.Slack(secret, "T123", "A123", "U999")
    return adapter.ingest(
        body, headers["X-Slack-Request-Timestamp"], headers["X-Slack-Signature"], s.db
    )


@pytest.mark.parametrize("running", [False, True])
@pytest.mark.parametrize("action", ["stop", "close"])
def test_native_stop_keeps_processing_until_worker_confirms_stop(native, running, action):
    s = native
    with s.db.connect() as db:
        s.db.add_participant(db, s.job["session"], "slack:T123:U123")
    claimed = start_job(s.db, "mac", "test") if running else None
    assert s.delivery.sync_session(s.job["session"])
    assert status_calls(s)[-1]["status"] == "processing"
    if action == "stop":
        ingest(s, stop_event(s))
    else:
        s.db.set_session_state(s.job["session"], "closed")
    final_status = "active" if action == "stop" else "closed"
    advance(s)
    changed = s.delivery.sync_session(s.job["session"])
    if running:
        assert isinstance(changed, provider_work.Deferred) and changed.until > s.clock[0]
    else:
        assert changed is True
    assert status_calls(s)[-1]["status"] == ("processing" if running else final_status)
    assert s.db.snapshot()["jobs"][0]["state"] == ("cancelling" if running else "cancelled")
    if running:
        with s.db.connect() as db:
            db.execute("UPDATE jobs SET deadline=0")
            s.db.expire(db)
        assert s.db.snapshot()["jobs"][0]["state"] == "interrupted"
        advance(s)
        deferred = s.delivery.sync_session(s.job["session"])
        assert isinstance(deferred, provider_work.Deferred) and deferred.until > s.clock[0]
        assert status_calls(s)[-1]["status"] == "processing"
        assert s.db.reconcile_completion(claimed["id"], "mac", claimed["lease"]) == {
            "state": "cancelling"
        }
        s.db.finish(claimed["id"], "mac", claimed["lease"], "cancelled", "Worker confirmed stopped")
        advance(s)
        assert s.delivery.sync_session(s.job["session"])
        assert status_calls(s)[-1]["status"] == final_status


@pytest.mark.parametrize("running", [False, True])
def test_signed_native_stop_cancels_work_preserves_session_and_deduplicates(native, running):
    s = native
    with s.db.connect() as db:
        s.db.add_participant(db, s.job["session"], "slack:T123:U123")
    claimed = start_job(s.db, "mac", "test") if running else None
    event = stop_event(s)
    ingest(s, event)
    ingest(s, event)
    state = s.db.snapshot()
    assert state["jobs"][0]["state"] == ("cancelling" if running else "cancelled")
    assert state["sessions"][0]["state"] == "open"
    assert sum(e["message"] == "Cancellation requested" for e in state["events"]) == 1
    if claimed:
        assert s.db.heartbeat(claimed["id"], "mac", claimed["lease"]) == {"cancel": True}
    # A retry of the same Stop must not cancel later follow-up work.
    followup = s.db.submit(
        "follow-up",
        "requester",
        "slack:T123:C123:1793521000.000001",
        "More",
        "agent",
        "slack:T123:A123:Ev124",
    )
    ingest(s, event)
    assert (
        next(j for j in s.db.snapshot()["jobs"] if j["id"] == followup["id"])["state"] == "queued"
    )


def test_native_stop_rejects_nonparticipant_and_wrong_app(native):
    s = native
    with pytest.raises(provider.ForbiddenRequest):
        ingest(s, stop_event(s, user="U456"))
    wrong_app = stop_event(s)
    wrong_app["api_app_id"] = "A456"
    assert ingest(s, wrong_app) is None
    assert s.db.snapshot()["jobs"][0]["state"] == "queued"


def test_native_failure_does_not_block_final_message(native):
    s = native
    s.behavior["raise"] = httpx.ReadTimeout("temporary outage")
    assert s.delivery.sync_session(s.job["session"])
    s.behavior.pop("raise")
    advance(s)
    job = start_job(s.db, "mac", "test")
    s.db.finish(job["id"], "mac", job["lease"], "succeeded", "Done")
    s.behavior["result"] = {"ok": True, "channel": "C123", "ts": "1793521000.000099"}
    assert s.delivery.poll(s.job["session"])
    assert s.calls[-1].url.path.endswith("/chat.update")


def test_existing_separate_completion_is_updated_in_place(native):
    s = native
    with s.db.connect() as db:
        db.execute(
            "INSERT INTO slack_completions(job,channel,message_ts,state) "
            "VALUES(%s,'C123','1793521000.000101','delivered')",
            (s.job["id"],),
        )
    job = start_job(s.db, "mac", "test")
    s.db.finish(job["id"], "mac", job["lease"], "succeeded", "Done")
    s.behavior["result"] = {"ok": True, "channel": "C123", "ts": "1793521000.000101"}
    assert s.delivery.step(s.job["session"])
    assert json.loads(s.calls[-1].content)["ts"] == "1793521000.000101"
    assert sum(r.url.path.endswith("/chat.postMessage") for r in s.calls) == 1


def test_lost_processing_ack_does_not_hide_later_completion_transition(native):
    s = native
    with s.db.connect() as db:
        db.execute("UPDATE slack_agent_sessions SET status='active'")
    s.behavior["raise"] = httpx.ReadTimeout("processing may have reached Slack")
    assert s.delivery.sync_session(s.job["session"])
    job = start_job(s.db, "mac", "test")
    s.db.finish(job["id"], "mac", job["lease"], "succeeded", "Done")
    s.behavior.pop("raise")
    advance(s)
    assert s.delivery.step(s.job["session"])
    advance(s, 61)
    assert s.delivery.sync_session(s.job["session"])
    assert status_calls(s)[-1]["status"] == "active"


def test_process_death_after_status_send_is_reconciled_after_restart(native, monkeypatch):
    s = native
    with s.db.connect() as db:
        db.execute("UPDATE slack_agent_sessions SET status='active'")
    post = s.delivery.client.call

    def crash_after_acceptance(*args, **kwargs):
        response = post(*args, **kwargs)
        if args[0].endswith("agents.sessions.setStatus"):
            raise RuntimeError("Coordinator process died before saving acknowledgement")
        return response

    monkeypatch.setattr(s.delivery.client, "call", crash_after_acceptance)
    with pytest.raises(RuntimeError):
        s.delivery.sync_session(s.job["session"])
    monkeypatch.setattr(s.delivery.client, "call", post)
    job = start_job(s.db, "mac", "test")
    s.db.finish(job["id"], "mac", job["lease"], "succeeded", "Done")
    advance(s)
    assert s.delivery.step(s.job["session"])
    advance(s, 61)
    restarted = slack_replies.Delivery(s.db, s.config, s.delivery.client)
    assert restarted.sync_session(s.job["session"])
    assert status_calls(s)[-1]["status"] == "active"


def test_stop_uses_slack_message_order_instead_of_coordinator_clock(native):
    s = native
    with s.db.connect() as db:
        s.db.add_participant(db, s.job["session"], "slack:T123:U123")
        db.execute("UPDATE jobs SET created=%s", (time.time() + 1000,))
        db.execute(
            "INSERT INTO slack_inputs(job,message_ts) VALUES(%s,'1793521000.000001')",
            (s.job["id"],),
        )
    ingest(s, stop_event(s))
    assert s.db.snapshot()["jobs"][0]["state"] == "cancelled"


def test_late_pre_stop_mention_is_cancelled_but_post_stop_followup_runs(native):
    s = native
    with s.db.connect() as db:
        s.db.add_participant(db, s.job["session"], "slack:T123:U123")
    event = stop_event(s)
    ingest(s, event)
    stopped_at = Decimal(event["event"]["event_ts"])
    ingest(
        s,
        slack_tests.payload(
            "EvLate", thread_ts="1793521000.000001", ts=str(stopped_at - Decimal("0.000001"))
        ),
    )
    ingest(
        s,
        slack_tests.payload(
            "EvAfter", thread_ts="1793521000.000001", ts=str(stopped_at + Decimal("0.000001"))
        ),
    )
    with s.db.read() as db:
        states = {
            row["request_key"]: row["state"]
            for row in db.execute("SELECT request_key,state FROM jobs")
        }
    assert states["slack:T123:A123:EvLate"] == "cancelled"
    assert states["slack:T123:A123:EvAfter"] == "queued"
    ingest(s, event)
    with s.db.read() as db:
        assert (
            db.execute(
                "SELECT state FROM jobs WHERE request_key='slack:T123:A123:EvAfter'"
            ).fetchone()["state"]
            == "queued"
        )


def test_native_backlog_cannot_starve_final_cards(native, monkeypatch):
    s = native
    job = start_job(s.db, "mac", "test")
    s.db.finish(job["id"], "mac", job["lease"], "succeeded", "Done")
    # A due native status on every poll must still leave turns for message delivery.
    monkeypatch.setattr(s.delivery, "sync_session", lambda session=None: True)
    assert s.delivery.poll(s.job["session"])
    advance(s)
    assert s.delivery.poll(s.job["session"])
    assert s.calls[-1].url.path.endswith("chat.update")


def test_repeated_native_rate_limits_do_not_block_final_card(native):
    s = native
    s.behavior.update(status=429, headers={"Retry-After": "60"})
    assert s.delivery.sync_session(s.job["session"])
    advance(s, 60)
    assert s.delivery.sync_session(s.job["session"])  # Another native-only rate limit.
    job = start_job(s.db, "mac", "test")
    s.db.finish(job["id"], "mac", job["lease"], "succeeded", "Done")
    s.behavior.update(
        status=200,
        result={"ok": True, "channel": "C123", "ts": "1793521000.000099"},
        headers={},
    )
    assert s.delivery.step(s.job["session"])
    assert s.calls[-1].url.path.endswith("chat.update")


def test_native_notification_targets_only_its_session(native):
    s = native
    assert s.delivery.sync_session(s.job["session"])
    advance(s)
    other = s.db.submit(
        "Other",
        "requester",
        "slack:T123:C123:1793526000.000001",
        "Other",
        "agent",
        "slack:T123:A123:NativeArrival",
    )
    with s.db.connect() as db:
        db.execute("INSERT INTO slack_agent_sessions(session) VALUES(%s)", (other["session"],))
        db.execute("UPDATE sessions SET state='closed' WHERE id=%s", (s.job["session"],))
    assert s.delivery.sync_session(s.job["session"])
    assert status_calls(s)[-1]["status"] == "closed"
    assert status_calls(s)[-1]["thread_ts"] != "1793526000.000001"


def test_native_identity_conflict_is_persisted_before_failure(native):
    s = native
    s.delivery.client.verified = None
    s.behavior["identity"] = {"ok": True, "team_id": "OTHER", "user_id": "U999"}
    s.delivery = slack_replies.Delivery(s.db, s.config, s.delivery.client)
    with pytest.raises(slack_api.IdentityConflict):
        s.delivery.sync_session(s.job["session"])
    with s.db.read() as db:
        row = db.execute("SELECT * FROM slack_agent_sessions").fetchone()
    assert not row["lease"] and not row["deadline"]
    assert row["error"] == "Slack bot identity does not match its configured installation"
    assert not status_calls(s)


@pytest.mark.parametrize(
    "grant,linked_participant,allowed",
    [("read", True, False), ("deny", True, False), ("write", False, True), (None, True, True)],
)
def test_native_stop_respects_linked_identity_and_explicit_grants(
    native, grant, linked_participant, allowed
):
    s = native
    with s.db.connect() as connection:
        connection.execute(
            "INSERT INTO identity_bindings(alias,email) VALUES(%s,%s)",
            ("slack:T123:U456", "person@example.com"),
        )
        if linked_participant:
            connection.execute(
                "INSERT INTO identity_bindings(alias,email) VALUES(%s,%s)",
                ("slack:T123:U123", "person@example.com"),
            )
            s.db.add_participant(connection, s.job["session"], "slack:T123:U123")
        if grant:
            connection.execute(
                "INSERT INTO session_grants(session,email,access) VALUES(%s,%s,%s)",
                (s.job["session"], "person@example.com", grant),
            )
    if allowed:
        ingest(s, stop_event(s, user="U456"))
    else:
        with pytest.raises(provider.ForbiddenRequest):
            ingest(s, stop_event(s, user="U456"))
    assert s.db.snapshot()["jobs"][0]["state"] == ("cancelled" if allowed else "queued")


def test_native_confirmation_uses_agent_status_instead_of_aggregate_status(native):
    s = native
    s.behavior["result"] = {"ok": True, "agent_status": "processing", "status": "suspended"}
    assert s.delivery.sync_session(s.job["session"])
    with s.db.read() as connection:
        row = connection.execute("SELECT status,error FROM slack_agent_sessions").fetchone()
    assert row["status"] == "processing" and not row["error"]


def test_native_confirmation_contradiction_is_persisted_and_raised(native):
    s = native
    s.behavior["result"] = {"ok": True, "agent_status": "active", "status": "processing"}
    with pytest.raises(failures.InvariantViolation, match="agent status mismatch"):
        s.delivery.sync_session(s.job["session"])
    with s.db.read() as connection:
        row = connection.execute("SELECT * FROM slack_agent_sessions").fetchone()
    assert not row["lease"] and not row["status"]
    assert "requested processing, received active" in row["error"]


@pytest.mark.parametrize("acknowledged", [None, True, "unknown"])
def test_malformed_native_confirmation_remains_pending_and_recovers(native, acknowledged):
    s = native
    s.behavior["result"] = {"ok": True, "agent_status": acknowledged}
    assert s.delivery.sync_session(s.job["session"])
    with s.db.read() as connection:
        assert connection.execute("SELECT error FROM slack_agent_sessions").fetchone()["error"]
    s.behavior["result"] = {"ok": True, "agent_status": "processing"}
    advance(s, 61)
    assert s.delivery.sync_session(s.job["session"])
    with s.db.read() as connection:
        assert (
            connection.execute("SELECT status FROM slack_agent_sessions").fetchone()["status"]
            == "processing"
        )


@pytest.mark.parametrize("contradiction", ["identity", "status"])
@pytest.mark.parametrize("next_outcome", ["success", "outage"])
def test_native_contradiction_evidence_survives_restart_and_subsequent_outcomes(
    native, contradiction, next_outcome
):
    s = native
    if contradiction == "identity":
        s.delivery.client.verified = None
        s.behavior["identity"] = {"ok": True, "team_id": "T999", "user_id": "U999"}
        expected = "Slack bot identity does not match its configured installation"
        error_type = slack_api.IdentityConflict
    else:
        s.behavior["result"] = {"ok": True, "agent_status": "active"}
        expected = "Slack agent status mismatch"
        error_type = failures.InvariantViolation
    first = slack_replies.Delivery(s.db, s.config, s.delivery.client)
    with pytest.raises(error_type):
        first.sync_session(s.job["session"])
    s.behavior.pop("identity", None)
    s.behavior["result"] = {"ok": True, "agent_status": "processing"}
    if next_outcome == "outage":
        s.behavior["raise"] = httpx.ConnectError("temporarily unavailable")
    advance(s, 3)
    restarted = slack_replies.Delivery(s.db, s.config, s.delivery.client)
    assert restarted.sync_session(s.job["session"])
    assert any(expected in event["message"] for event in s.db.snapshot()["events"])


@pytest.mark.parametrize(
    "outcome, expected", [("completed", "active"), ("needs_input", "suspended")]
)
def test_missing_final_card_is_recreated_before_native_completion(native, outcome, expected):
    s = native
    assert s.delivery.sync_session(s.job["session"])
    job = start_job(s.db, "mac", "test")
    s.db.finish(
        job["id"],
        "mac",
        job["lease"],
        "succeeded",
        "Done",
        summary="Task update",
        summary_outcome=outcome,
    )
    s.behavior["result"] = {"ok": False, "error": "message_not_found"}
    advance(s)
    assert s.delivery.step(s.job["session"])
    assert s.delivery.sync_session(s.job["session"]) is not True
    s.behavior["result"] = {"ok": True, "channel": "C123", "ts": "1793521000.000100"}
    advance(s, 2)
    assert s.delivery.step(s.job["session"])
    assert s.calls[-1].url.path.endswith("chat.postMessage")
    assert s.delivery.sync_session(s.job["session"])
    assert status_calls(s)[-1]["status"] == expected
