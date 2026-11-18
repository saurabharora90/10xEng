"""Atomic session activity, preview demand and inactivity expiry on the owning Mac."""

import os
import time
import uuid

from mobile_dev import github_sessions

ACTIVE_JOBS = "('assigned','running','cancelling','interrupted')"
RESIDENT = "('starting','active','stopping')"
TTL = 21 * 86400


def grace_seconds():
    value = int(os.environ.get("MOBILE_DEV_PREVIEW_GRACE_SECONDS", "30"))
    if not 0 <= value <= 600:
        raise ValueError("Preview grace must be between 0 and 600 seconds")
    return value


def touch(db, session):
    db.execute(
        "INSERT INTO session_lifecycle(session,touched) VALUES(%s,%s) "
        "ON CONFLICT(session) DO UPDATE SET touched=excluded.touched "
        "WHERE session_lifecycle.expired IS NULL",
        (session, time.time()),
    )


def occupied(db, worker, excluding=""):
    return db.execute(
        "SELECT COUNT(*) AS n FROM sessions s WHERE s.worker=%s AND s.id<>%s AND ("
        f"EXISTS(SELECT 1 FROM jobs j WHERE j.session=s.id AND j.state IN {ACTIVE_JOBS}) OR "
        f"EXISTS(SELECT 1 FROM preview_requests p WHERE p.session=s.id AND p.state IN {RESIDENT}))",
        (worker, excluding),
    ).fetchone()["n"]


def job_active(db, session):
    return bool(
        db.execute(
            f"SELECT 1 FROM jobs WHERE session=%s AND state IN {ACTIVE_JOBS}", (session,)
        ).fetchone()
    )


def session_worker(store, session=None, identity=None):
    with store.read() as db:
        if identity is not None:
            row = db.execute(
                "SELECT s.worker FROM sessions s JOIN preview_viewers v ON v.session=s.id "
                "WHERE v.id=%s",
                (identity,),
            ).fetchone()
        else:
            row = db.execute("SELECT worker FROM sessions WHERE id=%s", (session,)).fetchone()
        return row["worker"] if row else None


def view(store, session):
    """Called after browser authorization and WebSocket acceptance, never by GET/unfurl."""
    with store.connect(worker=session_worker(store, session=session)) as db:
        row = db.execute("SELECT * FROM sessions WHERE id=%s", (session,)).fetchone()
        if not row or row["state"] != "open" or not row["worker"]:
            raise ValueError("Preview session unavailable")
        touch(db, session)
        identity = uuid.uuid4().hex
        now = time.time()
        db.execute("INSERT INTO preview_viewers VALUES(%s,%s,%s)", (identity, session, now + 15))
        db.execute(
            "INSERT INTO preview_requests VALUES(%s,%s,'queued',%s,'') "
            "ON CONFLICT(session) DO UPDATE SET keep_until=excluded.keep_until, "
            "state=CASE WHEN preview_requests.state IN ('idle','error') THEN 'queued' "
            "ELSE preview_requests.state END, error=''",
            (session, now, now + grace_seconds() + 15),
        )
        return identity


def leave(store, identity):
    worker = session_worker(store, identity=identity)
    if worker is None:
        return
    with store.connect(worker=worker) as db:
        row = db.execute(
            "DELETE FROM preview_viewers WHERE id=%s RETURNING session", (identity,)
        ).fetchone()
        if (
            row
            and not db.execute(
                "SELECT 1 FROM preview_viewers WHERE session=%s AND deadline>%s",
                (row["session"], time.time()),
            ).fetchone()
        ):
            db.execute(
                "UPDATE preview_requests SET keep_until=%s WHERE session=%s",
                (time.time() + grace_seconds(), row["session"]),
            )
            touch(db, row["session"])


def plan(store, worker, *, viewers=()):
    """Reserve preview slots transactionally. Only the worker can confirm their release."""
    with store.connect(worker=worker) as db:
        now = time.time()
        if viewers:
            identities, sessions = zip(*viewers, strict=True)
            # The relay supplies only authenticated, connected viewers. Restore
            # lost demand after outages in the existing worker scheduling transaction.
            db.execute(
                "INSERT INTO preview_viewers(id,session,deadline) "
                "SELECT v.id,v.session,%s FROM unnest(%s::text[],%s::text[]) AS v(id,session) "
                "JOIN sessions s ON s.id=v.session WHERE s.worker=%s AND s.state='open' "
                "ON CONFLICT(id) DO UPDATE SET deadline=excluded.deadline "
                "WHERE preview_viewers.session=excluded.session",
                (now + 15, list(identities), list(sessions), worker),
            )
            db.execute(
                "UPDATE preview_requests SET keep_until=%s,state=CASE "
                "WHEN state='idle' THEN 'queued' ELSE state END "
                "WHERE session IN (SELECT id FROM sessions WHERE worker=%s AND state='open' "
                "AND id=ANY(%s))",
                (now + 15 + grace_seconds(), worker, list(sessions)),
            )
            db.execute(
                "INSERT INTO session_lifecycle(session,touched) SELECT id,%s FROM sessions "
                "WHERE worker=%s AND state='open' AND id=ANY(%s) "
                "ON CONFLICT(session) DO UPDATE SET touched=excluded.touched "
                "WHERE session_lifecycle.expired IS NULL",
                (now, worker, list(sessions)),
            )
        db.execute(
            "DELETE FROM preview_viewers WHERE deadline<=%s AND session IN "
            "(SELECT id FROM sessions WHERE worker=%s)",
            (now, worker),
        )
        rows = db.execute(
            "SELECT p.*,s.state AS session_state FROM preview_requests p JOIN sessions s "
            "ON s.id=p.session WHERE s.worker=%s ORDER BY p.requested,p.session",
            (worker,),
        ).fetchall()
        capacity = db.execute(
            "SELECT sessions FROM worker_capacity WHERE worker=%s", (worker,)
        ).fetchone()
        limit = capacity["sessions"] if capacity else 1
        controls = db.execute(
            "SELECT draining FROM worker_controls WHERE worker=%s", (worker,)
        ).fetchone()
        desired = []
        for row in rows:
            session = row["session"]
            busy = job_active(db, session)
            wanted = row["session_state"] == "open" and row["keep_until"] > now
            if busy:
                # Agent/recording work already owns this session's single slot.
                if wanted:
                    desired.append(session)
                    db.execute(
                        "UPDATE preview_requests SET state='active' WHERE session=%s", (session,)
                    )
                continue
            if not wanted:
                state = "stopping" if row["state"] in ("starting", "active", "stopping") else "idle"
                db.execute(
                    "UPDATE preview_requests SET state=%s WHERE session=%s", (state, session)
                )
                continue
            if row["state"] == "error":
                continue
            if row["state"] in ("queued", "idle"):
                if controls and controls["draining"] or occupied(db, worker, session) >= limit:
                    continue
                db.execute(
                    "UPDATE preview_requests SET state='starting' WHERE session=%s", (session,)
                )
            if row["state"] != "stopping":
                desired.append(session)
        return desired


