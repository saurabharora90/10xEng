"""One coordinator subscription and durable PostgreSQL job assignments."""

import concurrent.futures
import dataclasses
import os
import time
import uuid
from types import SimpleNamespace
from urllib.parse import urlsplit

import psycopg
import pytest
from google.api_core.exceptions import BadGateway, ServiceUnavailable
from google.cloud import pubsub_v1
from psycopg.conninfo import make_conninfo
from test_assignments import ready, submit

from mobile_dev import dispatch, dispatch_pubsub, dispatch_store, failures, pubsub_config, store


def config():
    prefix = "test-" + uuid.uuid4().hex
    return pubsub_config.Config("mobile-dev-local", prefix, prefix + "-coordinator", "us-central1")


@pytest.fixture
def emulator(monkeypatch):
    host = os.environ.get("MOBILE_DEV_TEST_PUBSUB_EMULATOR")
    if not host:
        pytest.skip("Set MOBILE_DEV_TEST_PUBSUB_EMULATOR for official emulator acceptance")
    parsed = urlsplit("//" + host)
    assert parsed.hostname in ("127.0.0.1", "localhost", "::1", "host.docker.internal")
    assert parsed.port and not parsed.path and not parsed.username
    monkeypatch.setenv("PUBSUB_EMULATOR_HOST", host)
    monkeypatch.delenv("K_SERVICE", raising=False)
    cfg = config()
    publisher, subscriber = pubsub_v1.PublisherClient(), pubsub_v1.SubscriberClient()
    topic = publisher.topic_path(cfg.project, cfg.topic)
    subscription = subscriber.subscription_path(cfg.project, cfg.subscription)
    publisher.create_topic(request={"name": topic}, timeout=5)
    try:
        subscriber.create_subscription(request={"name": subscription, "topic": topic}, timeout=5)
        try:
            yield SimpleNamespace(config=cfg, publisher=publisher, subscriber=subscriber)
        finally:
            subscriber.delete_subscription(request={"subscription": subscription}, timeout=5)
    finally:
        publisher.delete_topic(request={"topic": topic}, timeout=5)
        publisher.stop()
        publisher.transport.close()
        subscriber.close()


def wait_until(predicate):
    until = time.monotonic() + 10
    while time.monotonic() < until:
        value = predicate()
        if value:
            return value
        time.sleep(0.02)
    raise AssertionError("Coordinator did not reach the expected state")


def test_official_subscription_schedules_and_preserves_same_mac_followup(emulator):
    db = store.Store()
    fence = ready(db, "mac-a")
    first = submit(db)
    component = dispatch.Dispatch(db, emulator.config)
    try:
        component.start()
        assigned = wait_until(lambda: db.assignment("mac-a", fence))
        assert assigned["id"] == first["id"] and assigned["state"] == "assigned"
        db.start_assignment(assigned["id"], "mac-a", assigned["lease"], fence)
        followup = submit(db, "followup", first["session"])
        wait_until(lambda: any(row["published_at"] for row in publication_rows(db, followup["id"])))
        ready(db, "mac-b")
        component.schedule()
        assert db.assign("mac-b") is None
        db.finish(assigned["id"], "mac-a", assigned["lease"], "succeeded", "done")
        db.presence("mac-a", "native finalization finished", admitted=True)
        next_job = wait_until(lambda: db.assignment("mac-a", fence))
        assert next_job["id"] == followup["id"]
        assert not component.failure
    finally:
        component.close()


def publication_rows(db, job):
    with db.read() as connection:
        return connection.execute(
            "SELECT published_at FROM dispatch_outbox WHERE job=%s", (job,)
        ).fetchall()


def test_official_subscription_rejects_incorrect_topic(emulator):
    component = dispatch.Dispatch(
        db=store.Store(), config=dataclasses.replace(emulator.config, topic="wrong-topic")
    )
    try:
        with pytest.raises(failures.InvariantViolation, match="incorrect topic"):
            component.start()
    finally:
        component.close()


class Subscriber:
    def subscription_path(self, project, subscription):
        return f"projects/{project}/subscriptions/{subscription}"

    def close(self):
        pass


def test_scheduler_assigns_healthy_mac_while_another_waits_for_retry(monkeypatch):
    db = store.Store()
    ready(db, "mac-a")
    fence = ready(db, "mac-b")
    job = submit(db)
    assign = db.assign
    blocked = True

    def available(worker):
        if worker == "mac-a" and blocked:
            raise psycopg.OperationalError("Worker transaction temporarily unavailable")
        return assign(worker)

    monkeypatch.setattr(db, "assign", available)
    component = dispatch.Dispatch(
        db, config(), publisher=SimpleNamespace(close=lambda: None), subscriber=Subscriber()
    )
    try:
        assert component.schedule() == 3
        assert db.assignment("mac-b", fence)["id"] == job["id"]
        assert not component.failure
        blocked = False
        assert component.schedule() is None
    finally:
        component.close()


