"""Administrator-approved Mac pairing and observable, paused worker setup."""

import hashlib
import json
import math
import os
import re
import secrets
from pathlib import Path

from mobile_dev import worker_instances

LIFETIME = 1200
MAX_PENDING = 100
CREATION_WINDOW = 600
MAX_CLIENT_CREATIONS = 6
MAX_GLOBAL_CREATIONS = 20


class Rejected(RuntimeError):
    """Safe operator-facing rejection without credential or database details."""


class Throttled(Rejected):
    """New pairing creation exceeded its durable admission budget."""

    def __init__(self, retry_after):
        super().__init__("Too many new pairing requests; wait and rerun the same installer")
        self.retry_after = max(1, math.ceil(retry_after))


def token_hash(token):
    if not isinstance(token, str) or not re.fullmatch(r"mdw_[A-Za-z0-9_-]{43}", token):
        raise Rejected("Invalid pairing credential")
    return hashlib.sha256(token.encode()).hexdigest()


def defaults():
    """Optional deployment-managed profile overrides; never accept client configuration."""
    path = os.environ.get("MOBILE_DEV_BOOTSTRAP_PROFILE_PATH")
    if not path:
        return {}
    try:
        data = json.loads(Path(path).read_text())
        profile = data.get("profile", data)
        if not isinstance(profile, dict):
            raise ValueError()
        # These values belong to the approved identity and the installer, not defaults.
        return {
            key: value
            for key, value in profile.items()
            if key not in ("worker", "server", "worker_token_file")
        }
    except (OSError, ValueError, AttributeError):
        raise Rejected("Coordinator bootstrap profile is invalid") from None


def begin(store, token, hostname, platform="", *, client="local"):
    digest = token_hash(token)
    if (
        not isinstance(hostname, str)
        or not 1 <= len(hostname) <= 120
        or any(ord(char) < 32 for char in hostname)
        or not isinstance(platform, str)
        or len(platform) > 200
        or any(ord(char) < 32 for char in platform)
    ):
        raise Rejected("A valid Mac hostname is required")
    with store.connect() as connection:
        now = float(worker_instances.now(connection))
        row = connection.execute(
            "SELECT code,expires,worker FROM worker_pairings WHERE token_hash=%s", (digest,)
        ).fetchone()
        if row and (row["worker"] or row["expires"] > now):
            return {
                "code": row["code"],
                "expires": row["expires"],
                "approval_url": "/admin#workers",
            }
        if connection.execute(
            "SELECT 1 FROM device_credentials WHERE token_hash=%s", (digest,)
        ).fetchone():
            raise Rejected("This credential is already enrolled")
        client_hash = hashlib.sha256(client.encode()).hexdigest()
        recent = connection.execute(
            "SELECT COUNT(*) AS total, MIN(created) AS first, "
            "COUNT(*) FILTER(WHERE client_hash=%s) AS client_total, "
            "MIN(created) FILTER(WHERE client_hash=%s) AS client_first "
            "FROM worker_pairings WHERE created>%s",
            (client_hash, client_hash, now - CREATION_WINDOW),
        ).fetchone()
        deadlines = []
        if recent["total"] >= MAX_GLOBAL_CREATIONS:
            deadlines.append(recent["first"] + CREATION_WINDOW)
        if recent["client_total"] >= MAX_CLIENT_CREATIONS:
            deadlines.append(recent["client_first"] + CREATION_WINDOW)
        if deadlines:
            raise Throttled(max(deadlines) - now)
        connection.execute(
            "DELETE FROM worker_pairings WHERE worker IS NULL AND expires<=%s", (now,)
        )
        count = connection.execute(
            "SELECT COUNT(*) AS count FROM worker_pairings WHERE worker IS NULL"
        ).fetchone()["count"]
        if count >= MAX_PENDING:
            raise Rejected("Too many pending Macs; ask an administrator to retry later")
        alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
        while True:
            code = "".join(secrets.choice(alphabet) for _ in range(8))
            code = code[:4] + "-" + code[4:]
            if not connection.execute(
                "SELECT 1 FROM worker_pairings WHERE code=%s", (code,)
            ).fetchone():
                break
        expires = now + LIFETIME
        connection.execute(
            "INSERT INTO worker_pairings(token_hash,code,hostname,platform,created,expires,client_hash) VALUES(%s,%s,%s,%s,%s,%s,%s)",
            (digest, code, hostname, platform, now, expires, client_hash),
        )
        return {"code": code, "expires": expires, "approval_url": "/admin#workers"}


