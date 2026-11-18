"""Real SQL work survives crashes and cannot lose newer source changes."""

import time

import pytest
from job_support import start_job

from mobile_dev import provider_work, store


def submit(db, key="one"):
    with db.connect() as connection:
        job = db.submit_in_transaction(
            connection,
            "T",
            "owner",
            "slack:T123:C123:1793521000.000001",
            "fix",
            "agent",
            "slack:T123:A123:" + key,
        )
        connection.execute(
            "INSERT INTO slack_inputs(job,message_ts) VALUES(%s,%s)",
            (job["id"], "1793521000.000001"),
        )
        return job


def test_source_and_provider_work_commit_or_rollback_together():
    db = store.Store()
    with pytest.raises(RuntimeError), db.connect() as connection:
        job = db.submit_in_transaction(
            connection, "T", "owner", "source", "fix", "agent", "rollback"
        )
        connection.execute(
            "INSERT INTO slack_inputs(job,message_ts) VALUES(%s,%s)",
            (job["id"], "1793521000.000001"),
        )
        raise RuntimeError("rollback")
    queue = provider_work.Queue(db)
    assert queue.next("slack") is None
    job = submit(db)
    work = queue.next("slack")
    assert work.session == job["session"] and work.surface == "slack"
    assert provider_work.Queue(store.Store()).next("slack") == work


@pytest.mark.parametrize("retry", [False, True])
def test_old_completion_never_deletes_or_delays_a_newer_change(retry):
    db = store.Store()
    job = submit(db)
    queue = provider_work.Queue(db)
    old = queue.next("slack")
    with db.connect() as connection:
        connection.execute("UPDATE jobs SET result='new' WHERE id=%s", (job["id"],))
    queue.complete(old, time.time() + 3600 if retry else None)
    newer = queue.next("slack")
    assert newer.version > old.version
    queue.complete(newer)
    assert queue.next("slack") is None


def test_recreated_work_cannot_be_consumed_by_a_previous_delivery():
    db = store.Store()
    job = submit(db)
    queue = provider_work.Queue(db)
    previous = queue.next("slack")
    queue.complete(previous)
    with db.connect() as connection:
        connection.execute("UPDATE jobs SET result='late' WHERE id=%s", (job["id"],))
    current = queue.next("slack")
    queue.complete(previous)
    assert queue.next("slack") == current and current.version > previous.version


def test_provider_binding_is_explicit_not_inferred_from_a_request_key():
    db = store.Store()
    db.submit("T", "owner", "source", "fix", "agent", "slack:T123:A123:unbound")
    assert provider_work.Queue(db).next("slack") is None


def test_saved_retry_time_survives_restart():
    db = store.Store()
    submit(db)
    queue = provider_work.Queue(db)
    work = queue.next("slack")
    queue.complete(work, time.time() + 60)
    restarted = provider_work.Queue(store.Store())
    assert restarted.next("slack") is None
    assert 0 < restarted.delay("slack") <= 60
    assert restarted.delay("github") is None


def test_terminal_enrichment_does_not_reopen_or_reexecute_job():
    db = store.Store()
    queued = submit(db)
    job = start_job(db, "mac", "test")
    db.finish(job["id"], "mac", job["lease"], "succeeded", "original", enrichment_pending=True)
    assert db.snapshot()["jobs"][0]["enrichment_pending"]
    db.enrich(job["id"], "mac", job["lease"], "original plus artifacts", "Fixed", "completed")
    saved = db.snapshot()["jobs"][0]
    assert saved["state"] == "succeeded" and saved["summary"] == "Fixed"
    assert not saved["enrichment_pending"]
    assert start_job(db, "mac", "test") is None
    assert provider_work.Queue(db).next("slack").session == queued["session"]


def test_finalized_finish_has_no_pending_enrichment():
    db = store.Store()
    submit(db)
    job = start_job(db, "mac", "test")
    db.finish(job["id"], "mac", job["lease"], "succeeded", "Already finalized", summary="Done")
    assert not db.snapshot()["jobs"][0]["enrichment_pending"]


def test_closed_session_cannot_restore_a_pending_enrichment_flag():
    db = store.Store()
    queued = submit(db)
    job = start_job(db, "mac", "test")
    db.finish(job["id"], "mac", job["lease"], "succeeded", "finished", enrichment_pending=True)
    db.set_session_state(queued["session"], "closed")
    with pytest.raises(store.Conflict, match="uncancelled"):
        db.enrich(job["id"], "mac", job["lease"], "late summary", "Done", "completed", pending=True)
    saved = db.snapshot()["jobs"][0]
    assert not saved["enrichment_pending"] and saved["result"] == "finished"


@pytest.mark.parametrize("surface", ["slack", "linear", "github"])
def test_bound_job_changes_notify_only_the_originating_provider(surface):
    db = store.Store()
    queue = provider_work.Queue(db)

    def submit_bound(connection, key):
        job = db.submit_in_transaction(connection, "Task", "owner", "origin", "fix", "agent", key)
        if surface == "slack":
            connection.execute(
                "INSERT INTO slack_inputs(job,message_ts) VALUES(%s,%s)",
                (job["id"], "1793521000.000001"),
            )
        elif surface == "linear":
            connection.execute(
                "INSERT INTO linear_sessions(organization,app,native_session,issue,session) VALUES(%s,%s,%s,%s,%s)",
                ("organization", "app", "native", "issue", job["session"]),
            )
        else:
            connection.execute("INSERT INTO github_requests(job,pr) VALUES(%s,42)", (job["id"],))
        return job

    with pytest.raises(RuntimeError, match="rollback"), db.connect() as connection:
        submit_bound(connection, surface + ":rollback")
        raise RuntimeError("rollback")
    assert db.snapshot()["jobs"] == []
    assert all(queue.next(name) is None for name in ("slack", "linear", "github"))
    with db.connect() as connection:
        job = submit_bound(connection, surface + ":request")
    assert queue.next(surface).session == job["session"]
    assert all(
        queue.next(name) is None for name in ("slack", "linear", "github") if name != surface
    )