class Message:
    def __init__(self, event):
        self.data = event.encode() if isinstance(event, dispatch_store.Event) else event
        self.acked = self.nacked = False

    def ack(self):
        self.acked = True

    def nack(self):
        self.nacked = True


@pytest.fixture
def component():
    db = store.Store()
    publisher = SimpleNamespace(outbox=dispatch_store.Outbox(db), close=lambda: None)
    result = dispatch.Dispatch(db, config(), publisher=publisher, subscriber=Subscriber())
    try:
        yield result
    finally:
        result.close()


def test_valid_and_stale_hints_ack_without_starting_execution(component):
    db = component.db
    first = submit(db)
    hint = dispatch_store.Event(first["id"], first["session"])
    message = Message(hint)
    component.receive(message)
    assert message.acked and not message.nacked
    assert db.snapshot()["jobs"][0]["state"] == "queued"
    ready(db, "mac-a")
    db.assign("mac-a")
    # A previously valid hint may arrive after assignment; it is harmless.
    duplicate = Message(hint)
    component.receive(duplicate)
    assert duplicate.acked and not component.failure
    assert db.snapshot()["jobs"][0]["state"] == "assigned"


@pytest.mark.parametrize("bad", ["malformed", "missing_job", "wrong_session"])
def test_contradictory_hints_preserve_work_and_fail_health(component, bad):
    job = submit(component.db)
    values = dict(job=job["id"], session=job["session"])
    if bad == "missing_job":
        values["job"] = "a" * 32
    elif bad == "wrong_session":
        values["session"] = "b" * 32
    message = Message(b"{}" if bad == "malformed" else dispatch_store.Event(**values))
    component.receive(message)
    assert message.nacked and not message.acked
    assert component.failure == "subscriber: InvariantViolation"
    assert component.stopping.is_set()
    assert component.db.snapshot()["jobs"][0]["state"] == "queued"


@pytest.mark.parametrize("error_type", [ServiceUnavailable, BadGateway])
def test_publication_failure_retries_the_same_job_without_echoing_secrets(error_type):
    db = store.Store()
    submit(db)
    future = concurrent.futures.Future()
    future.set_exception(error_type("private transport sentinel"))
    calls = []

    def publish(*args, **options):
        calls.append(args)
        return future

    client = SimpleNamespace(
        topic_path=lambda project, topic: f"projects/{project}/topics/{topic}", publish=publish
    )
    publisher = dispatch_pubsub.Publisher(db, config(), client=client)
    with pytest.raises(failures.PublicationUnavailable) as error:
        publisher.publish_one()
    assert "sentinel" not in str(error.value)
    assert publisher.outbox.claim() is None
    with db.connect() as connection:
        assert connection.execute("SELECT retry_at FROM dispatch_outbox").fetchone()["retry_at"] > 0
        connection.execute("UPDATE dispatch_outbox SET retry_at=0")
    future = concurrent.futures.Future()
    future.set_result("message-id")
    assert publisher.publish_one()
    assert calls[0] == calls[1]
    assert publisher.outbox.claim() is None


def test_coordinator_recovers_jobs_after_database_connections_are_lost(emulator):
    db = store.Store()
    fence = ready(db, "mac-a")
    tag = "dispatch-test-" + uuid.uuid4().hex
    tagged = store.Store(make_conninfo(db.database_url, application_name=tag))
    component = dispatch.Dispatch(tagged, emulator.config)
    first = submit(db)
    try:
        component.start()
        assigned = wait_until(lambda: db.assignment("mac-a", fence))
        assert assigned["id"] == first["id"]
        db.start_assignment(assigned["id"], "mac-a", assigned["lease"], fence)
        db.finish(assigned["id"], "mac-a", assigned["lease"], "succeeded", "done")
        with db.connect() as connection:
            backends = connection.execute(
                "SELECT pid FROM pg_stat_activity WHERE application_name=%s", (tag,)
            ).fetchall()
            assert backends
            for backend in backends:
                connection.execute("SELECT pg_terminate_backend(%s)", (backend["pid"],))
        second = submit(db, "after-disconnect", first["session"])
        db.presence("mac-a", "ready after finalization", admitted=True)
        recovered = wait_until(lambda: db.assignment("mac-a", fence))
        assert recovered["id"] == second["id"]
        assert not component.failure
    finally:
        component.close()
