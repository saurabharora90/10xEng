"""PostgreSQL transaction boundary for the coordinator's small SQL store."""

import contextlib
import contextvars
import math
import time

import psycopg
from psycopg.rows import DictRow, dict_row

DEADLINE = contextvars.ContextVar("database_deadline", default=None)


@contextlib.contextmanager
def budget(seconds):
    """Bound one offloaded operation without changing ordinary store transactions."""
    previous = DEADLINE.get()
    deadline = time.monotonic() + seconds
    token = DEADLINE.set(min(previous, deadline) if previous is not None else deadline)
    try:
        yield
    finally:
        DEADLINE.reset(token)


def remaining():
    deadline = DEADLINE.get()
    if deadline is None:
        return None
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError("Database operation exceeded its budget")
    return left


class Connection:
    def __init__(self, connection):
        self.connection = connection

    def execute(self, query, parameters=()):
        left = remaining()
        if left is not None:
            milliseconds = str(max(1, int(left * 1000)))
            self.connection.execute(
                "SELECT set_config('statement_timeout', %s, true), "
                "set_config('lock_timeout', %s, true)",
                (milliseconds, milliseconds),
            )
        return self.connection.execute(query, parameters)


@contextlib.contextmanager
def connect(url, *, read_only=False, resource=None):
    left = remaining()
    with psycopg.Connection[DictRow].connect(
        url, row_factory=dict_row, connect_timeout=10 if left is None else max(1, math.ceil(left))
    ) as connection:
        connection.read_only = read_only
        wrapped = Connection(connection)
        if not read_only:
            # Cross-fleet changes exclude scoped writes. Routine worker and publisher
            # transactions share this gate and serialize only their own resource.
            if resource is None:
                wrapped.execute("SELECT pg_advisory_xact_lock(210031)")
            else:
                # Wait for our resource before joining the fleet gate. Otherwise
                # one busy publisher/worker can block an exclusive waiter, which
                # then prevents unrelated workers from joining the shared gate.
                wrapped.execute("SELECT pg_advisory_xact_lock(210032, hashtext(%s))", (resource,))
                wrapped.execute("SELECT pg_advisory_xact_lock_shared(210031)")
        yield wrapped
        remaining()
