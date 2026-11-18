"""Durable assignment and execution authorization against real PostgreSQL."""

import uuid

import pytest

from mobile_dev import failures, store, worker_instances


def ready(db, name):
    db.register_worker(name)
    db.set_worker_drain(name, False)
    run = uuid.uuid4().hex
    instance = worker_instances.acquire(db, name, uuid.uuid4().hex, run)
    fence = worker_instances.Fence(name, run, instance["epoch"])
    with worker_instances.scope(db, fence):
        db.presence(name, "test", admitted=True)
    return fence


def submit(db, key="first", session=None):
    return db.submit("test", "operator", key, "check", "diagnostic", key, session)


def test_assignment_is_durable_and_does_not_start_or_expire():
    db = store.Store()
    fence = ready(db, "a")
    job = submit(db)
    assigned = db.assign("a")
    assert assigned["id"] == job["id"]
    assert assigned["state"] == "assigned"
    assert assigned["deadline"] == 0
    assert assigned["start_run"] is None
    restarted = store.Store()
    assert restarted.assignment("a", fence) == assigned
    assert restarted.assign("a") is None
    assert restarted.assignment("a", fence)["lease"] == assigned["lease"]


def test_start_is_idempotent_and_closes_admission():
    db = store.Store()
    fence = ready(db, "a")
    submit(db)
    job = db.assign("a")
    for _ in range(2):
        assert db.start_assignment(job["id"], "a", job["lease"], fence) == {"state": "running"}
    current = db.assignment("a", fence)
    assert current["start_run"] == fence.run
    assert current["start_epoch"] == fence.epoch
    with db.read() as connection:
        assert not connection.execute("SELECT admitted FROM workers WHERE id='a'").fetchone()[
            "admitted"
        ]
    with worker_instances.scope(db, fence):
        db.presence("a", "busy", admitted=True)
    assert db.assign("a") is None


def test_followup_stays_with_original_mac():
    db = store.Store()
    a, b = ready(db, "a"), ready(db, "b")
    submit(db)
    job = db.assign("a")
    db.start_assignment(job["id"], "a", job["lease"], a)
    submit(db, "followup", job["session"])
    db.finish(job["id"], "a", job["lease"], "succeeded", "done")
    assert db.assign("a") is None  # Native finalization has not reopened admission.
    assert db.assign("b") is None
    with worker_instances.scope(db, a):
        db.presence("a", "idle", admitted=True)
    assert db.assign("a")["session"] == job["session"]
    assert db.assignment("b", b) is None


def test_cancel_before_start_never_authorizes_execution():
    db = store.Store()
    fence = ready(db, "a")
    submit(db)
    job = db.assign("a")
    db.cancel(job["id"])
    assert db.start_assignment(job["id"], "a", job["lease"], fence) == {"state": "cancelled"}
    assert db.assignment("a", fence) is None


def test_draining_defers_start_without_losing_assignment():
    db = store.Store()
    fence = ready(db, "a")
    submit(db)
    job = db.assign("a")
    db.set_worker_drain("a", True)
    assert db.start_assignment(job["id"], "a", job["lease"], fence) == {"state": "assigned"}
    assert db.assignment("a", fence)["id"] == job["id"]
    db.set_worker_drain("a", False)
    assert db.start_assignment(job["id"], "a", job["lease"], fence) == {"state": "running"}


def test_new_process_cannot_restart_an_existing_execution():
    db = store.Store()
    first = ready(db, "a")
    submit(db)
    job = db.assign("a")
    db.start_assignment(job["id"], "a", job["lease"], first)
    with db.connect() as connection:
        connection.execute("UPDATE worker_instances SET deadline=0 WHERE worker='a'")
        installation = connection.execute(
            "SELECT installation FROM worker_instances WHERE worker='a'"
        ).fetchone()["installation"]
    run = uuid.uuid4().hex
    instance = worker_instances.acquire(db, "a", installation, run)
    second = worker_instances.Fence("a", run, instance["epoch"])
    assert db.assignment("a", second) is None
    with pytest.raises(store.Conflict, match="older execution"):
        db.start_assignment(job["id"], "a", job["lease"], second)
    with pytest.raises(worker_instances.Lost):
        db.assignment("a", first)


def test_missing_explicit_repository_assignment_fails_visibly():
    db = store.Store()
    ready(db, "a")
    job = submit(db)
    with db.connect() as connection:
        connection.execute("DELETE FROM github_sessions WHERE session=%s", (job["session"],))
    with pytest.raises(failures.InvariantViolation):
        db.assign("a")
    assert db.snapshot()["jobs"][0]["state"] == "queued"


@pytest.mark.parametrize("run,epoch", [(None, 1), ("a" * 32, None), ("invalid", 1), ("a" * 32, 0)])
def test_partial_or_invalid_execution_identity_is_rejected(run, epoch):
    db = store.Store()
    job = submit(db)
    with pytest.raises(failures.InvariantViolation), db.connect() as connection:
        connection.execute(
            "UPDATE jobs SET state='succeeded',start_run=%s,start_epoch=%s WHERE id=%s",
            (run, epoch, job["id"]),
        )
    assert db.snapshot()["jobs"][0]["state"] == "queued"


def test_revoking_a_running_worker_preserves_explicit_cancellation():
    db = store.Store()
    fence = ready(db, "a")
    submit(db)
    job = db.assign("a")
    db.start_assignment(job["id"], "a", job["lease"], fence)
    db.revoke_worker("a")
    assert db.stop_request(job["id"], "a", job["lease"]) == {"cancel": True}
    assert db.snapshot()["jobs"][0]["state"] == "cancelling"