def poll(store, token):
    digest = token_hash(token)
    with store.read() as connection:
        row = connection.execute(
            "SELECT p.*,c.token_hash AS credential,c.revoked,n.enabled FROM worker_pairings p "
            "LEFT JOIN device_credentials c ON c.worker=p.worker "
            "LEFT JOIN worker_names n ON n.worker=p.worker WHERE p.token_hash=%s",
            (digest,),
        ).fetchone()
        if not row:
            return {"status": "expired"}
        if row["worker"]:
            if row["credential"] != digest or row["revoked"] or not row["enabled"]:
                raise Rejected("Paired worker credential is no longer active")
            return {"status": "approved", "worker": row["worker"], "profile": defaults()}
        if row["expires"] <= worker_instances.now(connection):
            return {"status": "expired"}
        return {"status": "pending", "code": row["code"], "expires": row["expires"]}


def pending(store):
    with store.read() as connection:
        return [
            dict(row)
            for row in connection.execute(
                "SELECT code,hostname,platform,created,expires FROM worker_pairings "
                "WHERE worker IS NULL AND expires>%s ORDER BY created",
                (float(worker_instances.now(connection)),),
            )
        ]


def approve(store, code, worker):
    if not isinstance(worker, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", worker):
        raise Rejected("Choose a worker name containing letters, numbers, underscores or hyphens")
    defaults()
    with store.connect() as connection:
        row = connection.execute(
            "SELECT * FROM worker_pairings WHERE code=%s FOR UPDATE", (code,)
        ).fetchone()
        if not row or (not row["worker"] and row["expires"] <= worker_instances.now(connection)):
            raise Rejected("Pairing code expired; rerun the installer and confirm the new code")
        if row["worker"]:
            if row["worker"] != worker:
                raise Rejected("Pairing code was already approved for another worker")
            return {"worker": worker}
        if connection.execute("SELECT 1 FROM workers WHERE id=%s", (worker,)).fetchone():
            raise Rejected("Worker name already exists; choose a new name")
        if connection.execute(
            "SELECT 1 FROM device_credentials WHERE token_hash=%s", (row["token_hash"],)
        ).fetchone():
            raise Rejected("Pairing credential is already enrolled")
        now = float(worker_instances.now(connection))
        connection.execute(
            "INSERT INTO workers(id,seen,detail) VALUES(%s,0,'Installing')", (worker,)
        )
        connection.execute("INSERT INTO worker_names(worker) VALUES(%s)", (worker,))
        connection.execute("INSERT INTO worker_controls(worker,draining) VALUES(%s,1)", (worker,))
        connection.execute(
            "INSERT INTO device_credentials(worker,token_hash,generation,revoked,created) VALUES(%s,%s,1,0,%s)",
            (worker, row["token_hash"], now),
        )
        connection.execute("UPDATE worker_pairings SET worker=%s WHERE code=%s", (worker, code))
        connection.execute(
            "INSERT INTO worker_setup(worker,stage,status,detail,updated) VALUES(%s,'Approved','running','Waiting for installer',%s)",
            (worker, now),
        )
    return {"worker": worker}


def setup(store, worker, stage, status, detail="", *, installation="", run=""):
    with store.connect() as connection:
        now = float(worker_instances.now(connection))
        if status == "ready":
            instance = worker_instances.status(connection, worker)
            if (
                not instance
                or not instance["active"]
                or instance["installation"] != installation
                or instance["run"] != run
            ):
                raise Rejected("Setup completion must match the live managed worker")
            previous = connection.execute(
                "SELECT stage,status FROM worker_setup WHERE worker=%s", (worker,)
            ).fetchone()
            if previous and previous["stage"] == stage and previous["status"] == "ready":
                control = connection.execute(
                    "SELECT draining FROM worker_controls WHERE worker=%s", (worker,)
                ).fetchone()
                return {"ok": True, "enabled": bool(control and not control["draining"])}
            control = connection.execute(
                "SELECT draining FROM worker_controls WHERE worker=%s", (worker,)
            ).fetchone()
            active = connection.execute(
                "SELECT 1 FROM jobs WHERE worker=%s AND state IN ('running','cancelling') LIMIT 1",
                (worker,),
            ).fetchone()
            if (
                not instance
                or not instance["active"]
                or not control
                or not control["draining"]
                or active
            ):
                raise Rejected("Worker must be online, paused and idle before completing setup")
            connection.execute("UPDATE worker_controls SET draining=0 WHERE worker=%s", (worker,))
        else:
            # Never let an incomplete or failed installation admit new tasks.
            connection.execute("UPDATE worker_controls SET draining=1 WHERE worker=%s", (worker,))
        connection.execute(
            "INSERT INTO worker_setup(worker,stage,status,detail,updated) VALUES(%s,%s,%s,%s,%s) "
            "ON CONFLICT(worker) DO UPDATE SET stage=excluded.stage,status=excluded.status,detail=excluded.detail,updated=excluded.updated",
            (worker, stage, status, detail, now),
        )
    return {"ok": True, "enabled": status == "ready"}


def progress(store):
    with store.read() as connection:
        return {
            row["worker"]: dict(row) for row in connection.execute("SELECT * FROM worker_setup")
        }
