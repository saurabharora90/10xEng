"""PR comment ingress, session affinity and shared-summary replies on GitHub."""

import hashlib
import hmac
import json
import time
from types import SimpleNamespace

import fastapi
import pytest
from fastapi.testclient import TestClient
from job_support import start_job

from mobile_dev import (
    failures,
    github_app,
    github_mentions,
    github_replies,
    github_repository,
    github_sessions,
    integrations,
    provider,
    provider_sdk,
    replies,
    store,
)


@pytest.fixture
def integration(tmp_path, monkeypatch, sdk_process):
    db = store.Store()
    original = db.submit(
        "Original task", "owner", "slack:team:channel:thread", "Fix", "agent", "first"
    )
    session = original["session"]
    with db.connect() as connection:
        connection.execute("UPDATE jobs SET state='succeeded' WHERE id=%s", (original["id"],))
        connection.execute("UPDATE sessions SET worker='mac' WHERE id=%s", (session,))
        github_sessions.associate(
            connection,
            session,
            db.repository_config.repository,
            db.repository_config.branch(session),
            42,
        )
    pr = {
        "number": 42,
        "html_url": "https://github.com/example/mobile-app/pull/42",
        "state": "open",
        "draft": False,
        "merged_at": None,
        "head": {"ref": "10xEng/" + session, "repo": {"full_name": "example/mobile-app"}},
        "base": {"ref": "main", "repo": {"full_name": "example/mobile-app"}},
        "user": {"login": "10xEng[bot]"},
    }
    messages, requests = [], []
    state = {"permission": "write", "ambiguous": False, "pages": False, "quota": None}

    def call(operation, **parameters):
        requests.append({"operation": operation, **parameters})
        if state["quota"] is not None:
            raise provider_sdk.APIError("github", "rate_limited", 429, time.time() + 120)
        if operation == "github.permission":
            return {"permission": state["permission"]}
        if operation == "github.pull_request":
            return pr
        if operation == "github.review_comment":
            return {
                "pull_request_url": "https://api.github.com/repos/example/mobile-app/pulls/42",
                "body": "Original reviewer feedback about the spacing",
            }
        if operation in ("github.create_comment", "github.update_comment") and state.get(
            "reply_errors"
        ):
            error = state["reply_errors"].pop(0)
            if error is not None:
                raise error
        if operation == "github.create_comment":
            message = {"id": len(messages) + 1000, "body": parameters["body"], "user": pr["user"]}
            messages.append(message)
            if state["ambiguous"]:
                state["ambiguous"] = False
                raise provider_sdk.APIError("github", "uncertain", 0, 0)
            return message
        assert operation == "github.update_comment"
        message = next((m for m in messages if m["id"] == parameters["id"]), None)
        if message is None:
            raise provider_sdk.APIError("github", "not_found", 404, 0)
        if operation == "github.update_comment":
            message["body"] = parameters["body"]
        return message

    app = github_app.GitHubApp(
        github_app.Credentials("1", "2", tmp_path / "unused"), db, SimpleNamespace(call=call)
    )
    secret = tmp_path / "webhook-secret"
    secret.write_bytes(b"synthetic-secret")
    adapter = github_mentions.GitHub(secret, app, sdk_process)
    monkeypatch.setattr(github_mentions.GitHub, "from_env", lambda db, sdk: adapter)
    api = fastapi.FastAPI()

    @api.exception_handler(failures.InvariantViolation)
    async def invariant_error(request, error):
        return fastapi.responses.JSONResponse({"detail": str(error)}, status_code=500)

    provider.mount(api, db, integrations.ADAPTERS, sdk_process)
    client = TestClient(api)
    delivery = github_replies.Delivery(db, app, "https://harness.example")
    yield db, session, pr, state, messages, requests, client, delivery
    client.close()


