"""Scheduling, persistence, cancellation, and ownership at the real PostgreSQL boundary."""

import concurrent.futures

import pytest
from job_support import start_job

from mobile_dev import store


def submit(db, source="thread-a", prompt="check", key="event-a", session=None):
    return db.submit("A", "Test User", source, prompt, "diagnostic", key, session)


def test_duplicate_delivery_and_conflicting_reuse():
    db = store.Store()
    first = submit(db)
    assert submit(db)["id"] == first["id"]
    with pytest.raises(store.Conflict):
        submit(db, prompt="different")
    with pytest.raises(store.Conflict):
        submit(db, source="another-thread")
    assert len(db.snapshot()["sessions"]) == 1
    assert len(db.snapshot()["jobs"]) == 1
    other = submit(db, source="another-thread", key="other-event")
    with pytest.raises(store.Conflict):
        submit(db, session=other["session"])


def test_concurrent_claims_and_session_pinning():
    db = store.Store()
    first = submit(db)
    second = submit(db, source="thread-b", key="event-b")
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        claims = list(pool.map(lambda w: start_job(db, w, "test"), ["a", "a", "b", "b"]))
    claimed = [j for j in claims if j]
    assert {j["id"] for j in claimed} == {first["id"], second["id"]}
    assert len({j["worker"] for j in claimed}) == 2
    job = claimed[0]
    submit(db, key="follow-up", session=job["session"])
    assert start_job(db, "c", "test") is None
    db.finish(job["id"], job["worker"], job["lease"], "succeeded", "ok")
    assert start_job(db, "c", "test") is None
    assert start_job(db, job["worker"], "test")["session"] == job["session"]


def test_close_reopen_keeps_session_and_serializes_cancellation():
    db = store.Store()
    first = submit(db)
    running = start_job(db, "a", "test")
    queued = submit(db, key="follow-up", session=first["session"])
    db.set_session_state(first["session"], "closed")
    assert db.heartbeat(running["id"], "a", running["lease"])["cancel"]
    assert next(j for j in db.snapshot()["jobs"] if j["id"] == queued["id"])["state"] == "cancelled"
    with pytest.raises(store.Conflict):
        submit(db, key="closed", session=first["session"])
    db.set_session_state(first["session"], "open")
    submit(db, key="reopened", session=first["session"])
    assert start_job(db, "a", "test") is None
    db.finish(running["id"], "a", running["lease"], "succeeded", "done")
    assert db.snapshot()["jobs"][0]["state"] == "cancelled"
    assert start_job(db, "a", "test")["session"] == first["session"]


def test_expiry_fences_stale_updates_and_requires_recovery():
    db = store.Store()
    submit(db)
    job = start_job(db, "a", "test")
    with db.connect() as conn:
        conn.execute("UPDATE jobs SET deadline=0")
    # Process restart uses the same database; no job is silently replayed.
    restarted = store.Store()
    assert restarted.snapshot()["jobs"][0]["state"] == "interrupted"
    assert start_job(restarted, "b", "test") is None
    assert restarted.heartbeat(job["id"], "a", job["lease"]) == {"cancel": False}
    with restarted.connect() as conn:
        conn.execute("UPDATE jobs SET deadline=0")
    with pytest.raises(store.Conflict):
        restarted.finish(job["id"], "a", job["lease"], "succeeded", "late")
    restarted.recover("a")
    submit(restarted, key="recover", session=job["session"])
    next_job = start_job(restarted, "a", "test")
    assert next_job["lease"] != job["lease"]
    with pytest.raises(store.Conflict):
        restarted.heartbeat(next_job["id"], "a", job["lease"])


def test_inputs_are_session_scoped_and_not_replayed():
    db = store.Store()
    job = submit(db)
    start_job(db, "a", "test")
    db.enqueue_action(job["session"], {"kind": "home"})
    assert db.preview_poll("b")["actions"] == []
    assert db.preview_poll("a", consume_actions=False)["actions"] == []
    assert len(db.preview_poll("a")["actions"]) == 1
    assert db.preview_poll("a")["actions"] == []
    db.set_session_state(job["session"], "closed")
    with pytest.raises(store.Conflict):
        db.enqueue_action(job["session"], {"kind": "home"})


