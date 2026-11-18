"""Real PostgreSQL commit wake-ups, reconnects and durable scheduling."""

import concurrent.futures
import time

import pytest
from job_support import start_job
from test_provider_work import submit

from mobile_dev import dispatch_pubsub, dispatch_store, outbox_wakeup, provider_work, store


@pytest.fixture
def listening(database_url):
    db = store.Store(database_url)
    wakeup = outbox_wakeup.Wakeup(database_url)
    try:
        assert wakeup.listen()
        assert not wakeup.listen()
        yield db, wakeup
    finally:
        wakeup.close()


@pytest.mark.parametrize("surface", ["dispatch", "slack", "linear", "github"])
def test_outbox_commit_wakes_its_lane_and_rollback_does_not(listening, surface):
    db, dispatch_wakeup = listening
    wakeup = (
        dispatch_wakeup
        if surface == "dispatch"
        else outbox_wakeup.Wakeup(db.database_url, channel="mobile_dev_providers")
    )
    try:
        wakeup.listen()
        job = db.submit("Task", "owner", "source", "fix", "agent", "seed")
        if surface == "dispatch":
            assert wakeup.wait(1)
        assert not wakeup.wait(0)

        def enqueue(connection):
            if surface == "dispatch":
                connection.execute("DELETE FROM dispatch_outbox WHERE job=%s", (job["id"],))
                dispatch_store.enqueue(connection, job["id"])
            else:
                connection.execute(
                    "INSERT INTO provider_work(surface,session) VALUES(%s,%s)",
                    (surface, job["session"]),
                )

        with pytest.raises(RuntimeError, match="rollback"):
            with db.connect() as connection:
                enqueue(connection)
                assert not wakeup.wait(0)
                raise RuntimeError("rollback")
        assert not wakeup.wait(0.01)
        with db.connect() as connection:
            enqueue(connection)
            assert not wakeup.wait(0)
        assert wakeup.wait(1)
        if surface == "dispatch":
            assert dispatch_store.Outbox(db).claim().event.job == job["id"]
        else:
            assert provider_work.Queue(db).next(surface).session == job["session"]
    finally:
        if wakeup is not dispatch_wakeup:
            wakeup.close()


def test_provider_retry_wakes_only_provider_delivery_channel(listening):
    db, dispatch_wakeup = listening
    provider_wakeup = outbox_wakeup.Wakeup(db.database_url, channel="mobile_dev_providers")
    try:
        provider_wakeup.listen()
        submit(db)
        assert dispatch_wakeup.wait(1) and provider_wakeup.wait(1)
        while dispatch_wakeup.wait(0):
            pass
        while provider_wakeup.wait(0):
            pass
        queue = provider_work.Queue(db)
        queue.complete(queue.next("slack"), time.time() + 2)
        assert provider_wakeup.wait(1)
        assert not dispatch_wakeup.wait(0.01)
        assert 0 < queue.delay("slack") <= 2
    finally:
        provider_wakeup.close()


def test_shutdown_interrupts_a_long_idle_wait(listening):
    _, wakeup = listening
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
        waiting = executor.submit(wakeup.wait, None)
        wakeup.interrupt()
        assert waiting.result(timeout=1) is False


def test_saved_lease_is_the_next_wakeup_without_an_idle_poll_cap(listening):
    db, _ = listening
    job = db.submit("T", "O", "S", "task", "diagnostic", "lease")
    claimed = start_job(db, "mac", "run")
    assert claimed["id"] == job["id"]
    with db.connect() as connection:
        connection.execute(
            "UPDATE jobs SET deadline=%s WHERE id=%s", (time.time() + 3600, job["id"])
        )
    delay = dispatch_pubsub.next_delay(db, None)
    assert 3500 < delay <= 3600
    with db.connect() as connection:
        connection.execute("UPDATE jobs SET deadline=0 WHERE id=%s", (job["id"],))
    dispatch_store.Outbox(db).expire_due()
    assert db.snapshot()["jobs"][0]["state"] == "interrupted"
    assert dispatch_pubsub.next_delay(db, None) is None