def event(inline=False, *, text="@10xEng fix this", comment_id=123):
    return {
        "action": "created",
        "installation": {"id": 2},
        "repository": {"full_name": "example/mobile-app"},
        "sender": {"id": 7, "login": "coworker", "type": "User"},
        "comment": {
            "id": comment_id,
            "body": text,
            "user": {"id": 7},
            "path": "src/file.swift",
            "line": 12,
            "diff_hunk": "@@ -1 +1 @@\n+new",
        },
        "pull_request" if inline else "issue": {
            "number": 42,
            "pull_request": {} if inline else {"url": "pr"},
        },
    }


def send(client, payload, inline=False, signature=None):
    body = json.dumps(payload).encode()
    signature = (
        signature or "sha256=" + hmac.new(b"synthetic-secret", body, hashlib.sha256).hexdigest()
    )
    return client.post(
        "/integrations/github/events",
        content=body,
        headers={
            "x-hub-signature-256": signature,
            "x-github-event": "pull_request_review_comment" if inline else "issue_comment",
        },
    )


@pytest.mark.parametrize("inline", [False, True])
@pytest.mark.parametrize("draft", [False, True])
def test_resume_same_session_branch_and_reply_with_shared_summary(integration, inline, draft):
    db, session, pr, _, messages, requests, client, delivery = integration
    pr["draft"] = draft
    payload = event(inline)
    if inline:
        payload["comment"]["in_reply_to_id"] = 100
    assert send(client, payload, inline).status_code == 200
    assert send(client, payload, inline).status_code == 200
    with db.read() as connection:
        jobs = connection.execute(
            "SELECT * FROM jobs WHERE request_key LIKE %s", ("github:%",)
        ).fetchall()
        assert len(jobs) == 1
        job = jobs[0]
        assert job["session"] == session and job["prompt"].startswith("fix this\n")
        assert job["requester"] == "github:7"
        assert (
            connection.execute("SELECT worker FROM sessions WHERE id=%s", (session,)).fetchone()[
                "worker"
            ]
            == "mac"
        )
        if inline:
            assert "src/file.swift" in job["prompt"] and "@@ -1 +1 @@" in job["prompt"]
            assert "Original reviewer feedback" in job["prompt"]
    assert delivery.step(integration[1])
    assert len(messages) == 1 and "Finding an available Mac" in messages[0]["body"]
    if inline:
        assert any(
            r["operation"] == "github.create_comment" and r["thread"] == 100 for r in requests
        )
    running = start_job(
        db, "mac", "ready", capability_labels=["platform:darwin", "simulator:ios", "agent:claude"]
    )
    assert running["id"] == job["id"]
    assert delivery.step(integration[1])
    assert "Working on your task" in messages[0]["body"]
    with db.connect() as connection:
        connection.execute(
            "UPDATE jobs SET state='succeeded',summary='Fixed the requested behavior.',summary_outcome='completed' WHERE id=%s",
            (job["id"],),
        )
    assert delivery.step(integration[1])
    assert len(messages) == 1
    assert "Completed. Fixed the requested behavior." in messages[0]["body"]
    assert "[View session](https://harness.example/#session=" + session in messages[0]["body"]
    assert not delivery.step(integration[1])


