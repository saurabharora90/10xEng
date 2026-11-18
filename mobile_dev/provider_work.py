"""Durable, coalesced provider work; no broker publication or receipt state."""

import dataclasses
import time


@dataclasses.dataclass(frozen=True)
class Deferred:
    """Pending delivery has a known next action time; it is never idle work."""

    until: float


@dataclasses.dataclass(frozen=True)
class Work:
    surface: str
    session: str
    version: int


class Queue:
    def __init__(self, db):
        self.db = db

    def next(self, surface):
        with self.db.read() as connection:
            row = connection.execute(
                "SELECT surface,session,version FROM provider_work "
                "WHERE surface=%s AND available_at<=%s ORDER BY available_at,version LIMIT 1",
                (surface, time.time()),
            ).fetchone()
        return Work(**row) if row else None

    def complete(self, work, again_at=None):
        # A newer source transaction owns a newer version. An old delivery can
        # neither delete it nor replace its immediate wake-up with a retry time.
        with self.db.connect(resource="provider-work") as connection:
            if again_at is None:
                connection.execute(
                    "DELETE FROM provider_work WHERE surface=%s AND session=%s AND version=%s",
                    (work.surface, work.session, work.version),
                )
            else:
                connection.execute(
                    "UPDATE provider_work SET available_at=%s "
                    "WHERE surface=%s AND session=%s AND version=%s",
                    (again_at, work.surface, work.session, work.version),
                )

    def delay(self, surface):
        with self.db.read() as connection:
            row = connection.execute(
                "SELECT MIN(available_at) AS due FROM provider_work WHERE surface=%s", (surface,)
            ).fetchone()
        return max(0, row["due"] - time.time()) if row["due"] is not None else None
