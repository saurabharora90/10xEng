"""Durable queue with worker-scoped scheduling transactions on PostgreSQL."""

import contextlib
import json
import os
import time
import uuid

import psycopg

from mobile_dev import (
    capabilities,
    database,
    device_credentials,
    dispatch_store,
    failures,
    github_sessions,
    migrations,
    repository_config,
    runtime_config,
    session_access,
    session_lifecycle,
    worker_instances,
)


class Conflict(Exception):
    """An operation conflicts with session state or job ownership."""


class Store:
    """Durable sessions, idempotent jobs, leases, and explicit interruption recovery."""

    def __init__(self, database_url=None, *, lease_seconds: int = 120):
        self.database_url = database_url or os.environ.get("MOBILE_DEV_DATABASE_URL")
        runtime_config.validate_database(self.database_url)
        self.repository_config = repository_config.load()
        self.lease_seconds = lease_seconds
        migrations.apply(self.database_url)

    @contextlib.contextmanager
    def connect(self, *, worker=None, resource=None):
        if worker is not None:
            resource = f"worker:{worker}"
        # Requests abandoned by their caller must not leave unlimited lock waiters
        # behind or block unrelated worker ownership renewals.
        try:
            with (
                database.budget(5),
                database.connect(self.database_url, resource=resource) as connection,
            ):
                worker_instances.guard(self, connection)
                yield connection
        except psycopg.IntegrityError as error:
            raise failures.InvariantViolation(error.diag.message_primary) from None

    @contextlib.contextmanager
    def read(self):
        with database.budget(5), database.connect(self.database_url, read_only=True) as connection:
            worker_instances.guard(self, connection)
            yield connection

    def add_event(self, db, session, message, job=None):
        session_lifecycle.touch(db, session)
        db.execute(
            "INSERT INTO events(session,job,at,message) VALUES(%s,%s,%s,%s)",
            (session, job, time.time(), message.replace("\x00", "")[:16000]),
        )

    def add_participant(self, db, session, alias):
        db.execute(
            "INSERT INTO session_participants VALUES(%s,%s) ON CONFLICT(session,alias) DO NOTHING",
            (session, alias),
        )

    def expire(self, db, worker=None):
        """Persist a bounded expiry batch under the worker lock or exclusive fleet gate."""
        for row in db.execute(
            "SELECT * FROM jobs WHERE state IN ('running','cancelling') AND deadline < %s "
            "AND (%s::text IS NULL OR worker=%s) ORDER BY deadline LIMIT 100",
            (time.time(), worker, worker),
        ).fetchall():
            db.execute("UPDATE jobs SET state='interrupted' WHERE id=%s", (row["id"],))
            self.add_event(db, row["session"], "Worker lease expired; recovery required", row["id"])

    def create_session_in_transaction(self, db, title, owner, source):
        session = uuid.uuid4().hex
        db.execute(
            "INSERT INTO sessions(id,title,owner,source,created) VALUES(%s,%s,%s,%s,%s)",
            (session, title, owner, source, time.time()),
        )
        github_sessions.associate(
            db, session, self.repository_config.repository, self.repository_config.branch(session)
        )
        return dict(db.execute("SELECT * FROM sessions WHERE id=%s", (session,)).fetchone())

    def submit(
        self, title, owner, source, prompt, kind, request_key, session_id=None, requirements=()
    ):
        with self.connect() as db:
            return self.submit_in_transaction(
                db, title, owner, source, prompt, kind, request_key, session_id, requirements
            )

    def submit_in_transaction(
        self, db, title, owner, source, prompt, kind, request_key, session_id=None, requirements=()
    ):
        """Insert an ordinary request inside an integration's existing atomic transaction."""
        requirements = capabilities.normalize(requirements)
        previous = db.execute("SELECT * FROM jobs WHERE request_key=%s", (request_key,)).fetchone()
        if previous:
            previous_source = db.execute(
                "SELECT source FROM sessions WHERE id=%s", (previous["session"],)
            ).fetchone()["source"]
            same_target = (
                previous["session"] == session_id if session_id else previous_source == source
            )
            previous_requirements = self.job_requirements(db, previous["id"])
            if (
                previous["prompt"] != prompt
                or previous["kind"] != kind
                or not same_target
                or previous_requirements != requirements
            ):
                raise Conflict("Request key already used for different input")
            return dict(previous)
        if session_id:
            session = db.execute("SELECT * FROM sessions WHERE id=%s", (session_id,)).fetchone()
        else:
            session = db.execute("SELECT * FROM sessions WHERE source=%s", (source,)).fetchone()
            if not session:
                session = self.create_session_in_transaction(db, title, owner, source)
        if not session or session["state"] != "open":
            raise Conflict("Session missing or closed; reopen it before submitting")
        session_access.require_actor_submission(db, session["id"], owner)
        if db.execute(
            "SELECT 1 FROM jobs WHERE session=%s AND state='interrupted'", (session["id"],)
        ).fetchone():
            raise Conflict("Wait for the owning worker to recover this session")
        job_id = uuid.uuid4().hex
        db.execute(
            "INSERT INTO jobs(id,session,prompt,kind,request_key,requester,created) VALUES(%s,%s,%s,%s,%s,%s,%s)",
            (job_id, session["id"], prompt, kind, request_key, owner, time.time()),
        )
        for capability in requirements:
            db.execute(
                "INSERT INTO job_requirements(job,capability) VALUES(%s,%s)", (job_id, capability)
            )
        dispatch_store.enqueue(db, job_id)
        self.add_event(db, session["id"], "Request queued", job_id)
        return dict(db.execute("SELECT * FROM jobs WHERE id=%s", (job_id,)).fetchone())

    @staticmethod
    def job_requirements(db, job):
        return [
            r["capability"]
            for r in db.execute(
                "SELECT capability FROM job_requirements WHERE job=%s ORDER BY capability", (job,)
            )
        ]

    def snapshot(self, *, session_limit=None, selected="", history_limit=20):
        with self.read() as db:
            selected_jobs = None
            if session_limit is not None:
                selected_jobs = db.execute(
                    "WITH selected_ids AS ((SELECT DISTINCT ON (j.session) j.id FROM jobs j JOIN "
                    "(SELECT id FROM sessions ORDER BY created DESC,id DESC LIMIT %s) s ON s.id=j.session "
                    "ORDER BY j.session,j.rowid DESC) UNION "
                    "(SELECT id FROM jobs WHERE session=%s ORDER BY rowid DESC LIMIT %s)) "
                    "SELECT j.* FROM selected_ids s JOIN jobs j ON j.id=s.id ORDER BY j.created,j.rowid",
                    (session_limit, selected, history_limit),
                ).fetchall()
            session_query = (
                "SELECT id FROM sessions"
                if session_limit is None
                else (
                    "(SELECT id FROM sessions ORDER BY created DESC,id DESC LIMIT %s) "
                    "UNION (SELECT id FROM sessions WHERE id=%s)"
                )
            )
            session_parameters = () if session_limit is None else (session_limit, selected)
            requirements, worker_labels = {}, {}
            for row in db.execute(
                "SELECT job,capability FROM job_requirements "
                "WHERE (%s::text[] IS NULL OR job=ANY(%s)) ORDER BY capability",
                (None if selected_jobs is None else [r["id"] for r in selected_jobs],) * 2,
            ):
                requirements.setdefault(row["job"], []).append(row["capability"])
            for row in db.execute(
                "SELECT worker,capability FROM worker_capabilities ORDER BY capability"
            ):
                worker_labels.setdefault(row["worker"], []).append(row["capability"])
            return {
                "sessions": [
                    dict(r)
                    for r in db.execute(
                        "WITH selected_sessions AS (" + session_query + ") "
                        "SELECT s.*,COALESCE(l.pr_url,'') AS pr_url,COALESCE(l.build<>'',false) AS preview_available,EXISTS(SELECT 1 FROM jobs j WHERE j.session=s.id AND j.state IN ('queued','assigned','running','cancelling','interrupted')) AS preview_busy FROM selected_sessions picked JOIN sessions s ON s.id=picked.id LEFT JOIN session_lifecycle l ON l.session=s.id ORDER BY s.created",
                        session_parameters,
                    )
                ],
                "jobs": [
                    dict(r)
                    | {
                        "state": "interrupted"
                        if r["state"] in ("running", "cancelling") and r["deadline"] < time.time()
                        else r["state"],
                        "requirements": requirements.get(r["id"], []),
                    }
                    for r in (
                        selected_jobs
                        if selected_jobs is not None
                        else db.execute("SELECT * FROM jobs ORDER BY created,rowid")
                    )
                ],
                "workers": [
                    dict(r)
                    | {
                        "capabilities": worker_labels.get(r["id"], []),
                        "draining": bool(r["draining"]),
                        "registered": bool(r["registered"]),
                        "revoked": bool(r["revoked"]),
                    }
                    for r in db.execute(
                        "SELECT w.*,COALESCE(c.draining,0) AS draining, "
                        "CASE WHEN g.worker IS NULL THEN 0 ELSE 1 END AS registered, "
                        "COALESCE(1-g.enabled,0) AS revoked, k.sessions AS max_active_sessions FROM workers w "
                        "LEFT JOIN worker_controls c ON c.worker=w.id "
                        "LEFT JOIN worker_capacity k ON k.worker=w.id "
                        "LEFT JOIN worker_names g ON g.worker=w.id ORDER BY w.id"
                    )
                ],
                "proofs": [
                    dict(r)
                    for r in db.execute(
                        "SELECT * FROM proofs WHERE (%s::text[] IS NULL OR job=ANY(%s)) ORDER BY created",
                        (None if selected_jobs is None else [r["id"] for r in selected_jobs],) * 2,
                    )
                ],
                "events": [
                    dict(r) for r in db.execute("SELECT * FROM events ORDER BY id DESC LIMIT 300")
                ],
            }

    def set_context(self, session, instructions):
        with self.connect() as db:
            if not db.execute("SELECT 1 FROM sessions WHERE id=%s", (session,)).fetchone():
                raise Conflict("Session not found")
            db.execute(
                "INSERT INTO session_context VALUES(%s,%s) ON CONFLICT(session) DO UPDATE SET instructions=excluded.instructions",
                (session, instructions),
            )

    def context(self, session):
        with self.read() as db:
            row = db.execute(
                "SELECT instructions FROM session_context WHERE session=%s", (session,)
            ).fetchone()
            return row["instructions"] if row else ""

    def worker_status(self, worker):
        with self.read() as db:
            row = db.execute(
                "SELECT w.seen,w.version,w.commit,COALESCE(c.draining,0) AS draining FROM workers w "
                "LEFT JOIN worker_controls c ON c.worker=w.id WHERE w.id=%s",
                (worker,),
            ).fetchone()
            if not row:
                raise Conflict("Worker is not registered")
            now = time.time()
            counts = db.execute(
                "SELECT COUNT(*) FILTER (WHERE state IN ('running','cancelling') AND deadline>=%s) "
                "AS active,COUNT(*) FILTER (WHERE state='interrupted' OR "
                "(state IN ('running','cancelling') AND deadline<%s)) AS interrupted "
                "FROM jobs WHERE worker=%s",
                (now, now, worker),
            ).fetchone()
            return {
                "worker": worker,
                "version": row["version"],
                "commit": row["commit"],
                "seen": row["seen"],
                "online": time.time() - row["seen"] < 15,
                "draining": bool(row["draining"]),
                "active_jobs": counts["active"],
                "interrupted_jobs": counts["interrupted"],
                "reserved_sessions": self.reserved_sessions(db, worker),
                "instance": worker_instances.status(db, worker),
                "capabilities": [
                    r["capability"]
                    for r in db.execute(
                        "SELECT capability FROM worker_capabilities WHERE worker=%s ORDER BY capability",
                        (worker,),
                    )
                ],
            }

    def reserved_sessions(self, db, worker, excluding=""):
        return session_lifecycle.occupied(db, worker, excluding)

    def set_worker_drain(self, worker, draining):
        """Pause new claims without cancelling active work or changing session ownership."""
        with self.connect(worker=worker) as db:
            if not db.execute("SELECT 1 FROM workers WHERE id=%s", (worker,)).fetchone():
                raise Conflict("Worker is not registered")
            db.execute(
                "INSERT INTO worker_controls(worker,draining) VALUES(%s,%s) "
                "ON CONFLICT(worker) DO UPDATE SET draining=excluded.draining",
                (worker, int(draining)),
            )

    def register_worker(self, worker):
        """Register an operational name; enrollment separately provisions its credential."""
        with self.connect() as db:
            if db.execute("SELECT 1 FROM worker_names WHERE worker=%s", (worker,)).fetchone():
                raise Conflict("Worker name is already registered")
            db.execute(
                "INSERT INTO workers(id,seen,detail) VALUES(%s,%s,%s) ON CONFLICT(id) DO NOTHING",
                (worker, 0, "Registered; awaiting connection"),
            )
            db.execute("INSERT INTO worker_names(worker) VALUES(%s)", (worker,))
            db.execute(
                "INSERT INTO worker_controls(worker,draining) VALUES(%s,1) "
                "ON CONFLICT(worker) DO UPDATE SET draining=1",
                (worker,),
            )

    def worker_enabled(self, worker):
        with self.read() as db:
            return bool(
                db.execute(
                    "SELECT 1 FROM worker_names WHERE worker=%s AND enabled=1", (worker,)
                ).fetchone()
            )

    def revoke_worker(self, worker):
        try:
            device_credentials.revoke(self, worker)
        except device_credentials.Rejected as error:
            raise Conflict(str(error)) from None

    def enable_worker(self, worker):
        """Restore a registered name while keeping new work administratively drained."""
        with self.connect() as db:
            if not db.execute("SELECT 1 FROM worker_names WHERE worker=%s", (worker,)).fetchone():
                raise Conflict("Worker is not registered")
            db.execute("UPDATE worker_names SET enabled=1 WHERE worker=%s", (worker,))
            db.execute(
                "INSERT INTO worker_controls(worker,draining) VALUES(%s,1) "
                "ON CONFLICT(worker) DO UPDATE SET draining=1",
                (worker,),
            )

    def presence(
        self,
        worker,
        detail,
        kinds=("diagnostic", "agent"),
        *,
        max_active_sessions=1,
        admitted=False,
        capability_labels=(),
        version="unknown",
        commit="",
    ):
        labels = capabilities.normalize(capability_labels)
        if type(admitted) is not bool:
            raise ValueError("Worker admission must be boolean")
        if type(max_active_sessions) is not int or not 1 <= max_active_sessions <= 8:
            raise ValueError("Worker session capacity must be an integer from 1 to 8")
        if not kinds or any(kind not in ("diagnostic", "agent", "publish") for kind in kinds):
            raise ValueError("Worker must advertise supported job kinds")
        with self.connect(worker=worker) as db:
            self.expire(db, worker)
            db.execute(
                "INSERT INTO workers(id,seen,detail,version,commit) VALUES(%s,%s,%s,%s,%s) ON CONFLICT(id) "
                "DO UPDATE SET seen=excluded.seen,detail=excluded.detail,version=excluded.version,commit=excluded.commit",
                (worker, time.time(), detail, version, commit),
            )
            db.execute(
                "INSERT INTO worker_capacity(worker,sessions) VALUES(%s,%s) ON CONFLICT(worker) "
                "DO UPDATE SET sessions=excluded.sessions WHERE worker_capacity.sessions<>excluded.sessions",
                (worker, max_active_sessions),
            )
            previous = [
                row["capability"]
                for row in db.execute(
                    "SELECT capability FROM worker_capabilities WHERE worker=%s ORDER BY capability",
                    (worker,),
                )
            ]
            if labels != previous:
                db.execute("DELETE FROM worker_capabilities WHERE worker=%s", (worker,))
                for label in labels:
                    db.execute("INSERT INTO worker_capabilities VALUES(%s,%s)", (worker, label))
                db.execute("SELECT wake_scheduler()")
            previous_kinds = [
                row["kind"]
                for row in db.execute(
                    "SELECT kind FROM worker_kinds WHERE worker=%s ORDER BY kind", (worker,)
                )
            ]
            if sorted(set(kinds)) != previous_kinds:
                db.execute("DELETE FROM worker_kinds WHERE worker=%s", (worker,))
                for kind in sorted(set(kinds)):
                    db.execute("INSERT INTO worker_kinds VALUES(%s,%s)", (worker, kind))
                db.execute("SELECT wake_scheduler()")
            # Only the idle main worker loop admits another assignment. Heartbeats
            # and completion do not reopen admission before native finalization.
            db.execute(
                "UPDATE workers SET admitted=%s AND NOT EXISTS(SELECT 1 FROM jobs "
                "WHERE worker=%s AND state IN ('running','cancelling','interrupted')) WHERE id=%s",
                (admitted, worker, worker),
            )

    def assign(self, worker):
        """The coordinator chooses a Mac; no execution is started by assignment."""
        with self.connect(worker=worker) as db:
            self.expire(db, worker)
            ready = db.execute(
                "SELECT w.id FROM workers w JOIN worker_names n ON n.worker=w.id "
                "JOIN worker_instances i ON i.worker=w.id WHERE w.id=%s AND n.enabled=1 "
                "AND w.admitted AND w.seen>=%s AND i.deadline>EXTRACT(EPOCH FROM clock_timestamp())",
                (worker, time.time() - 15),
            ).fetchone()
            if not ready:
                return None
            kinds = [
                row["kind"]
                for row in db.execute(
                    "SELECT kind FROM worker_kinds WHERE worker=%s ORDER BY kind", (worker,)
                )
            ]
            if not kinds:
                raise failures.InvariantViolation("Ready worker has no advertised job kinds")
            capacity = db.execute(
                "SELECT sessions FROM worker_capacity WHERE worker=%s", (worker,)
            ).fetchone()
            reserved = self.reserved_sessions(db, worker)
            limit = capacity["sessions"] if capacity else 1
            if reserved > limit:
                return None
            room = reserved < limit
            controls = db.execute(
                "SELECT draining FROM worker_controls WHERE worker=%s", (worker,)
            ).fetchone()
            if controls and controls["draining"]:
                return None
            # No automatic retry: a disconnected agent might still be editing files.
            if db.execute(
                "SELECT 1 FROM jobs WHERE worker=%s AND state IN "
                "('assigned','running','cancelling','interrupted')",
                (worker,),
            ).fetchone():
                return None
            kinds_sql = ",".join("%s" for _ in kinds)
            row = db.execute(
                "SELECT j.* FROM jobs j JOIN sessions s ON s.id=j.session "
                "WHERE j.state='queued' AND s.state='open' AND (s.worker=%s OR s.worker IS NULL) AND (%s=1 OR EXISTS (SELECT 1 FROM preview_requests p WHERE p.session=s.id AND p.state IN ('starting','active'))) "
                f"AND j.kind IN ({kinds_sql}) "
                "AND NOT EXISTS (SELECT 1 FROM job_requirements required WHERE required.job=j.id "
                "AND NOT EXISTS (SELECT 1 FROM worker_capabilities available WHERE available.worker=%s "
                "AND available.capability=required.capability)) "
                "AND NOT EXISTS (SELECT 1 FROM jobs other WHERE other.session=j.session "
                "AND other.state IN ('assigned','running','cancelling','interrupted')) "
                "AND NOT EXISTS (SELECT 1 FROM jobs earlier WHERE earlier.session=j.session "
                "AND earlier.state='queued' AND (earlier.created,earlier.rowid)<(j.created,j.rowid)) "
                "ORDER BY j.created,j.rowid LIMIT 1 FOR UPDATE OF s,j SKIP LOCKED",
                (worker, int(room), *kinds, worker),
            ).fetchone()
            if not row:
                return None
            db.execute("UPDATE sessions SET worker=%s WHERE id=%s", (worker, row["session"]))
            db.execute(
                "UPDATE jobs SET state='assigned',worker=%s,lease=%s,deadline=%s WHERE id=%s",
                (worker, uuid.uuid4().hex, 0, row["id"]),
            )
            self.add_event(db, row["session"], f"Assigned to {worker}", row["id"])
            claimed = dict(db.execute("SELECT * FROM jobs WHERE id=%s", (row["id"],)).fetchone())
            assignment = github_sessions.require(
                db, row["session"], self.repository_config.repository
            )
            return claimed | {
                "repository": assignment["repository"],
                "branch": assignment["branch"],
            }

    def assignment(self, worker, fence):
        """Fetch the same durable assignment; fetching never starts an execution."""
        if worker != fence.worker:
            raise worker_instances.Lost("worker_instance_mismatch")
        with worker_instances.scope(self, fence), self.read() as db:
            row = db.execute(
                "SELECT * FROM jobs WHERE worker=%s AND state IN "
                "('assigned','running','cancelling','interrupted')",
                (worker,),
            ).fetchone()
            if row is None:
                return None
            if row["state"] != "assigned" and (row["start_run"], row["start_epoch"]) != (
                fence.run,
                fence.epoch,
            ):
                return None  # An older process requires explicit recovery, never replay.
            binding = github_sessions.require(db, row["session"], self.repository_config.repository)
            return dict(row, repository=binding["repository"], branch=binding["branch"])

    def start_assignment(self, job, worker, lease, fence):
        """Called only after the Mac saves its pre-launch journal. Retry is idempotent."""
        if worker != fence.worker:
            raise worker_instances.Lost("worker_instance_mismatch")
        with worker_instances.scope(self, fence), self.connect(worker=worker) as db:
            db.execute("SELECT id FROM jobs WHERE id=%s FOR UPDATE", (job,))
            row = self.owned_job(db, job, worker, lease)
            if row["state"] in ("succeeded", "failed", "cancelled"):
                return {"state": row["state"]}
            if row["state"] != "assigned" and (row["start_run"], row["start_epoch"]) != (
                fence.run,
                fence.epoch,
            ):
                raise Conflict("An older execution requires recovery")
            session = db.execute(
                "SELECT state FROM sessions WHERE id=%s", (row["session"],)
            ).fetchone()
            if row["cancel_requested"] or session["state"] != "open":
                if row["state"] != "assigned":
                    return {"state": "cancelling"}
                db.execute(
                    "UPDATE jobs SET state='cancelled',cancel_requested=TRUE WHERE id=%s", (job,)
                )
                return {"state": "cancelled"}
            if row["state"] == "assigned":
                ready = db.execute(
                    "SELECT w.admitted,COALESCE(c.draining,0) AS draining FROM workers w "
                    "LEFT JOIN worker_controls c ON c.worker=w.id WHERE w.id=%s",
                    (worker,),
                ).fetchone()
                if not ready["admitted"] or ready["draining"]:
                    return {"state": "assigned"}
            elif row["state"] not in ("running", "interrupted"):
                raise Conflict("Assignment is not eligible to start")
            db.execute(
                "UPDATE jobs SET state='running',start_run=%s,start_epoch=%s,deadline=%s WHERE id=%s",
                (fence.run, fence.epoch, time.time() + self.lease_seconds, job),
            )
            db.execute("UPDATE workers SET admitted=FALSE WHERE id=%s", (worker,))
            return {"state": "running"}

    def owned_job(self, db, job_id, worker, lease):
        row = db.execute("SELECT * FROM jobs WHERE id=%s", (job_id,)).fetchone()
        if not row or row["worker"] != worker or row["lease"] != lease:
            raise Conflict("Job ownership lost")
        return row

    def heartbeat(self, job_id, worker, lease):
        with self.connect(worker=worker) as db:
            self.expire(db, worker)
            row = self.owned_job(db, job_id, worker, lease)
            if row["state"] == "interrupted":
                # The same live fenced process may reconnect; this never starts work.
                cancelled = self.stop_request(job_id, worker, lease)["cancel"]
                row = dict(row, state="cancelling" if cancelled else "running")
                db.execute("UPDATE jobs SET state=%s WHERE id=%s", (row["state"], job_id))
            if row["state"] not in ("running", "cancelling"):
                raise Conflict("Job no longer active; coordinator writes are fenced")
            db.execute("UPDATE workers SET seen=%s WHERE id=%s", (time.time(), worker))
            db.execute(
                "UPDATE jobs SET deadline=%s WHERE id=%s",
                (time.time() + self.lease_seconds, job_id),
            )
            return {"cancel": row["state"] == "cancelling"}

    def stop_request(self, job_id, worker, lease):
        """Read explicit cancellation with job identity, without renewing any lease."""
        with self.read() as db:
            row = self.owned_job(db, job_id, worker, lease)
            session = db.execute(
                "SELECT state FROM sessions WHERE id=%s", (row["session"],)
            ).fetchone()
            return {"cancel": row["cancel_requested"] or session["state"] != "open"}

    def publishing_job(self, job_id, worker, lease, kind, *, allow_completed=False):
        """Authorize external writes only while the correct job owns a live lease."""
        with self.connect(worker=worker) as db:
            self.expire(db, worker)
            row = self.owned_job(db, job_id, worker, lease)
            session = db.execute("SELECT * FROM sessions WHERE id=%s", (row["session"],)).fetchone()
            kinds = (kind,) if isinstance(kind, str) else kind
            eligible = row["state"] == "running" or (
                allow_completed
                and row["kind"] == "agent"
                and row["state"] in ("succeeded", "failed")
            )
            if not eligible or row["kind"] not in kinds or session["state"] != "open":
                raise Conflict("Publishing requires an active, uncancelled session job")
            return dict(row)

    @staticmethod
    def publication_agent(db, session, publishing):
        return db.execute(
            "SELECT a.* FROM jobs a JOIN jobs p ON p.id=%s WHERE a.session=%s AND a.kind='agent' "
            "AND (a.created,a.rowid)<(p.created,p.rowid) ORDER BY a.created DESC,a.rowid DESC LIMIT 1",
            (publishing, session),
        ).fetchone()

    def publication_context(self, session, publishing):
        with self.read() as db:
            row = db.execute("SELECT * FROM sessions WHERE id=%s", (session,)).fetchone()
            agent = self.publication_agent(db, session, publishing)
            if not row or not agent:
                raise Conflict("A feature draft requires an agent task in this session")
            if agent["state"] not in ("succeeded", "failed", "cancelled"):
                raise Conflict("Finish the latest agent task before attaching its proof")
            return {"proof_job": agent["id"]}

    def register_proof(self, publish_job, worker, lease, proof_job, name, sha, size):
        publishing = self.publishing_job(
            publish_job, worker, lease, ("publish", "agent"), allow_completed=True
        )
        with self.connect(worker=worker) as db:
            expected = self.proof_source(db, publishing, proof_job)
            if expected != proof_job:
                raise Conflict("Proof must belong to an eligible agent task in this session")
            identity = uuid.uuid5(uuid.NAMESPACE_URL, f"{proof_job}/{name}/{sha}").hex
            db.execute(
                "INSERT INTO proofs(id,session,job,name,sha256,size,created) VALUES(%s,%s,%s,%s,%s,%s,%s) "
                "ON CONFLICT(id) DO NOTHING",
                (identity, publishing["session"], proof_job, name, sha, size, time.time()),
            )
            return dict(db.execute("SELECT * FROM proofs WHERE id=%s", (identity,)).fetchone())

    def proof_for_publish(self, job, worker, lease, identity):
        publishing = self.publishing_job(
            job, worker, lease, ("publish", "agent"), allow_completed=True
        )
        with self.connect(worker=worker) as db:
            proof = db.execute("SELECT * FROM proofs WHERE id=%s", (identity,)).fetchone()
            expected = self.proof_source(db, publishing, proof["job"] if proof else None)
            if not proof or proof["session"] != publishing["session"] or proof["job"] != expected:
                raise Conflict("Proof does not belong to this publication")
            return dict(proof)

    def proof_source(self, db, publishing, requested=None):
        if requested is None:
            latest = self.publication_agent(db, publishing["session"], publishing["id"])
            requested = (
                publishing["id"]
                if publishing["kind"] == "agent"
                else (latest["id"] if latest else None)
            )
        previous = db.execute(
            "SELECT a.* FROM jobs a JOIN jobs p ON p.id=%s WHERE a.id=%s "
            "AND a.session=p.session AND a.kind='agent' "
            "AND (a.created,a.rowid)<=(p.created,p.rowid)",
            (publishing["id"], requested),
        ).fetchone()
        if previous and (
            previous["id"] == publishing["id"]
            or previous["state"] in ("succeeded", "failed", "cancelled")
        ):
            return previous["id"]
        return None

    def proof_uploaded(self, identity, url):
        # Persist the outcome of an already completed external upload even if its
        # lease was cancelled while GCS accepted the bytes. This grants no write.
        with self.connect(resource=f"proof:{identity}") as db:
            db.execute("UPDATE proofs SET url=%s,state='uploaded' WHERE id=%s", (url, identity))

    def proof_attached(self, identity, number, comment_url):
        with self.connect(resource=f"proof:{identity}") as db:
            db.execute(
                "UPDATE proofs SET state='attached',pr_number=%s,comment_url=%s WHERE id=%s",
                (number, comment_url, identity),
            )

    def finish(
        self,
        job_id,
        worker,
        lease,
        state,
        result,
        *,
        simulator_active=False,
        enrichment_pending=False,
        summary="",
        summary_outcome="",
    ):
        result = result.replace("\x00", "")
        with self.connect(worker=worker) as db:
            self.expire(db, worker)
            row = self.owned_job(db, job_id, worker, lease)
            if row["state"] in ("succeeded", "failed", "cancelled"):
                return
            if row["state"] not in ("running", "cancelling"):
                raise Conflict("Job no longer active")
            if row["state"] == "cancelling":
                state = "cancelled"
            if simulator_active:
                now = time.time()
                db.execute(
                    "INSERT INTO preview_requests VALUES(%s,%s,'stopping',%s,'') "
                    "ON CONFLICT(session) DO UPDATE SET state=CASE WHEN preview_requests.keep_until>%s "
                    "THEN 'active' ELSE 'stopping' END",
                    (row["session"], now, now, now),
                )
            db.execute(
                "UPDATE jobs SET state=%s,result=%s,summary=%s,summary_outcome=%s, "
                "enrichment_pending=%s WHERE id=%s",
                (
                    state,
                    result,
                    summary if state != "cancelled" else "",
                    summary_outcome
                    if state != "cancelled"
                    and summary
                    and summary_outcome in ("completed", "needs_input", "incomplete")
                    else "",
                    bool(
                        enrichment_pending
                        and row["kind"] == "agent"
                        and state in ("succeeded", "failed")
                    ),
                    job_id,
                ),
            )
            self.add_event(db, row["session"], f"Job {state}: {result}", job_id)

    def enrich(
        self, job_id, worker, lease, result, summary="", summary_outcome="", *, pending=False
    ):
        with self.connect(worker=worker) as db:
            row = self.owned_job(db, job_id, worker, lease)
            session = db.execute(
                "SELECT state FROM sessions WHERE id=%s", (row["session"],)
            ).fetchone()
            if (
                row["state"] not in ("succeeded", "failed")
                or row["kind"] != "agent"
                or session["state"] != "open"
            ):
                raise Conflict("Only finished, uncancelled agent work can be enriched")
            db.execute(
                "UPDATE jobs SET result=%s,summary=%s,summary_outcome=%s,enrichment_pending=%s WHERE id=%s",
                (
                    result.replace("\x00", ""),
                    summary,
                    summary_outcome
                    if summary and summary_outcome in ("completed", "needs_input", "incomplete")
                    else "",
                    pending,
                    job_id,
                ),
            )

    def reconcile_completion(self, job_id, worker, lease):
        """Reauthorize delivery of a saved result, never execution of the agent."""
        with self.connect(worker=worker) as db:
            db.execute("SELECT id FROM jobs WHERE id=%s FOR UPDATE", (job_id,))
            row = self.owned_job(db, job_id, worker, lease)
            if row["state"] in ("succeeded", "failed", "cancelled"):
                return {"state": row["state"]}
            if row["state"] == "assigned":
                return {"state": "assigned"}
            session = db.execute(
                "SELECT state FROM sessions WHERE id=%s", (row["session"],)
            ).fetchone()
            if row["state"] not in ("running", "cancelling", "interrupted"):
                raise Conflict("Job is not awaiting completion")
            cancelled = row["cancel_requested"]
            state = (
                "cancelling"
                if cancelled or row["state"] == "cancelling" or session["state"] != "open"
                else "running"
            )
            db.execute(
                "UPDATE jobs SET state=%s,deadline=%s WHERE id=%s",
                (state, time.time() + self.lease_seconds, job_id),
            )
            return {"state": state}

    def recover(self, worker):
        """Called only after the worker holds its lock and has stopped old process groups."""
        with self.connect(worker=worker) as db:
            for row in db.execute(
                "SELECT * FROM jobs WHERE worker=%s AND state IN "
                "('running','cancelling','interrupted')",
                (worker,),
            ).fetchall():
                db.execute(
                    "UPDATE jobs SET state='cancelled',cancel_requested=TRUE,result='Interrupted; submit a follow-up' "
                    "WHERE id=%s",
                    (row["id"],),
                )
                self.add_event(
                    db, row["session"], "Worker recovered; worktree preserved", row["id"]
                )

    def cancel(self, job_id):
        with self.read() as db:
            job = db.execute("SELECT worker FROM jobs WHERE id=%s", (job_id,)).fetchone()
        # An assigned job never changes worker. Unassigned work still needs to
        # exclude assignment until cancellation commits.
        with self.connect(worker=job["worker"] if job else None) as db:
            self.cancel_in_transaction(db, job_id)

    def cancel_in_transaction(self, db, job_id):
        """Request cancellation once while keeping permission checks in the same transaction."""
        row = db.execute(
            "UPDATE jobs SET cancel_requested=TRUE,state=CASE WHEN state IN ('queued','assigned') THEN 'cancelled' "
            "WHEN state='interrupted' THEN 'interrupted' "
            "ELSE 'cancelling' END WHERE id=%s AND state IN "
            "('queued','assigned','running','interrupted') RETURNING session",
            (job_id,),
        ).fetchone()
        if row:
            self.add_event(db, row["session"], "Cancellation requested", job_id)
        return row is not None

    def set_session_state(self, session_id, state):
        with self.connect() as db:
            session = db.execute("SELECT * FROM sessions WHERE id=%s", (session_id,)).fetchone()
            if not session:
                raise Conflict("Session not found")
            if session["state"] == "expired":
                raise Conflict("This session has expired.")
            db.execute("UPDATE sessions SET state=%s WHERE id=%s", (state, session_id))
            if state == "closed":
                db.execute(
                    "UPDATE jobs SET enrichment_pending=FALSE WHERE session=%s", (session_id,)
                )
                db.execute(
                    "UPDATE jobs SET cancel_requested=CASE WHEN state IN ('queued','assigned','running','cancelling','interrupted') THEN TRUE ELSE cancel_requested END,state=CASE WHEN state IN ('queued','assigned') THEN 'cancelled' "
                    "WHEN state='running' THEN 'cancelling' ELSE state END WHERE session=%s",
                    (session_id,),
                )
            self.add_event(db, session_id, f"Session {state}; source work preserved")

    def enqueue_action(self, session, action):
        with self.connect(worker=session_lifecycle.session_worker(self, session=session)) as db:
            row = db.execute("SELECT * FROM sessions WHERE id=%s", (session,)).fetchone()
            if not row or row["state"] != "open" or not row["worker"]:
                raise Conflict("Preview session unavailable")
            if (
                db.execute(
                    "SELECT COUNT(*) AS n FROM actions WHERE session=%s", (session,)
                ).fetchone()["n"]
                >= 20
            ):
                raise Conflict("Too many pending inputs")
            db.execute(
                "INSERT INTO actions(session,payload) VALUES(%s,%s)", (session, json.dumps(action))
            )

    def preview_poll(self, worker, *, consume_actions=True):
        with self.connect(worker=worker) as db:
            sessions = [
                dict(r) for r in db.execute("SELECT * FROM sessions WHERE worker=%s", (worker,))
            ]
            if not consume_actions:
                return {"sessions": sessions, "actions": []}
            actions = [
                dict(r)
                for r in db.execute(
                    "SELECT a.* FROM actions a JOIN sessions s ON s.id=a.session WHERE s.worker=%s "
                    "AND s.state='open' ORDER BY a.id",
                    (worker,),
                )
            ]
            # Inputs are at-most-once; replaying a tap after network failure is unsafe.
            db.execute(
                "DELETE FROM actions WHERE session IN (SELECT id FROM sessions WHERE worker=%s)",
                (worker,),
            )
            return {"sessions": sessions, "actions": actions}
