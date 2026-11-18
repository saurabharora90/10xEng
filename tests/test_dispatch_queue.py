"""Job intake and retryable dispatch publication share real transactions."""

import json

import pytest

from mobile_dev import dispatch_store, failures, store

WORKER = ""


@pytest.fixture
def db(request, tmp_path):
    url = request.getfixturevalue("database_url")
    return store.Store(database_url=url)


def submit(db, key="one", **kwargs):
    return db.submit("Task", "owner", "source", "task " + key, "diagnostic", key, **kwargs)


def test_request_and_outbox_commit_or_rollback_together(db):
    with pytest.raises(RuntimeError, match="rollback"):
        with db.connect() as connection:
            db.submit_in_transaction(connection, "T", "O", "S", "P", "diagnostic", "rollback")
            raise RuntimeError("rollback")
    outbox = dispatch_store.Outbox(db)
    assert outbox.claim() is None
    assert db.snapshot()["jobs"] == [] and db.snapshot()["sessions"] == []
    job = submit(db)
    assert submit(db) == job
    publication = outbox.claim()
    assert publication.event == dispatch_store.Event(job["id"], job["session"])
    assert outbox.claim() is None
    assert outbox.complete(publication)
    assert outbox.claim() is None
    with db.connect() as connection:
        assert connection.execute("SELECT COUNT(*) AS n FROM dispatch_outbox").fetchone()["n"] == 1


def test_publisher_leases_retry_and_reconcile_only_queued_open_jobs(db):
    job = submit(db)
    outbox = dispatch_store.Outbox(db)
    lost = outbox.claim(now=100)
    assert outbox.claim(now=101) is None
    retry = outbox.claim(now=146)
    assert retry.event == lost.event and retry.lease != lost.lease
    assert not outbox.complete(lost, now=147)
    assert outbox.complete(retry, now=147, failed=True)
    assert outbox.claim(now=151) is None
    accepted = outbox.claim(now=152)
    assert outbox.complete(accepted, now=153)
    outbox.recover()
    # No ready worker: recovery does not blindly republish old work.
    assert outbox.claim(now=453) is None
    db.cancel(job["id"])
    outbox.recover()
    assert outbox.claim(now=1000) is None
    with db.connect() as connection:
        connection.execute("DELETE FROM dispatch_outbox")
    another = submit(db, "another")
    db.set_session_state(another["session"], "closed")
    outbox.recover()
    assert outbox.claim(now=1001) is None


@pytest.mark.parametrize(
    "mutation",
    [
        "DELETE FROM dispatch_outbox",
        "UPDATE jobs SET state='running'",
    ],
)
def test_invalid_dispatch_state_is_rejected_atomically(db, mutation):
    job = submit(db)
    with pytest.raises(failures.InvariantViolation), db.connect() as connection:
        connection.execute(mutation)
    outbox = dispatch_store.Outbox(store.Store(database_url=db.database_url))
    outbox.recover()
    publication = outbox.claim()
    assert publication.event.job == job["id"]
    assert db.snapshot()["jobs"][0]["state"] == "queued"
    assert outbox.complete(publication)


@pytest.mark.parametrize(
    "update",
    [
        {"version": True},
        {"version": 2},
        {"generation": True},
        {"generation": 0},
        {"job": "bad"},
        {"worker": "bad/name"},
        {"unexpected": "no"},
    ],
)
def test_event_wire_contract_is_bounded_and_strict(update):
    event = dispatch_store.Event("a" * 32, "b" * 32)
    assert dispatch_store.Event.decode(event.encode()) == event
    payload = json.loads(event.encode()) | update
    with pytest.raises(ValueError, match="Invalid dispatch"):
        dispatch_store.Event.decode(json.dumps(payload).encode())
    with pytest.raises(ValueError, match="Invalid dispatch"):
        dispatch_store.Event.decode(b" " * 1025)
