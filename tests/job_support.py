"""Arrange enrolled workers, then use the real assignment/start protocol in tests."""

import threading
import uuid

from mobile_dev import worker_instances

SETUP = threading.Lock()


def add_finished_history(db, count):
    """Seed valid completed history efficiently, with representative planner statistics."""
    with db.connect() as connection:
        connection.execute(
            "INSERT INTO sessions(id,title,owner,source,created) "
            "SELECT md5('history-session-'||i),'Old task','owner','performance-history:'||i,0 "
            "FROM generate_series(1,%s) i",
            (count,),
        )
        connection.execute(
            "INSERT INTO github_sessions(session,repository,branch) "
            "SELECT id,%s,'history/'||id FROM sessions WHERE source LIKE 'performance-history:%%'",
            (db.repository_config.repository,),
        )
        connection.execute(
            "INSERT INTO session_lifecycle(session,touched) "
            "SELECT id,0 FROM sessions WHERE source LIKE 'performance-history:%%'"
        )
        connection.execute(
            "INSERT INTO jobs(id,session,prompt,kind,request_key,created,state,result) "
            "SELECT md5('history-job-'||i),md5('history-session-'||i),'Old task','agent',"
            "'history-job-'||i,0,'succeeded','Done' FROM generate_series(1,%s) i",
            (count,),
        )
        connection.execute("ANALYZE sessions")
        connection.execute("ANALYZE jobs")
        connection.execute("ANALYZE session_lifecycle")


def start_job(
    db,
    worker,
    detail,
    kinds=("diagnostic", "agent"),
    *,
    max_active_sessions=1,
    accept_jobs=True,
    capability_labels=(),
    admitted=None,
):
    # Serialize only fixture enrollment. Allocation itself must remain concurrent
    # so scheduling/race tests exercise the production transaction boundaries.
    with SETUP:
        with db.read() as connection:
            registered = connection.execute(
                "SELECT 1 FROM worker_names WHERE worker=%s", (worker,)
            ).fetchone()
            instance = connection.execute(
                "SELECT * FROM worker_instances WHERE worker=%s", (worker,)
            ).fetchone()
        if registered is None:
            db.register_worker(worker)
            db.set_worker_drain(worker, False)
        if instance is None:
            run = uuid.uuid4().hex
            acquired = worker_instances.acquire(db, worker, uuid.uuid4().hex, run)
            fence = worker_instances.Fence(worker, run, acquired["epoch"])
        else:
            fence = worker_instances.Fence(worker, instance["run"], instance["epoch"])
    with worker_instances.scope(db, fence):
        db.presence(
            worker,
            detail,
            kinds,
            max_active_sessions=max_active_sessions,
            admitted=accept_jobs if admitted is None else admitted,
            capability_labels=capability_labels,
        )
        if not accept_jobs:
            return None
        job = db.assign(worker)
        if job is None:
            return None
        assert db.start_assignment(job["id"], worker, job["lease"], fence) == {"state": "running"}
        return db.assignment(worker, fence)