@pytest.mark.parametrize(
    "case",
    [
        "bad_signature",
        "wrong_repo",
        "wrong_install",
        "bot",
        "no_mention",
        "issue",
        "unrelated",
        "closed",
        "outsider",
        "edited",
        "missing_session",
        "foreign_author",
        "fork",
    ],
)
def test_rejects_or_ignores_invalid_triggers(integration, case):
    db, _, pr, state, _, _, client, _ = integration
    payload = event()
    signature = None
    if case == "bad_signature":
        signature = "sha256=" + "0" * 64
    elif case == "wrong_repo":
        payload["repository"]["full_name"] = "other/repo"
    elif case == "wrong_install":
        payload["installation"]["id"] = 99
    elif case == "bot":
        payload["sender"]["type"] = "Bot"
    elif case == "no_mention":
        payload["comment"]["body"] = "Looks good @10xEngeloper"
    elif case == "issue":
        payload["issue"].pop("pull_request")
    elif case == "unrelated":
        pr["head"]["ref"] = "unrelated"
    elif case == "closed":
        pr["state"] = "closed"
    elif case == "outsider":
        state["permission"] = "read"
    elif case == "edited":
        payload["action"] = "edited"
    elif case == "missing_session":
        pr["head"]["ref"] = "10xEng/" + "0" * 32
    elif case == "foreign_author":
        pr["user"]["login"] = "other"
    elif case == "fork":
        pr["head"]["repo"]["full_name"] = "other/mobile-app"
    try:
        response = send(client, payload, signature=signature)
        assert (
            response.status_code == 500
            if case in ("unrelated", "missing_session", "foreign_author", "fork")
            else response.status_code in (200, 401, 403)
        )
    except github_repository.GitHubAppError:
        assert case in ("foreign_author", "fork")
    with db.read() as connection:
        assert connection.execute("SELECT count(*) AS n FROM github_requests").fetchone()["n"] == 0


@pytest.mark.parametrize("trigger", ["@10xEng", "@10XENG", "@10XEng", "@10XeNg"])
def test_trigger_is_case_insensitive(integration, trigger):
    db, _, _, _, _, _, client, _ = integration
    assert send(client, event(text=trigger + " fix the spacing")).status_code == 200
    with db.read() as connection:
        row = connection.execute(
            "SELECT prompt FROM jobs WHERE request_key LIKE %s", ("github:%",)
        ).fetchone()
        assert row["prompt"].startswith("fix the spacing\n")


@pytest.mark.parametrize(
    "outcome,heading", [("needs_input", "Needs your input."), ("incomplete", "Work incomplete.")]
)
def test_noncompleted_outcomes_use_shared_summary(integration, outcome, heading):
    db, _, _, _, messages, _, client, delivery = integration
    assert send(client, event()).status_code == 200
    with db.connect() as connection:
        connection.execute(
            "UPDATE jobs SET state='succeeded',summary='Please clarify the expected spacing.',"
            "summary_outcome=%s WHERE request_key LIKE %s",
            (outcome, "github:%"),
        )
    assert delivery.step(integration[1])
    assert messages[0]["body"].startswith(heading + " Please clarify")


def test_coordinator_notification_posts_github_response_without_other_providers(
    integration, monkeypatch
):
    db, session, _, _, messages, _, client, delivery = integration
    monkeypatch.setenv("MOBILE_DEV_GITHUB_WEBHOOK_SECRET_PATH", "/configured/secret")
    monkeypatch.setenv("MOBILE_DEV_PUBLIC_URL", "https://harness.example")
    monkeypatch.delenv("MOBILE_DEV_SLACK_BOT_TOKEN_PATH", raising=False)
    monkeypatch.delenv("MOBILE_DEV_LINEAR_CLIENT_SECRET_PATH", raising=False)
    monkeypatch.setattr(github_app.GitHubApp, "from_env", lambda db, sdk: delivery.app)
    assert send(client, event()).status_code == 200
    runner = replies.Replies.from_env(db, delivery.app.sdk)
    try:
        assert runner.deliver_one("github")
        assert not runner.deliver_one("github")
        assert len(messages) == 1
        assert "Finding an available Mac" in messages[0]["body"]
        assert "https://harness.example/#session=" + session in messages[0]["body"]
    finally:
        runner.close()


@pytest.mark.parametrize("lost", ["lease", "deadline", "session"])
def test_rechecks_delivery_after_slow_reconciliation(integration, monkeypatch, lost):
    db, session, _, _, messages, requests, client, delivery = integration
    assert send(client, event()).status_code == 200
    current = delivery.current

    def lose_ownership(item):
        with db.connect() as connection:
            if lost == "lease":
                connection.execute("UPDATE github_requests SET lease='replacement'")
            elif lost == "deadline":
                connection.execute("UPDATE github_requests SET deadline=0")
            else:
                connection.execute("UPDATE sessions SET state='expired' WHERE id=%s", (session,))
        return current(item)

    monkeypatch.setattr(delivery, "current", lose_ownership)
    assert delivery.step(integration[1])
    assert not messages
    assert not any(
        r["operation"] in ("github.create_comment", "github.update_comment") for r in requests
    )


