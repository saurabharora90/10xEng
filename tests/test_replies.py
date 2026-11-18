"""Real SQL delivery wakeups, connector isolation and restart recovery."""

import json
import time
from types import SimpleNamespace

import httpx
from fastapi.testclient import TestClient
from job_support import add_finished_history, start_job
from postgres_observer import database_work, result_rows
from slack_sdk_support import Web
from test_provider_work import submit
from test_slack_replies import setup as setup

from mobile_dev import provider_work, replies, server, slack_api, store


def wait_for(check):
    until = time.monotonic() + 6
    while not check():
        assert time.monotonic() < until, "Provider runner did not reach its expected state"
        time.sleep(0.01)


def adapter(name, step):
    return replies.Adapter(name, step)


def idle_delivery(targets):
    def deliver(session):
        targets.append(session)
        return False

    return deliver


def test_unconfigured_surfaces_do_not_start_threads(monkeypatch):
    for key in (
        "MOBILE_DEV_SLACK_BOT_TOKEN_PATH",
        "MOBILE_DEV_LINEAR_CLIENT_SECRET_PATH",
        "MOBILE_DEV_GITHUB_WEBHOOK_SECRET_PATH",
    ):
        monkeypatch.delenv(key, raising=False)
    app = server.create_app("a" * 32)
    with TestClient(app) as client:
        assert client.get("/health").status_code == 200
        assert not app.state.replies.threads


def test_delivery_reads_only_the_target_session_and_consumes_saved_work():
    db = store.Store()
    job = submit(db)
    targets = []
    runner = replies.Replies([adapter("slack", idle_delivery(targets))], db)
    try:
        assert runner.deliver_one("slack")
        assert not runner.deliver_one("slack")
        assert targets == [job["session"]]
        assert runner.queue.next("slack") is None
    finally:
        runner.close()


def test_delivery_and_duplicate_only_read_the_target_session(setup, monkeypatch):
    s = setup
    with s.db.connect() as connection:
        connection.execute(
            "INSERT INTO slack_inputs(job,message_ts) VALUES(%s,%s)",
            (s.job["id"], "1793521000.000001"),
        )
    for key in ("GITHUB_WEBHOOK_SECRET_PATH", "LINEAR_CLIENT_SECRET_PATH"):
        monkeypatch.delenv("MOBILE_DEV_" + key, raising=False)
    for key, value in {
        "BOT_TOKEN_PATH": str(s.config.token_path),
        "TEAM_ID": s.config.team,
        "APP_ID": s.config.app,
        "BOT_USER_ID": s.config.bot,
    }.items():
        monkeypatch.setenv("MOBILE_DEV_SLACK_" + key, value)
    monkeypatch.setenv("MOBILE_DEV_PUBLIC_URL", s.config.public_url)
    monkeypatch.setattr(provider_work, "time", SimpleNamespace(time=lambda: s.clock[0]))

    def send(request):
        if request.url.path.endswith("agents.sessions.setStatus"):
            s.calls.append(request)
            return httpx.Response(200, json={"ok": True})
        return s.client.send(request)

    http = httpx.Client(transport=httpx.MockTransport(send))
    monkeypatch.setattr(slack_api, "WebClient", lambda **kwargs: Web(http))
    runner = replies.Replies.from_env(s.db, None)
    try:
        with database_work(monkeypatch) as small:
            assert runner.deliver_one("slack")
            assert not runner.deliver_one("slack")
        add_finished_history(s.db, 5000)
        assert start_job(s.db, "mac", "test")["id"] == s.job["id"]
        s.clock[0] += 3
        with result_rows(monkeypatch) as reads, database_work(monkeypatch) as large:
            assert runner.deliver_one("slack")
            assert not runner.deliver_one("slack")
        posts = [r for r in s.calls if r.url.path.endswith("/chat.postMessage")]
        assert len(posts) == 1
        assert json.loads(posts[0].content)["channel"] == "C123"
        assert reads.count < 128, "Targeted delivery read unrelated requests"
        assert large.rows <= small.rows + 64, large.queries
        assert large.blocks <= small.blocks + 64, "Targeted delivery read unrelated storage blocks"
        updates = [r for r in s.calls if r.url.path.endswith("/chat.update")]
        assert len(updates) == 1 and "Working" in json.loads(updates[0].content)["text"]
    finally:
        runner.close()
        http.close()


