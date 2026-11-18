"""Durable Slack delivery uses real store transactions and mocked external HTTP only."""

import concurrent.futures
import dataclasses
import json
import threading
from types import SimpleNamespace

import httpx
import pytest
from job_support import add_finished_history, start_job
from postgres_observer import database_work, result_rows
from slack_sdk_support import Web

from mobile_dev import (
    failures,
    provider_work,
    replies,
    repository_config,
    session_lifecycle,
    slack_api,
    slack_replies,
    store,
)


@pytest.fixture
def setup(tmp_path, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(slack_replies, "time", SimpleNamespace(time=lambda: clock[0]))
    token = tmp_path / "token"
    token.write_text("xoxb-test-token")
    config = slack_replies.Config(token, "T123", "A123", "U999", "https://mobile.example")
    db = store.Store()
    job = db.submit(
        "secret task title",
        "requester",
        "slack:T123:C123:1793521000.000001",
        "secret user prompt",
        "agent",
        "slack:T123:A123:Ev123",
    )
    calls = []
    behavior = {"status": 200, "result": {"ok": True, "channel": "C123", "ts": "1793521000.000099"}}

    def handle(request):
        calls.append(request)
        if request.url.path.endswith("auth.test"):
            if behavior.get("identity_hook"):
                behavior["identity_hook"]()
            return httpx.Response(
                200,
                json=behavior.get("identity", {"ok": True, "team_id": "T123", "user_id": "U999"}),
            )
        payload = json.loads(request.content)
        if request.url.path.endswith("chat.update"):
            assert set(payload) == {"channel", "text", "blocks", "ts"}
        else:
            assert set(payload) == {
                "channel",
                "text",
                "blocks",
                "thread_ts",
                "mrkdwn",
                "unfurl_links",
                "unfurl_media",
            }
        assert payload["blocks"][0]["text"]["type"] == "plain_text"
        if behavior.get("send_hook"):
            behavior.pop("send_hook")()
        if behavior.get("raise"):
            raise behavior["raise"]
        result = behavior["responses"].pop(0) if behavior.get("responses") else behavior["result"]
        return httpx.Response(behavior["status"], json=result, headers=behavior.get("headers", {}))

    client = httpx.Client(transport=httpx.MockTransport(handle))
    yield SimpleNamespace(
        db=db,
        job=job,
        config=config,
        calls=calls,
        behavior=behavior,
        clock=clock,
        client=client,
        delivery=slack_replies.Delivery(db, config, slack_api.Client(config, web=Web(client))),
    )
    client.close()


def advance(s, seconds=3):
    s.clock[0] += seconds


def test_expiry_during_authentication_prevents_the_claimed_send(setup):
    s = setup

    def expire():
        with s.db.connect() as db:
            db.execute("UPDATE session_lifecycle SET touched=0")
        session_lifecycle.expiry_candidates(s.db, "mac")

    s.behavior["identity_hook"] = expire
    assert s.delivery.step(s.job["session"])
    assert [request.url.path for request in s.calls] == ["/api/auth.test"]
    assert s.db.snapshot()["sessions"][0]["state"] == "expired"
    s.behavior.pop("identity_hook")
    advance(s)
    newer = s.db.submit(
        "New task",
        "requester",
        "slack:T123:C123:1793521000.000002",
        "work",
        "agent",
        "slack:T123:A123:Ev124",
    )
    assert s.delivery.step(newer["session"])


@pytest.mark.parametrize("failed_send", [False, True])
def test_cleanup_during_provider_send_does_not_stop_other_session_delivery(setup, failed_send):
    s = setup

    def clean():
        with s.db.connect() as db:
            db.execute(
                "UPDATE session_lifecycle SET touched=0 WHERE session=%s", (s.job["session"],)
            )
        session_lifecycle.expiry_candidates(s.db, "mac")

    s.behavior["send_hook"] = clean
    if failed_send:
        s.behavior["raise"] = httpx.ReadTimeout("Provider response lost")
    assert s.delivery.step(s.job["session"])
    assert slack_replies.status(s.db) == []
    assert s.db.snapshot()["sessions"][0]["state"] == "expired"
    s.behavior.pop("raise", None)
    other = s.db.submit(
        "New session",
        "owner",
        "slack:T123:C123:1793521000.000002",
        "Task",
        "agent",
        "slack:T123:A123:EvAfterCleanup",
    )
    assert s.delivery.step(other["session"])
    assert slack_replies.status(s.db)[0]["state"] == "delivered"
    assert s.calls[-1].url.path == "/api/chat.postMessage"


@pytest.mark.parametrize("repository", ["example/mobile-app", "example-team/mobile.app"])
def test_thread_reply_updates_reuses_confirmed_message_and_sanitizes_content(
    setup, monkeypatch, repository
):
    s = setup
    config = dataclasses.replace(repository_config.load(), repository=repository)
    monkeypatch.setattr(repository_config, "load", lambda: config)
    s.delivery.repository = config
    assert s.delivery.step(s.job["session"])
    sent = json.loads(s.calls[-1].content)
    assert s.calls[-1].url.path.endswith("chat.postMessage")
    assert sent["thread_ts"] == "1793521000.000001"
    assert "secret" not in sent["text"] and "lease" not in sent["text"]
    assert sent["text"].startswith("Finding an available Mac to pick your task.")
    assert sent["blocks"][1]["type"] == "context"
    assert sent["blocks"][1]["elements"][0]["type"] == "mrkdwn"
    assert (
        f"<{s.config.public_url}/#session={s.job['session']}|View session>"
        in sent["blocks"][1]["elements"][0]["text"]
    )
    assert sent["mrkdwn"] is False and sent["unfurl_links"] is False
    advance(s)
    assert not s.delivery.step(s.job["session"])
    claimed = start_job(s.db, "mac", "test")
    with s.db.connect() as connection:
        s.db.add_event(
            connection,
            s.job["session"],
            f"secret token sk-ant-test https://github.com/{repository}/pull/123; "
            "https://github.com/other/repo/pull/456; https://evil.test",
            s.job["id"],
        )
    assert s.delivery.step(s.job["session"])
    sent = json.loads(s.calls[-1].content)
    assert s.calls[-1].url.path.endswith("chat.update") and sent["ts"] == "1793521000.000099"
    assert sent["text"].startswith("Working on your task...")
    assert "sk-ant" not in json.dumps(sent) and "evil" not in json.dumps(sent)
    assert sent["blocks"][1]["type"] == "context"
    assert "live simulator" not in sent["blocks"][1]["elements"][0]["text"]
    advance(s)
    with s.db.connect() as connection:
        connection.execute(
            "UPDATE session_lifecycle SET pr_url=%s WHERE session=%s",
            (config.pull_url_prefix + "123", s.job["session"]),
        )
    response = "Long agent report <!channel> with internal metadata"
    s.db.finish(
        claimed["id"],
        "mac",
        claimed["lease"],
        "succeeded",
        response,
        summary="Fixed the requested behavior.",
        summary_outcome="completed",
    )
    restarted = slack_replies.Delivery(store.Store(), s.config, s.delivery.client)
    assert restarted.step(s.job["session"])  # Completion replaces the original status card.
    sent = json.loads(s.calls[-1].content)
    assert s.calls[-1].url.path.endswith("chat.update")
    assert sent["blocks"][0]["text"]["text"] == "✅ Completed"
    assert sent["blocks"][1] == {"type": "markdown", "text": response}
    assert sent["ts"] == "1793521000.000099"
    assert response in sent["blocks"][1]["text"]
    assert [button["text"]["text"] for button in sent["blocks"][2]["elements"]] == [
        "View PR",
    ]
    assert sent["blocks"][2]["elements"][0]["url"] == config.pull_url_prefix + "123"
    assert sent["blocks"][2]["elements"][0]["style"] == "primary"
    assert len(sent["blocks"]) == 4
    assert sent["blocks"][-1]["type"] == "context"
    assert "Google" not in json.dumps(sent)
    advance(s)
    assert not restarted.step(s.job["session"])
    assert sum(r.url.path.endswith("chat.postMessage") for r in s.calls) == 1


@pytest.mark.parametrize(
    "state,outcome,heading",
    [
        ("succeeded", "completed", "Completed."),
        ("succeeded", "needs_input", "Needs your input."),
        ("succeeded", "incomplete", "Work incomplete."),
        ("succeeded", "", "Task finished."),
        ("failed", "incomplete", "Your task failed."),
        ("cancelled", "", "Your task was stopped."),
    ],
)
def test_terminal_outcome_replaces_status_card(setup, state, outcome, heading):
    s = setup
    assert s.delivery.step(s.job["session"])
    job = start_job(s.db, "mac", "test")
    s.db.finish(
        job["id"],
        "mac",
        job["lease"],
        state,
        "Internal report",
        summary="A short task update.",
        summary_outcome=outcome,
    )
    advance(s)
    assert s.delivery.step(s.job["session"])
    assert s.calls[-1].url.path.endswith("chat.update")
    completion = json.loads(s.calls[-1].content)
    assert "Stop task" not in json.dumps(completion)
    assert completion["blocks"][0]["type"] == "header"
    assert completion["blocks"][0]["text"]["text"].endswith(heading.rstrip("."))
    if state != "cancelled":
        assert completion["blocks"][1]["type"] == "markdown"
        assert completion["blocks"][1]["text"] == (
            "Internal report" if state == "succeeded" else "A short task update."
        )
    advance(s)
    assert not s.delivery.step(s.job["session"])


@pytest.mark.parametrize("state", ["failed", "cancelled"])
def test_failure_messages_never_publish_raw_result_output(setup, state):
    s = setup
    job = start_job(s.db, "mac", "test")
    response = (
        "<!channel> raw output https://github.com/example/mobile-app/pull/123 " + "😀" * 15000
    )
    s.db.finish(job["id"], "mac", job["lease"], state, response)
    assert s.delivery.step(s.job["session"])
    advance(s)
    assert not s.delivery.step(s.job["session"])
    sent = json.loads(s.calls[-1].content)
    assert s.calls[-1].url.path.endswith("chat.postMessage")
    assert sum(r.url.path.endswith("chat.postMessage") for r in s.calls) == 1
    assert response not in json.dumps(sent) and "<!channel>" not in sent["text"]
    assert not any(block["type"] == "actions" for block in sent["blocks"])
    assert "|View session>" in sent["blocks"][-1]["elements"][0]["text"]


def test_concurrent_dispatchers_claim_one_delivery(setup):
    s = setup

    def claim(_):
        return slack_replies.Delivery(store.Store(), s.config, s.delivery.client).claim(
            s.job["session"]
        )

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        claimed = [item for item in pool.map(claim, range(16)) if isinstance(item, dict)]
    assert len(claimed) == 1
    assert "lease" not in slack_replies.status(s.db)[0]
    advance(s, 61)
    recovered = s.delivery.claim(s.job["session"])
    assert isinstance(recovered, dict) and recovered["lease"] != claimed[0]["lease"]
    assert not s.delivery.finish(claimed[0], "delivered", timestamp="1793521000.000099")
    assert s.delivery.finish(recovered, "ready")
    assert s.delivery.step(s.job["session"])
    assert s.calls[-1].url.path.endswith("chat.postMessage")


@pytest.mark.parametrize("envelope", [False, True])
def test_rate_limit_is_shared_across_channels_and_survives_restart(setup, envelope):
    s = setup
    s.behavior.update(
        status=200 if envelope else 429,
        result={"ok": False, "error": "ratelimited"},
        headers={"Retry-After": "30"},
    )
    assert s.delivery.step(s.job["session"])
    other = s.db.submit(
        "other",
        "owner",
        "slack:T123:C456:1793521001.000001",
        "other",
        "agent",
        "slack:T123:A123:Ev456",
    )
    advance(s, 3)
    restarted = slack_replies.Delivery(store.Store(), s.config, s.delivery.client)
    s.behavior.update(status=200, result={"ok": True, "channel": "C456", "ts": "1793521001.000099"})
    before = len(s.calls)
    deferred = restarted.step(other["session"])
    assert isinstance(deferred, provider_work.Deferred) and deferred.until > s.clock[0]
    assert len(s.calls) == before
    advance(s, 28)
    assert restarted.step(other["session"])
    assert json.loads(s.calls[-1].content)["channel"] == "C456"


def test_runner_delivers_new_sessions_without_artificial_cooldowns(setup, monkeypatch):
    s = setup
    monkeypatch.setattr(provider_work, "time", SimpleNamespace(time=lambda: s.clock[0]))

    def send(request):
        if request.url.path.endswith("agents.sessions.setStatus"):
            return httpx.Response(200, json={"ok": True})
        return s.client.send(request)

    client = httpx.Client(transport=httpx.MockTransport(send))
    delivery = slack_replies.Delivery(s.db, s.config, slack_api.Client(s.config, web=Web(client)))
    runner = replies.Replies([replies.Adapter("slack", delivery.poll)], s.db)
    try:
        with s.db.connect() as connection:
            connection.execute(
                "INSERT INTO slack_inputs(job,message_ts) VALUES(%s,%s)",
                (s.job["id"], "1793521000.000001"),
            )
        assert runner.deliver_one("slack")
        second = s.db.submit(
            "Other",
            "owner",
            "slack:T123:C123:1793521000.000002",
            "Task",
            "agent",
            "slack:T123:A123:EvOther",
        )
        with s.db.connect() as connection:
            connection.execute(
                "INSERT INTO slack_inputs(job,message_ts) VALUES(%s,%s)",
                (second["id"], "1793521000.000002"),
            )
        assert runner.deliver_one("slack")
        assert sum(call.url.path.endswith("chat.postMessage") for call in s.calls) == 2
        advance(s, 3)
        while runner.deliver_one("slack"):
            pass
        posts = [call for call in s.calls if call.url.path.endswith("chat.postMessage")]
        assert len(posts) == 2
        assert json.loads(posts[-1].content)["thread_ts"] == "1793521000.000002"
    finally:
        runner.close()


def test_completion_waits_for_an_inflight_status_edit_on_the_same_message(setup, monkeypatch):
    s = setup
    assert s.delivery.step(s.job["session"])
    advance(s, 3)
    job = start_job(s.db, "mac", "test")
    entered, release = threading.Event(), threading.Event()
    original_request = s.client.request

    def blocked(method, url, **kwargs):
        if url.endswith("chat.update") and not entered.is_set():
            entered.set()
            assert release.wait(10)
        return original_request(method, url, **kwargs)

    monkeypatch.setattr(s.client, "request", blocked)
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(s.delivery.step, job["session"])
        try:
            assert entered.wait(5)
            s.db.finish(
                job["id"],
                "mac",
                job["lease"],
                "succeeded",
                "Finished coding",
                summary="Final report after coding",
                summary_outcome="completed",
            )
            advance(s, 3)
            restarted = slack_replies.Delivery(s.db, s.config, s.delivery.client)
            deferred = restarted.step(job["session"])
            assert isinstance(deferred, provider_work.Deferred) and deferred.until > s.clock[0]
            assert not any(call.url.path.endswith("chat.update") for call in s.calls)
        finally:
            release.set()
        assert pending.result(5)
    advance(s, 3)
    assert restarted.step(job["session"])
    edits = [call for call in s.calls if call.url.path.endswith("chat.update")]
    assert len(edits) == 2
    assert "Finished coding" in json.loads(edits[-1].content)["text"]


def test_confirmed_wrong_identity_fails_before_sending(setup):
    s = setup
    s.behavior["identity"] = {"ok": True, "team_id": "OTHER", "user_id": "U999"}
    with pytest.raises(failures.InvariantViolation, match="identity does not match"):
        s.delivery.step(s.job["session"])
    assert len(s.calls) == 1 and s.calls[0].url.path.endswith("auth.test")
    assert slack_replies.status(s.db)[0]["state"] == "ready"
    assert "identity does not match" in slack_replies.status(s.db)[0]["error"]


def test_confirmed_update_retries_temporary_outage(setup):
    s = setup
    assert s.delivery.step(s.job["session"])
    advance(s)
    s.db.set_session_state(s.job["session"], "closed")
    s.behavior["raise"] = httpx.ReadTimeout("lost update response")
    assert s.delivery.step(s.job["session"])
    assert (
        next(r for r in slack_replies.status(s.db) if r["phase"] == "completion")["state"]
        == "ready"
    )
    advance(s, 31)
    s.behavior.pop("raise")
    assert s.delivery.step(s.job["session"])
    assert s.calls[-1].url.path.endswith("chat.update")


def test_other_apps_never_send(setup):
    s = setup
    config = dataclasses.replace(s.config, app="A000")
    assert slack_replies.Delivery(s.db, config, s.delivery.client).claim(s.job["session"]) is None
    assert s.calls == []


def test_token_file_rotation_reverifies_bot_and_accepts_rotating_bot_tokens(setup):
    s = setup
    assert s.delivery.step(s.job["session"])
    s.config.token_path.write_text("xoxe.xoxb-rotated-bot-token")
    advance(s)
    s.db.set_session_state(s.job["session"], "closed")
    assert s.delivery.step(s.job["session"])
    assert sum(r.url.path.endswith("auth.test") for r in s.calls) == 2
    assert s.calls[-1].headers["authorization"] == "Bearer xoxe.xoxb-rotated-bot-token"


@pytest.mark.parametrize(
    "state, status",
    [
        ("queued", "Finding an available Mac to pick your task. Will update when started"),
        ("running", "Working on your task..."),
        ("succeeded", "Task finished. View the session for details."),
        ("failed", "Your task failed. View the session for details."),
        ("cancelled", "Your task was stopped."),
        ("cancelling", "Stopping your task…"),
        ("interrupted", "Your task was interrupted and needs recovery."),
    ],
)
def test_status_controls_and_no_premature_result_links(setup, state, status):
    s = setup
    if state in ("running", "cancelling", "interrupted"):
        assert start_job(s.db, "mac", "test")["id"] == s.job["id"]
    with s.db.connect() as connection:
        connection.execute("UPDATE jobs SET state=%s WHERE id=%s", (state, s.job["id"]))
    item = s.delivery.claim(s.job["session"])
    assert item["text"].split("\n", 1)[0] == status
    buttons = [
        button
        for block in item["blocks"]
        if block["type"] == "actions"
        for button in block["elements"]
    ]
    assert buttons == []
    assert item["blocks"][-1]["type"] == "context"


@pytest.mark.parametrize("outcome", ["completed", "needs_input", "incomplete"])
@pytest.mark.parametrize("recorded", [True, False])
def test_completion_recording_is_job_specific_and_uncertain_update_is_retried(
    setup, recorded, outcome
):
    s = setup
    assert s.delivery.step(s.job["session"])
    job = start_job(s.db, "mac", "test")
    if recorded:
        with s.db.connect() as connection:
            connection.execute(
                "INSERT INTO proofs(id,session,job,name,sha256,size,created,url,state) VALUES(%s,%s,%s,'after.mp4',%s,50,1,%s,'uploaded')",
                (
                    "a" * 32,
                    job["session"],
                    job["id"],
                    "b" * 64,
                    "https://mobile.example/recordings/" + "a" * 32,
                ),
            )
    s.db.finish(
        job["id"],
        "mac",
        job["lease"],
        "succeeded",
        "Done",
        summary="Done",
        summary_outcome=outcome,
    )
    advance(s)
    s.behavior["raise"] = httpx.ReadTimeout("lost completion update response")
    assert s.delivery.step(s.job["session"])
    sent = json.loads(s.calls[-1].content)
    assert ("View recording" in json.dumps(sent)) == recorded
    assert s.calls[-1].url.path.endswith("chat.update")
    completions = [r for r in slack_replies.status(s.db) if r["phase"] == "completion"]
    assert completions[0]["state"] == "ready"
    advance(s, 100)
    s.behavior.pop("raise")
    assert s.delivery.step(s.job["session"])
    assert s.calls[-1].url.path.endswith("chat.update")
    assert json.loads(s.calls[-1].content)["ts"] == "1793521000.000099"


@pytest.mark.parametrize(
    "url, expected",
    [
        ("https://github.com/example/mobile-app/pull/123", True),
        ("https://github.com/other/repo/pull/123", False),
        ("https://github.com/example/mobile-app/pull/123?bad=1", False),
    ],
)
def test_failed_completion_shows_only_confirmed_repository_pr_links(setup, url, expected):
    s = setup
    assert s.delivery.step(s.job["session"])
    advance(s)
    job = start_job(s.db, "mac", "test")
    with s.db.connect() as connection:
        session_lifecycle.touch(connection, job["session"])
        connection.execute(
            "UPDATE session_lifecycle SET pr_url=%s WHERE session=%s", (url, job["session"])
        )
    s.db.finish(job["id"], "mac", job["lease"], "failed", "PR result collection unavailable")
    assert s.delivery.step(s.job["session"])
    advance(s)
    assert not s.delivery.step(s.job["session"])
    sent = json.loads(s.calls[-1].content)
    assert ("View PR" in json.dumps(sent)) == expected


def test_queued_cancellation_before_first_delivery_posts_only_completion(setup):
    s = setup
    s.db.cancel(s.job["id"])
    assert s.delivery.step(s.job["session"])
    assert s.calls[-1].url.path.endswith("chat.postMessage")
    assert "View session" in json.loads(s.calls[-1].content)["text"]
    advance(s)
    assert not s.delivery.step(s.job["session"])


@pytest.mark.parametrize("current_preview", [False, True])
def test_linked_footer_only_advertises_a_confirmed_current_preview(setup, current_preview):
    s = setup
    job = start_job(s.db, "mac", "test")
    s.db.finish(job["id"], "mac", job["lease"], "succeeded", "Done")
    with s.db.connect() as connection:
        connection.execute(
            "UPDATE session_lifecycle SET build=%s WHERE session=%s",
            (json.dumps({"job_id": job["id"] if current_preview else "a" * 32}), job["session"]),
        )
    assert s.delivery.step(s.job["session"])
    sent = json.loads(s.calls[-1].content)
    footer = sent["blocks"][-1]
    assert footer["type"] == "context"
    assert footer["elements"][0]["type"] == "mrkdwn"
    assert "|View session>" in footer["elements"][0]["text"]
    assert ("Try the installed changes" in footer["elements"][0]["text"]) == current_preview
    assert "Google" not in json.dumps(sent)
    assert not any(block["type"] == "actions" for block in sent["blocks"])
    assert len([r for r in s.calls if r.url.path.endswith("chat.postMessage")]) == 1


def test_notification_targets_an_older_changed_job_without_history_sweeps(setup, monkeypatch):
    s = setup
    assert s.delivery.step(s.job["session"])
    first = start_job(s.db, "mac", "test")
    advance(s)
    with database_work(monkeypatch) as small:
        assert s.delivery.step(s.job["session"]) is True
    s.db.finish(first["id"], "mac", first["lease"], "succeeded", "Done")
    target = s.db.submit(
        "Target",
        "requester",
        "slack:T123:C123:1793521000.000002",
        "Task",
        "agent",
        "slack:T123:A123:OlderTarget",
    )
    s.behavior["result"] = {"ok": True, "channel": "C123", "ts": "1793521000.000100"}
    advance(s)
    assert s.delivery.step(target["session"]) is True
    add_finished_history(s.db, 5000)
    job = start_job(s.db, "mac", "test", max_active_sessions=2)
    assert job["id"] == target["id"]
    advance(s)
    with result_rows(monkeypatch) as reads, database_work(monkeypatch) as large:
        assert s.delivery.step(target["session"]) is True
    assert reads.count < 128, "Delivery read unrelated session history"
    assert large.rows <= small.rows + 64, large.queries
    assert large.blocks <= small.blocks + 64, "Delivery read unrelated storage blocks"
    assert s.calls[-1].url.path.endswith("chat.update")
    assert "Working" in json.loads(s.calls[-1].content)["text"]
    assert len([r for r in s.calls if r.url.path.endswith("chat.postMessage")]) == 2


@pytest.mark.parametrize(
    "failure",
    ["missing", "malformed", "rejected", "empty_identity", "missing_identity"],
)
def test_unavailable_credentials_keep_unsent_card_ready_and_recover_after_fix(setup, failure):
    s = setup
    token = s.config.token_path
    original = token.read_text()
    if failure == "missing":
        token.unlink()
    elif failure == "malformed":
        token.write_text("invalid token")
    elif failure == "rejected":
        s.behavior["identity"] = {"ok": False, "error": "invalid_auth"}
    else:
        identity = {"ok": True, "team_id": "T123", "user_id": "U999"}
        if failure == "missing_identity":
            identity.pop("user_id")
        else:
            identity["user_id"] = "" if failure == "empty_identity" else "bad:value"
        s.behavior["identity"] = identity
    assert s.delivery.step(s.job["session"])
    row = slack_replies.status(s.db)[0]
    assert row["state"] == "ready" and row["error"]
    assert not any(request.url.path.endswith("chat.postMessage") for request in s.calls)
    token.write_text(original)
    s.behavior.pop("identity", None)
    advance(s, 61)
    assert s.delivery.step(s.job["session"])
    assert slack_replies.status(s.db)[0]["state"] == "delivered"
    assert sum(request.url.path.endswith("chat.postMessage") for request in s.calls) == 1


@pytest.mark.parametrize(
    "error",
    [
        "invalid_auth",
        "not_authed",
        "token_revoked",
        "token_expired",
        "missing_scope",
        "not_in_channel",
        "no_permission",
        "account_inactive",
        "not_authorized",
        "team_access_not_granted",
        "access_denied",
        "ekm_access_denied",
        "not_allowed_token_type",
        "future_provider_access_error",
    ],
)
@pytest.mark.parametrize("updating", [False, True])
def test_cached_identity_credential_rejection_recovers_after_repair(setup, error, updating):
    s = setup
    if updating:
        assert s.delivery.step(s.job["session"])
        start_job(s.db, "mac", "test")
        advance(s)
    else:
        s.delivery.client.identity()
    before = sum(r.url.path.endswith("auth.test") for r in s.calls)
    s.behavior["result"] = {"ok": False, "error": error}
    assert s.delivery.step(s.job["session"])
    row = slack_replies.status(s.db)[0]
    assert row["state"] == "ready" and error in row["error"]
    s.behavior["result"] = {"ok": True, "channel": "C123", "ts": "1793521000.000099"}
    advance(s, 61)
    assert s.delivery.step(s.job["session"])
    assert slack_replies.status(s.db)[0]["state"] == "delivered"
    assert sum(r.url.path.endswith("auth.test") for r in s.calls) == before + 1
    mutation = "chat.update" if updating else "chat.postMessage"
    assert sum(r.url.path.endswith(mutation) for r in s.calls) == 2


@pytest.mark.parametrize("updating", [False, True])
@pytest.mark.parametrize("error", ["ratelimited", "rate_limited"])
def test_rate_limit_envelope_preserves_card_and_recovers(setup, updating, error):
    s = setup
    phase = "completion" if updating else "status"
    if updating:
        assert s.delivery.step(s.job["session"])
        job = start_job(s.db, "mac", "test")
        s.db.finish(job["id"], "mac", job["lease"], "succeeded", "Done")
        advance(s)
    s.behavior.update(
        status=200, result={"ok": False, "error": error}, headers={"Retry-After": "17"}
    )
    assert s.delivery.step(s.job["session"])
    row = next(row for row in slack_replies.status(s.db) if row["phase"] == phase)
    assert row["state"] == "ready" and row["error"] == "Slack rate limited"
    deferred = s.delivery.step(s.job["session"])
    assert isinstance(deferred, provider_work.Deferred) and deferred.until > s.clock[0]
    advance(s, 18)
    s.behavior.update(result={"ok": True, "channel": "C123", "ts": "1793521000.000099"}, headers={})
    assert s.delivery.step(s.job["session"])
    assert (
        next(row for row in slack_replies.status(s.db) if row["phase"] == phase)["state"]
        == "delivered"
    )


@pytest.mark.parametrize("updating", [False, True])
def test_confirmed_wrong_destination_fails_and_preserves_evidence(setup, updating):
    s = setup
    phase = "completion" if updating else "status"
    if updating:
        assert s.delivery.step(s.job["session"])
        job = start_job(s.db, "mac", "test")
        s.db.finish(job["id"], "mac", job["lease"], "succeeded", "Done")
        advance(s)
    s.behavior["result"] = {"ok": True, "channel": "C999", "ts": "1793521000.000123"}
    with pytest.raises(failures.InvariantViolation, match="different delivery channel"):
        s.delivery.step(s.job["session"])
    row = next(row for row in slack_replies.status(s.db) if row["phase"] == phase)
    assert row["state"] == "ready" and "different delivery channel" in row["error"]
    assert row["message_ts"] == ("1793521000.000099" if updating else "")


def test_update_acknowledging_another_message_fails_without_changing_target(setup):
    s = setup
    assert s.delivery.step(s.job["session"])
    job = start_job(s.db, "mac", "test")
    s.db.finish(job["id"], "mac", job["lease"], "succeeded", "Done")
    advance(s)
    s.behavior["result"] = {"ok": True, "channel": "C123", "ts": "1793521000.000123"}
    with pytest.raises(failures.InvariantViolation, match="different delivery message"):
        s.delivery.step(s.job["session"])
    row = next(row for row in slack_replies.status(s.db) if row["phase"] == "completion")
    assert row["state"] == "ready" and "different delivery message" in row["error"]
    assert row["message_ts"] == "1793521000.000099"


@pytest.mark.parametrize("status", [401, 403])
def test_http_credential_rejection_recovers_after_permission_repair(setup, status):
    s = setup
    s.delivery.client.identity()
    s.behavior["status"] = status
    assert s.delivery.step(s.job["session"])
    row = slack_replies.status(s.db)[0]
    assert row["state"] == "ready" and row["error"]
    s.behavior["status"] = 200
    advance(s, 61)
    assert s.delivery.step(s.job["session"])
    assert slack_replies.status(s.db)[0]["state"] == "delivered"
    assert sum(r.url.path.endswith("auth.test") for r in s.calls) == 2


def test_channel_permission_denial_does_not_pause_unrelated_channel(setup):
    s = setup
    other = s.db.submit(
        "Other channel",
        "owner",
        "slack:T123:C456:1793521001.000001",
        "Task",
        "agent",
        "slack:T123:A123:EvOtherChannel",
    )
    s.behavior["result"] = {"ok": False, "error": "not_authorized"}
    assert s.delivery.step(s.job["session"])
    s.behavior["result"] = {"ok": True, "channel": "C456", "ts": "1793521000.000100"}
    assert s.delivery.step(other["session"])
    rows = {row["job"]: row for row in slack_replies.status(s.db)}
    assert rows[s.job["id"]]["state"] == "ready"
    assert "not_authorized" in rows[s.job["id"]]["error"]
    assert rows[other["id"]]["state"] == "delivered"
    s.behavior["result"] = {"ok": True, "channel": "C123", "ts": "1793521000.000099"}
    advance(s, 31)
    assert s.delivery.step(s.job["session"])
    assert all(row["state"] == "delivered" for row in slack_replies.status(s.db))


@pytest.mark.parametrize("code", ["invalid_arguments", "invalid_blocks", "missing_argument"])
def test_malformed_harness_payload_fails_visibly_and_preserves_pending_card(setup, code):
    s = setup
    s.behavior["result"] = {"ok": False, "error": code}
    with pytest.raises(failures.InvariantViolation, match="harness payload"):
        s.delivery.step(s.job["session"])
    row = slack_replies.status(s.db)[0]
    assert row["state"] == "ready" and code in row["error"]
    assert any(code in event["message"] for event in s.db.snapshot()["events"])


def test_lost_reply_acknowledgement_retries_without_reexecuting_job(setup):
    s = setup
    jobs = s.db.snapshot()["jobs"]
    s.behavior["raise"] = httpx.ReadTimeout("Lost response")
    assert s.delivery.step(s.job["session"])
    assert slack_replies.status(s.db)[0]["state"] == "ready"
    s.behavior.pop("raise")
    advance(s, 31)
    assert s.delivery.step(s.job["session"])
    assert slack_replies.status(s.db)[0]["state"] == "delivered"
    assert sum(r.url.path.endswith("chat.postMessage") for r in s.calls) == 2
    assert s.db.snapshot()["jobs"] == jobs


@pytest.mark.parametrize(
    "identity",
    [
        {"ok": True, "team_id": "OTHER", "user_id": "U999"},
        {"ok": True},
    ],
)
def test_rejected_token_rotation_cannot_leave_a_different_token_authorized(setup, identity):
    s = setup
    original = s.config.token_path.read_text()
    assert s.delivery.step(s.job["session"])
    s.db.set_session_state(s.job["session"], "closed")
    s.config.token_path.write_text("xoxb-rotated-credential")
    s.behavior["identity"] = identity
    advance(s)
    before = len(s.calls)
    if identity.get("team_id") == "OTHER":
        with pytest.raises(slack_api.IdentityConflict):
            s.delivery.step(s.job["session"])
    else:
        assert s.delivery.step(s.job["session"])
    assert all(call.url.path.endswith("auth.test") for call in s.calls[before:])
    s.config.token_path.write_text(original)
    s.behavior.pop("identity")
    advance(s, 61)
    assert s.delivery.step(s.job["session"])
    assert s.calls[-1].headers["Authorization"] == "Bearer " + original
    assert s.calls[-1].url.path.endswith("chat.update")


@pytest.mark.parametrize("code", ["msg_too_long", "msg_blocks_too_long"])
def test_full_markdown_response_falls_back_once_and_survives_restart(setup, code):
    s = setup
    job = start_job(s.db, "mac", "test")
    response = "## Findings\n\n| Item | Value |\n| --- | --- |\n| A | 2 |\n\n" + "Details. " * 2000
    s.db.finish(
        job["id"],
        "mac",
        job["lease"],
        "succeeded",
        response,
        summary="A has value 2.",
        summary_outcome="completed",
    )
    s.behavior["responses"] = [
        {"ok": False, "error": code},
        {"ok": False, "error": "internal_error"},
    ]
    assert s.delivery.step(job["session"])
    sent = [json.loads(r.content) for r in s.calls if "/chat." in r.url.path]
    assert len(sent) == 2
    assert sent[0]["blocks"][1] == {"type": "markdown", "text": response}
    assert len(sent[0]["text"]) <= 3000
    assert "A has value 2." in sent[1]["blocks"][1]["text"]
    assert "Showing a summary" in sent[1]["blocks"][1]["text"]
    assert "View session" in sent[1]["blocks"][-1]["elements"][0]["text"]
    advance(s, 31)
    restarted = slack_replies.Delivery(store.Store(), s.config, s.delivery.client)
    assert restarted.step(job["session"])
    assert json.loads(s.calls[-1].content)["blocks"] == sent[1]["blocks"]
    assert not restarted.step(job["session"])
    assert s.db.snapshot()["jobs"][0]["result"] == response


def test_slack_unrelated_rejection_does_not_switch_to_summary(setup):
    s = setup
    job = start_job(s.db, "mac", "test")
    s.db.finish(
        job["id"], "mac", job["lease"], "succeeded", "Complete answer", summary="Short answer"
    )
    s.behavior["result"] = {"ok": False, "error": "channel_not_found"}
    assert s.delivery.step(job["session"])
    assert len([r for r in s.calls if "/chat." in r.url.path]) == 1
    with s.db.read() as connection:
        assert (
            connection.execute("SELECT compact_fingerprint FROM slack_completions").fetchone()[
                "compact_fingerprint"
            ]
            == ""
        )
