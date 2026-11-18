"""Transactional dispatch notifications; database job leases authorize execution."""

import dataclasses
import json
import re
import time
import uuid


@dataclasses.dataclass(frozen=True)
class Event:
    job: str
    session: str

    def __post_init__(self):
        if (
            not isinstance(self.job, str)
            or not re.fullmatch(r"[a-f0-9]{32}", self.job)
            or not isinstance(self.session, str)
            or not re.fullmatch(r"[a-f0-9]{32}", self.session)
        ):
            raise ValueError("Invalid dispatch notification")

    def encode(self):
        return json.dumps(dataclasses.asdict(self) | {"version": 1}, separators=(",", ":")).encode()

    @classmethod
    def decode(cls, data):
        try:
            if not isinstance(data, bytes) or len(data) > 1024:
                raise ValueError()
            values = json.loads(data)
            if (
                not isinstance(values, dict)
                or set(values) != {"job", "session", "version"}
                or type(values["version"]) is not int
                or values.pop("version") != 1
            ):
                raise ValueError()
            return cls(**values)
        except (TypeError, ValueError):
            raise ValueError("Invalid dispatch notification") from None


def enqueue(connection, job):
    """Call in the request transaction, after inserting its job."""
    connection.execute("INSERT INTO dispatch_outbox(job) VALUES(%s)", (job,))


@dataclasses.dataclass(frozen=True)
class Publication:
    event: Event
    lease: str


class Outbox:
    """Short fenced database transactions around retryable external publication."""

    def __init__(self, store):
        self.store = store

    def recover(self):
        """Validate durable state and wake scheduling after startup or reconnect.

        Called on publisher startup/reconnect. Missing entries and contradictory
        ownership are errors, never data reconstructed by a periodic sweep.
        """
        with self.store.connect(resource="dispatch-recovery") as connection:
            connection.execute(
                "SELECT require_job_integrity(id) FROM jobs "
                "WHERE state IN ('queued','assigned','running','cancelling','interrupted')"
            )
            connection.execute("SELECT wake_scheduler()")

    def expire_due(self):
        """Coordinate due job leases with each worker's heartbeat transaction."""
        with self.store.read() as connection:
            workers = connection.execute(
                "SELECT worker FROM jobs WHERE state IN ('running','cancelling') "
                "AND deadline<%s GROUP BY worker ORDER BY MIN(deadline) LIMIT 100",
                (time.time(),),
            ).fetchall()
        for row in workers:
            with self.store.connect(worker=row["worker"]) as connection:
                self.store.expire(connection, row["worker"])

    def claim(self, *, now=None):
        now = time.time() if now is None else now
        with self.store.connect(resource="dispatch-outbox") as db:
            row = db.execute(
                "SELECT d.*,j.session FROM dispatch_outbox d JOIN jobs j ON j.id=d.job "
                "JOIN sessions s ON s.id=j.session WHERE d.published_at=0 "
                "AND d.deadline<=%s AND d.retry_at<=%s AND j.state='queued' AND s.state='open' "
                "ORDER BY j.created,j.rowid "
                "LIMIT 1 FOR UPDATE OF d SKIP LOCKED",
                (now, now),
            ).fetchone()
            if not row:
                return None
            lease = uuid.uuid4().hex
            db.execute(
                "UPDATE dispatch_outbox SET lease=%s,deadline=%s WHERE job=%s",
                (lease, now + 45, row["job"]),
            )
            return Publication(Event(row["job"], row["session"]), lease)

    def complete(self, publication, *, now=None, failed=False):
        now = time.time() if now is None else now
        with self.store.connect(resource="dispatch-outbox") as db:
            return bool(
                db.execute(
                    "UPDATE dispatch_outbox SET published_at=%s,retry_at=%s,lease='',deadline=0 "
                    "WHERE job=%s AND lease=%s AND deadline>%s",
                    (
                        0 if failed else now,
                        now + 5 if failed else 0,
                        publication.event.job,
                        publication.lease,
                        now,
                    ),
                ).rowcount
            )