@pytest.mark.parametrize("inline", [False, True])
def test_deleted_status_comment_is_replaced_with_completion(integration, inline):
    db, _, _, _, messages, _, client, delivery = integration
    assert send(client, event(inline), inline).status_code == 200
    assert delivery.step(integration[1])
    messages.clear()
    with db.connect() as connection:
        connection.execute(
            "UPDATE jobs SET state='succeeded',summary='Fixed it.',summary_outcome='completed' "
            "WHERE request_key LIKE %s",
            ("github:%",),
        )
    assert delivery.step(integration[1])
    with db.connect() as connection:
        assert connection.execute("SELECT comment FROM github_requests").fetchone()["comment"] == 0
        connection.execute("UPDATE github_requests SET retry_at=0")
    assert delivery.step(integration[1])
    assert len(messages) == 1 and messages[0]["body"].startswith("Completed. Fixed it.")


def test_explicit_association_routes_a_branch_without_a_session_id(integration):
    db, session, pr, _, _, _, client, _ = integration
    pr["head"]["ref"] = "existing/custom-name"
    with db.connect() as connection:
        connection.execute("DELETE FROM github_sessions WHERE session=%s", (session,))
        github_sessions.associate(
            connection, session, db.repository_config.repository, pr["head"]["ref"], pr["number"]
        )
    assert send(client, event()).status_code == 200
    with db.read() as connection:
        routed = connection.execute(
            "SELECT session FROM jobs WHERE request_key LIKE %s", ("github:%",)
        ).fetchall()
    assert routed == [{"session": session}]


def test_missing_association_is_visible_without_creating_a_job_or_reconstructing_it(integration):
    db, session, _, _, _, _, client, _ = integration
    with db.connect() as connection:
        connection.execute("DELETE FROM github_sessions WHERE session=%s", (session,))
    response = send(client, event())
    assert response.status_code == 500 and "no explicit session association" in response.text
    assert len(db.snapshot()["jobs"]) == 1
    with db.read() as connection:
        assert connection.execute("SELECT * FROM github_sessions").fetchall() == []


@pytest.mark.parametrize("conflict", ["author", "repository", "base"])
@pytest.mark.parametrize("bound", [False, True])
def test_ownership_conflict_is_visible_only_for_an_explicitly_bound_pr(
    integration, conflict, bound
):
    db, session, pr, _, _, _, client, _ = integration
    if not bound:
        with db.connect() as connection:
            connection.execute("DELETE FROM github_sessions WHERE session=%s", (session,))
    if conflict == "author":
        pr["user"]["login"] = "another-user"
    elif conflict == "repository":
        pr["head"]["repo"]["full_name"] = "another/repository"
    else:
        pr["base"]["ref"] = "another-base"
    response = send(client, event())
    assert response.status_code == (500 if bound else 200)
    if bound:
        assert "Associated GitHub PR conflicts" in response.text
    assert len(db.snapshot()["jobs"]) == 1
    with db.read() as connection:
        assert bool(github_sessions.find(connection, db.repository_config.repository, 42)) == bound


@pytest.mark.parametrize("inline", [False, True])
def test_lost_reply_acknowledgement_retries_without_replaying_coding(integration, inline):
    db, session, _, state, messages, _, client, delivery = integration
    assert send(client, event(inline), inline).status_code == 200
    jobs = db.snapshot()["jobs"]
    state["ambiguous"] = True
    assert delivery.step(session)
    with db.connect() as connection:
        assert (
            connection.execute("SELECT state FROM github_requests").fetchone()["state"] == "ready"
        )
        connection.execute("UPDATE github_requests SET retry_at=0")
    assert delivery.step(session)
    assert len(messages) == 2
    assert db.snapshot()["jobs"] == jobs


