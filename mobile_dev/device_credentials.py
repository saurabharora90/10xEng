"""Durable per-Mac credentials and single-use enrollment, without Google keys."""

import contextlib
import hashlib
import re
import secrets

from mobile_dev import worker_instances


class Rejected(RuntimeError):
    """Safe to report without echoing a credential or database error."""


def new_token():
    """Generate locally before enrollment so a lost response cannot lose the key."""
    return "mdw_" + secrets.token_urlsafe(32)


def _hash(value, prefix):
    if not isinstance(value, str) or not re.fullmatch(prefix + r"[A-Za-z0-9_-]{43}", value):
        raise Rejected("Invalid device credential")
    return hashlib.sha256(value.encode()).hexdigest()


def _worker(connection, worker):
    if (
        not isinstance(worker, str)
        or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", worker)
        or not connection.execute(
            "SELECT 1 FROM worker_names WHERE worker=%s", (worker,)
        ).fetchone()
    ):
        raise Rejected("Registered worker required")


def _ready(connection, worker):
    row = connection.execute(
        "SELECT draining FROM worker_controls WHERE worker=%s", (worker,)
    ).fetchone()
    instance = connection.execute(
        "SELECT deadline FROM worker_instances WHERE worker=%s", (worker,)
    ).fetchone()
    if (
        not row
        or not row["draining"]
        or (instance and instance["deadline"] > worker_instances.now(connection))
    ):
        raise Rejected("Drain and stop the worker before enrollment")


def issue(store, worker, *, ttl=600):
    """Administrator operation; each issue supersedes the previous ticket."""
    if type(ttl) is not int or not 60 <= ttl <= 1800:
        raise ValueError("Enrollment lifetime must be between 60 and 1800 seconds")
    ticket = "mde_" + secrets.token_urlsafe(32)
    with store.connect() as connection:
        _worker(connection, worker)
        _ready(connection, worker)
        expires = float(worker_instances.now(connection)) + ttl
        connection.execute(
            "INSERT INTO device_enrollments(worker,ticket_hash,expires,consumed_hash) VALUES(%s,%s,%s,'') "
            "ON CONFLICT(worker) DO UPDATE SET ticket_hash=excluded.ticket_hash,"
            "expires=excluded.expires,consumed_hash=''",
            (worker, _hash(ticket, "mde_"), expires),
        )
    return {"worker": worker, "ticket": ticket, "expires": expires}


def enroll(store, ticket, token, *, expected_worker):
    """Exchange a ticket for a client-persisted token; identical retries are safe."""
    ticket_hash, token_hash = _hash(ticket, "mde_"), _hash(token, "mdw_")
    with store.connect() as connection:
        enrollment = connection.execute(
            "SELECT * FROM device_enrollments WHERE ticket_hash=%s AND worker=%s",
            (ticket_hash, expected_worker),
        ).fetchone()
        if not enrollment:
            raise Rejected("Enrollment ticket is invalid or expired")
        worker = enrollment["worker"]
        current = connection.execute(
            "SELECT * FROM device_credentials WHERE worker=%s", (worker,)
        ).fetchone()
        if enrollment["consumed_hash"]:
            if (
                enrollment["consumed_hash"] == token_hash
                and current
                and current["token_hash"] == token_hash
                and not current["revoked"]
            ):
                return {"worker": worker, "generation": current["generation"]}
            raise Rejected("Enrollment ticket has already been used")
        if enrollment["expires"] <= worker_instances.now(connection):
            raise Rejected("Enrollment ticket is invalid or expired")
        _ready(connection, worker)
        if connection.execute(
            "SELECT 1 FROM device_credentials WHERE token_hash=%s", (token_hash,)
        ).fetchone():
            raise Rejected("Choose a new device credential for enrollment")
        generation = current["generation"] + 1 if current else 1
        connection.execute(
            "INSERT INTO device_credentials(worker,token_hash,generation,revoked,created) "
            "VALUES(%s,%s,%s,0,%s) ON CONFLICT(worker) DO UPDATE SET token_hash=excluded.token_hash,"
            "generation=excluded.generation,revoked=0,created=excluded.created",
            (worker, token_hash, generation, float(worker_instances.now(connection))),
        )
        connection.execute(
            "UPDATE device_enrollments SET consumed_hash=%s WHERE worker=%s",
            (token_hash, worker),
        )
        connection.execute("UPDATE worker_names SET enabled=1 WHERE worker=%s", (worker,))
        return {"worker": worker, "generation": generation}


def authenticate(store, token, claimed=None, *, connection=None):
    """Bind the bearer credential to one Mac, independent of its supplied name."""
    digest = _hash(token, "mdw_")
    transaction = contextlib.nullcontext(connection) if connection is not None else store.read()
    with transaction as connection:
        assert connection is not None
        row = connection.execute(
            "SELECT c.worker,c.revoked,c.generation,n.enabled FROM device_credentials c "
            "JOIN worker_names n ON n.worker=c.worker WHERE c.token_hash=%s",
            (digest,),
        ).fetchone()
        if (
            not row
            or row["revoked"]
            or not row["enabled"]
            or (claimed is not None and row["worker"] != claimed)
        ):
            raise Rejected("Device authentication required")
        return {"worker": row["worker"], "generation": row["generation"]}


def revoke(store, worker):
    """Revoke the token and fence existing execution without changing affinity."""
    with store.connect() as connection:
        _worker(connection, worker)
        connection.execute("UPDATE device_credentials SET revoked=1 WHERE worker=%s", (worker,))
        connection.execute("UPDATE worker_names SET enabled=0 WHERE worker=%s", (worker,))
        connection.execute("DELETE FROM device_enrollments WHERE worker=%s", (worker,))
        connection.execute(
            "UPDATE worker_instances SET deadline=0,epoch=epoch+1 WHERE worker=%s", (worker,)
        )
        connection.execute(
            "INSERT INTO worker_controls(worker,draining) VALUES(%s,1) "
            "ON CONFLICT(worker) DO UPDATE SET draining=1",
            (worker,),
        )
        connection.execute(
            "UPDATE jobs SET state='cancelling',cancel_requested=TRUE WHERE worker=%s AND state='running'",
            (worker,),
        )