def test_source_change_during_delivery_is_not_lost():
    db = store.Store()
    job = submit(db)
    old = provider_work.Queue(db).next("slack")

    def changed(session):
        with db.connect() as connection:
            connection.execute("UPDATE jobs SET result='new' WHERE id=%s", (job["id"],))
        return False

    runner = replies.Replies([adapter("slack", changed)], db)
    try:
        assert runner.deliver_one("slack")
        newer = runner.queue.next("slack")
        assert newer.session == job["session"] and newer.version > old.version
    finally:
        runner.close()


def test_cooldown_expiring_before_queue_save_does_not_drop_work():
    db = store.Store()
    job = submit(db)
    attempts = []

    def deliver(session):
        attempts.append(session)
        return provider_work.Deferred(time.time() - 1) if len(attempts) == 1 else False

    runner = replies.Replies([adapter("slack", deliver)], db)
    try:
        assert runner.deliver_one("slack")
        assert provider_work.Queue(store.Store()).next("slack").session == job["session"]
        assert runner.deliver_one("slack")
        assert attempts == [job["session"], job["session"]]
        assert runner.queue.next("slack") is None
    finally:
        runner.close()


def test_disabled_adapter_keeps_durable_work_until_reenabled():
    db = store.Store()
    job = submit(db)
    disabled = replies.Replies([adapter("linear", lambda session: False)], db)
    targets = []
    enabled = replies.Replies([adapter("slack", idle_delivery(targets))], db)
    try:
        disabled.start()
        assert provider_work.Queue(db).next("slack").session == job["session"]
        disabled.close()
        enabled.start()
        wait_for(lambda: provider_work.Queue(db).next("slack") is None)
        assert targets == [job["session"]]
    finally:
        enabled.close()


def test_programming_failure_preserves_work_and_other_connector_progresses(caplog):
    db = store.Store()
    job = submit(db)
    with db.connect() as connection:
        connection.execute("INSERT INTO github_requests(job,pr) VALUES(%s,42)", (job["id"],))

    def broken(session):
        raise ValueError("SECRET-MUST-NOT-BE-LOGGED")

    delivered = []
    runner = replies.Replies(
        [
            adapter("slack", broken),
            adapter("github", idle_delivery(delivered)),
        ],
        db,
    )
    try:
        runner.start()
        wait_for(lambda: runner.failure is not None and runner.queue.next("github") is None)
        assert delivered == [job["session"]]
        assert runner.queue.next("slack") is not None
        assert isinstance(runner.failures["slack"], ValueError)
        assert "surface=slack error=ValueError" in caplog.text
        assert "SECRET-MUST-NOT-BE-LOGGED" not in caplog.text
    finally:
        runner.close()


def test_database_listener_reconnect_drains_work_committed_while_disconnected():
    db = store.Store()
    delivered = []
    runner = replies.Replies([adapter("slack", idle_delivery(delivered))], db)
    try:
        runner.start()
        wait_for(lambda: runner.wakeups["slack"].connection is not None)
        listener = runner.wakeups["slack"].connection
        with db.connect() as connection:
            connection.execute("SELECT pg_terminate_backend(%s)", (listener.info.backend_pid,))
        job = submit(db)
        wait_for(lambda: runner.queue.next("slack") is None)
        assert delivered == [job["session"]]
    finally:
        runner.close()


def test_api_health_exposes_stopped_provider(monkeypatch):
    for key in (
        "MOBILE_DEV_SLACK_BOT_TOKEN_PATH",
        "MOBILE_DEV_LINEAR_CLIENT_SECRET_PATH",
        "MOBILE_DEV_GITHUB_WEBHOOK_SECRET_PATH",
    ):
        monkeypatch.delenv(key, raising=False)
    app = server.create_app("a" * 32)
    with TestClient(app) as client:
        app.state.replies.failure = "slack:ValueError"
        assert client.get("/health").status_code == 503


def test_idle_shutdown_interrupts_the_listener():
    runner = replies.Replies([adapter("slack", lambda session: False)], store.Store())
    runner.start()
    wait_for(lambda: runner.wakeups["slack"].connection is not None)
    started = time.monotonic()
    runner.close()
    assert time.monotonic() - started < 1
    assert not any(thread.is_alive() for thread in runner.threads)