def test_fifo_across_requesters_survives_restart():
    db = store.Store()
    jobs = [
        db.submit(owner, owner, source, "check", "diagnostic", source)
        for owner, source in (("Alice", "a1"), ("Alice", "a2"), ("Bob", "b1"), ("Alice", "a3"))
    ]
    for index, expected in enumerate(jobs):
        db = store.Store()
        claimed = start_job(db, f"mac-{index}", "test")
        assert claimed["id"] == expected["id"]
        db.finish(claimed["id"], claimed["worker"], claimed["lease"], "succeeded", "done")


def test_requester_has_no_concurrency_quota_and_session_work_stays_serial():
    db = store.Store()
    jobs = [
        db.submit("A", "same-requester", f"a{i}", "check", "diagnostic", f"a{i}") for i in range(4)
    ]
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        active = list(pool.map(lambda worker: start_job(db, worker, "test"), ["a", "b", "c", "d"]))
    assert {job["id"] for job in active} == {job["id"] for job in jobs}
    first = active[0]
    follow = db.submit(
        "A", "same-requester", "follow", "next", "diagnostic", "follow", first["session"]
    )
    assert start_job(db, "spare", "test") is None
    assert start_job(db, first["worker"], "test") is None
    db.finish(first["id"], first["worker"], first["lease"], "succeeded", "done")
    assert start_job(db, "spare", "test") is None
    assert start_job(db, first["worker"], "test")["id"] == follow["id"]


def test_claim_filters_job_kinds_without_skipping_session_fifo():
    db = store.Store()
    job = db.submit("A", "owner", "new", "publish", "publish", "publish")
    db.submit("A", "owner", "new", "later check", "diagnostic", "later")
    assert start_job(db, "diagnostic-worker", "ready", ["diagnostic"]) is None
    assert start_job(db, "publish-worker", "ready", ["publish"])["id"] == job["id"]


def test_inactive_sessions_and_reopening_do_not_reserve_capacity():
    db = store.Store()
    first = submit(db)
    second = submit(db, source="b", key="b")
    for expected in (first, second):
        job = start_job(db, "mac", "test", max_active_sessions=1)
        assert job["id"] == expected["id"]
        db.finish(job["id"], "mac", job["lease"], "succeeded", "done")
    db.set_session_state(first["session"], "closed")
    db.set_session_state(first["session"], "open")
    assert db.worker_status("mac")["reserved_sessions"] == 0
    follow = submit(db, key="follow", session=first["session"])
    assert start_job(db, "spare", "test", max_active_sessions=1) is None
    assert start_job(db, "mac", "test", max_active_sessions=1)["id"] == follow["id"]


def test_drain_finishes_active_job_preserves_affinity_and_holds_new_claims():
    db = store.Store()
    first = submit(db)
    active = start_job(db, "mac-a", "test")
    followup = submit(db, key="followup", session=first["session"])
    db.set_worker_drain("mac-a", True)
    assert db.heartbeat(active["id"], "mac-a", active["lease"])["cancel"] is False
    assert db.snapshot()["jobs"][0]["state"] == "running"
    db.finish(active["id"], "mac-a", active["lease"], "succeeded", "finished normally")
    # Restarting either side must not silently re-enable claims or reassign source.
    db = store.Store()
    assert next(w for w in db.snapshot()["workers"] if w["id"] == "mac-a")["draining"] is True
    assert start_job(db, "mac-a", "still connected") is None
    assert start_job(db, "mac-b", "test") is None
    assert next(j for j in db.snapshot()["jobs"] if j["id"] == followup["id"])["state"] == "queued"
    independent = submit(db, key="independent", source="another-thread")
    assert start_job(db, "mac-b", "test")["id"] == independent["id"]
    db.set_worker_drain("mac-a", False)
    assert start_job(db, "mac-a", "test")["id"] == followup["id"]
    assert (
        next(s for s in db.snapshot()["sessions"] if s["id"] == first["session"])["worker"]
        == "mac-a"
    )
    with pytest.raises(store.Conflict, match="not registered"):
        db.set_worker_drain("unknown", True)


def test_storage_pressure_preserves_queue_presence_and_admin_drain_across_restart():
    db = store.Store()
    job = submit(db)
    assert start_job(db, "mac", "register", accept_jobs=False) is None
    db.set_worker_drain("mac", False)
    assert start_job(db, "mac", "storage pressure", accept_jobs=False) is None
    db = store.Store()
    state = db.snapshot()
    assert state["workers"][0]["detail"] == "storage pressure"
    assert state["workers"][0]["draining"] is False
    assert state["jobs"][0]["state"] == "queued"
    assert state["sessions"][0]["worker"] is None
    assert start_job(db, "mac", "ready", accept_jobs=True)["id"] == job["id"]