@pytest.mark.parametrize("failure", ["identity", "programming", "unavailable", "incomplete"])
def test_reply_failures_preserve_work_and_expected_outages_recover(
    integration, monkeypatch, failure
):
    db, session, _, _, messages, _, client, delivery = integration
    assert send(client, event()).status_code == 200
    original = delivery.app.sdk.call

    def fail(operation, **parameters):
        if failure == "programming":
            raise TypeError("Unexpected implementation error")
        if failure == "unavailable":
            raise provider_sdk.APIError("github", "credential_rejected", 403, 0)
        if failure == "incomplete":
            original(operation, **parameters)
            return {}
        return {"id": 900, "body": parameters["body"], "user": {"login": "other"}}

    monkeypatch.setattr(delivery.app.sdk, "call", fail)
    if failure in ("identity", "programming"):
        with pytest.raises(TypeError if failure == "programming" else failures.InvariantViolation):
            delivery.step(session)
    else:
        assert delivery.step(session)
    with db.connect() as connection:
        row = connection.execute("SELECT * FROM github_requests").fetchone()
        assert row["state"] == ("sending" if failure == "programming" else "ready")
        assert not row["comment"]
        connection.execute("UPDATE github_requests SET retry_at=0,deadline=0")
    monkeypatch.setattr(delivery.app.sdk, "call", original)
    assert delivery.step(session)
    assert messages


@pytest.mark.parametrize("inline", [False, True])
@pytest.mark.parametrize("retry_fails", [False, True])
def test_github_size_rejection_retries_summary_and_retains_choice(integration, inline, retry_fails):
    db, session, _, state, messages, requests, client, delivery = integration
    assert send(client, event(inline), inline).status_code == 200
    job = start_job(
        db, "mac", "test", capability_labels=["platform:darwin", "simulator:ios", "agent:claude"]
    )
    response = "## Findings\n\n| Item | Value |\n| --- | --- |\n| A | 2 |"
    db.finish(
        job["id"],
        "mac",
        job["lease"],
        "succeeded",
        response,
        summary="A has value 2.",
        summary_outcome="completed",
    )
    state["reply_errors"] = [
        provider_sdk.APIError("github", "content_rejected", 422, 0),
        provider_sdk.APIError("github", "unavailable", 503, 0) if retry_fails else None,
    ]
    assert delivery.step(session)
    attempts = [
        r for r in requests if r["operation"] in ("github.create_comment", "github.update_comment")
    ]
    assert len(attempts) == 2
    assert response in attempts[0]["body"]
    fallback = attempts[1]["body"]
    assert "A has value 2." in fallback and "Showing a summary" in fallback
    assert "View session" in fallback
    restarted = github_replies.Delivery(store.Store(), delivery.app, delivery.public_url)
    if retry_fails:
        with db.connect() as connection:
            connection.execute("UPDATE github_requests SET retry_at=0")
        assert restarted.step(session)
        assert messages[-1]["body"] == fallback
    assert not restarted.step(session)
    assert db.snapshot()["jobs"][-1]["result"] == response


def test_github_generic_validation_rejection_does_not_switch_to_summary(integration):
    db, session, _, state, _, requests, client, delivery = integration
    assert send(client, event()).status_code == 200
    job = start_job(
        db, "mac", "test", capability_labels=["platform:darwin", "simulator:ios", "agent:claude"]
    )
    db.finish(
        job["id"], "mac", job["lease"], "succeeded", "Complete answer", summary="Short answer"
    )
    state["reply_errors"] = [provider_sdk.APIError("github", "rejected", 422, 0)]
    assert delivery.step(session)
    assert len([r for r in requests if r["operation"] == "github.create_comment"]) == 1
    with db.read() as connection:
        assert (
            connection.execute("SELECT compact_fingerprint FROM github_requests").fetchone()[
                "compact_fingerprint"
            ]
            == ""
        )
