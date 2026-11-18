"""Operational process fencing for independently authenticated Mac workers."""

import contextlib
import contextvars
import dataclasses
import re

TTL = 60


class Lost(RuntimeError):
    pass


@dataclasses.dataclass(frozen=True)
class Fence:
    worker: str
    run: str
    epoch: int

    @classmethod
    def from_headers(cls, worker, headers):
        run, epoch = headers.get("x-mobile-dev-run", ""), headers.get("x-mobile-dev-epoch", "")
        if not re.fullmatch(r"[a-f0-9]{32}", run) or not re.fullmatch(r"[1-9][0-9]{0,17}", epoch):
            raise Lost("worker_instance_required")
        return cls(worker, run, int(epoch))


CONTEXT = contextvars.ContextVar[tuple[object, Fence] | None]("worker_instance", default=None)


@contextlib.contextmanager
def scope(store, fence):
    token = CONTEXT.set((store, fence))
    try:
        yield
    finally:
        CONTEXT.reset(token)


def now(connection):
    return connection.execute("SELECT EXTRACT(EPOCH FROM clock_timestamp()) AS now").fetchone()[
        "now"
    ]


def check(connection, fence, *, allow_expired=False):
    row = connection.execute(
        "SELECT i.run,i.epoch,i.deadline,n.enabled FROM worker_instances i "
        "JOIN worker_names n ON n.worker=i.worker WHERE i.worker=%s",
        (fence.worker,),
    ).fetchone()
    if (
        not row
        or not row["enabled"]
        or row["run"] != fence.run
        or row["epoch"] != fence.epoch
        or row["deadline"] == 0
        or not allow_expired
        and row["deadline"] <= now(connection)
    ):
        raise Lost("worker_instance_lost")


def guard(store, connection):
    context = CONTEXT.get()
    if context is not None and context[0] is store:
        check(connection, context[1])


def validate(store, fence):
    with scope(store, fence), store.read():
        pass


def status(connection, worker):
    row = connection.execute(
        "SELECT installation,run,epoch,deadline FROM worker_instances WHERE worker=%s", (worker,)
    ).fetchone()
    return dict(row) | {"active": row["deadline"] > now(connection)} if row else None


def acquire(store, worker, installation, run):
    if any(
        not isinstance(value, str) or not re.fullmatch(r"[a-f0-9]{32}", value)
        for value in (installation, run)
    ):
        raise Lost("worker_instance_invalid")
    with store.connect(worker=worker) as connection:
        registered = connection.execute(
            "SELECT enabled FROM worker_names WHERE worker=%s", (worker,)
        ).fetchone()
        if not registered or not registered["enabled"]:
            raise Lost("worker_instance_disabled")
        previous = connection.execute(
            "SELECT * FROM worker_instances WHERE worker=%s", (worker,)
        ).fetchone()
        current = float(now(connection))
        if previous and previous["installation"] != installation:
            raise Lost("worker_state_mismatch")
        if previous and previous["run"] != run and previous["deadline"] > current:
            raise Lost("worker_instance_busy")
        same = previous and previous["run"] == run and previous["deadline"] > current
        epoch = previous["epoch"] if same else previous["epoch"] + 1 if previous else 1
        if not same:
            connection.execute("UPDATE workers SET admitted=FALSE WHERE id=%s", (worker,))
        connection.execute(
            "INSERT INTO worker_instances(worker,installation,run,epoch,deadline) VALUES(%s,%s,%s,%s,%s) "
            "ON CONFLICT(worker) DO UPDATE SET run=excluded.run,epoch=excluded.epoch,"
            "deadline=excluded.deadline",
            (worker, installation, run, epoch, current + TTL),
        )
    return {"run": run, "epoch": epoch, "ttl": TTL}


def renew(store, fence):
    with store.connect(worker=fence.worker) as connection:
        check(connection, fence, allow_expired=True)
        connection.execute(
            "UPDATE worker_instances SET deadline=%s WHERE worker=%s",
            (float(now(connection)) + TTL, fence.worker),
        )
    return {"ttl": TTL}


def release(store, fence):
    with scope(store, fence), store.connect(worker=fence.worker) as connection:
        connection.execute(
            "UPDATE worker_instances SET deadline=0 WHERE worker=%s", (fence.worker,)
        )