def acknowledge(store, worker, session, state, error=""):
    if state not in ("active", "idle", "error"):
        raise ValueError("Invalid preview state")
    with store.connect(worker=worker) as db:
        row = db.execute("SELECT worker FROM sessions WHERE id=%s", (session,)).fetchone()
        if not row or row["worker"] != worker:
            raise ValueError("Preview owner mismatch")
        current = db.execute(
            "SELECT state FROM preview_requests WHERE session=%s", (session,)
        ).fetchone()
        if state == "active" and (not current or current["state"] not in ("starting", "active")):
            raise ValueError("Preview reservation unavailable")
        db.execute(
            "UPDATE preview_requests SET state=%s,error=%s WHERE session=%s",
            (state, error[:300], session),
        )


def expiry_candidates(store, worker, *, protected=()):
    """Mark first, clean locally, acknowledge last. Expired state never reopens."""
    with store.connect() as db:
        db.execute(
            "INSERT INTO session_lifecycle(session,touched) SELECT s.id,COALESCE((SELECT MAX(at) FROM events e WHERE e.session=s.id),s.created) FROM sessions s "
            "WHERE id NOT IN (SELECT session FROM session_lifecycle)"
        )
        rows = db.execute(
            "SELECT l.*,s.worker FROM session_lifecycle l JOIN sessions s ON s.id=l.session "
            "WHERE (s.worker=%s OR s.worker IS NULL) AND l.cleaned=0 AND (l.expired IS NOT NULL OR l.touched<%s)",
            (worker, time.time() - TTL),
        ).fetchall()
        result = []
        for row in rows:
            session = row["session"]
            if (
                session in protected
                or job_active(db, session)
                or db.execute(
                    "SELECT 1 FROM proofs WHERE session=%s AND state<>'attached'", (session,)
                ).fetchone()
                or db.execute(
                    "SELECT 1 FROM preview_viewers WHERE session=%s AND deadline>%s",
                    (session, time.time()),
                ).fetchone()
                or db.execute(
                    f"SELECT 1 FROM preview_requests WHERE session=%s AND state IN {RESIDENT}",
                    (session,),
                ).fetchone()
            ):
                continue
            assignment = (
                github_sessions.require(db, session, store.repository_config.repository)
                if row["worker"] is not None
                else None
            )
            db.execute(
                "UPDATE session_lifecycle SET expired=COALESCE(expired,%s) WHERE session=%s",
                (time.time(), session),
            )
            db.execute("UPDATE sessions SET state='expired' WHERE id=%s", (session,))
            db.execute(
                "UPDATE jobs SET state='cancelled',result='Session expired' WHERE session=%s AND state='queued'",
                (session,),
            )
            if assignment is None:
                finish_cleanup(db, session)
            else:
                result.append(
                    {
                        "id": session,
                        "repository": assignment["repository"],
                        "branch": assignment["branch"],
                    }
                )
        return result


def cleaned(store, worker, session):
    with store.connect(worker=worker) as db:
        row = db.execute("SELECT state,worker FROM sessions WHERE id=%s", (session,)).fetchone()
        if not row or row["state"] != "expired" or row["worker"] != worker:
            raise ValueError("Expired session ownership required")
        finish_cleanup(db, session)


def finish_cleanup(db, session):
    # Keep the session tombstone and PR link; discard user prompts and detailed records.
    db.execute("UPDATE sessions SET title='Expired session' WHERE id=%s", (session,))
    db.execute("DELETE FROM actions WHERE session=%s", (session,))
    db.execute("DELETE FROM events WHERE session=%s", (session,))
    db.execute("DELETE FROM session_context WHERE session=%s", (session,))
    db.execute(
        "UPDATE jobs SET prompt='',result='',lease=NULL,deadline=NULL WHERE session=%s", (session,)
    )
    db.execute(
        "DELETE FROM linear_replies WHERE (organization,app,native_session) "
        "IN (SELECT organization,app,native_session FROM linear_sessions WHERE session=%s)",
        (session,),
    )
    for table in ("slack_replies", "slack_completions", "github_requests"):
        db.execute(
            f"DELETE FROM {table} WHERE job IN (SELECT id FROM jobs WHERE session=%s)",
            (session,),
        )
    db.execute("UPDATE session_lifecycle SET cleaned=1,build='' WHERE session=%s", (session,))
