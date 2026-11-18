"""Commit notifications wake the publisher; durable outboxes remain authoritative."""

import contextlib
import select
import socket
import time

import psycopg
from psycopg import sql


class Wakeup:
    """One session connection, with a local socket to interrupt idle shutdown waits."""

    def __init__(self, url, *, channel="mobile_dev_outbox"):
        self.url, self.channel = url, channel
        self.connection = None
        self.schema = ""
        self.reader, self.writer = socket.socketpair()
        self.writer.setblocking(False)

    def listen(self):
        if self.connection is not None:
            return False
        # Detect a silently broken listener at the connection layer. These TCP
        # probes do not query jobs or impose any task-duration limit.
        connection = psycopg.connect(
            self.url,
            autocommit=True,
            connect_timeout=5,
            keepalives=1,
            keepalives_idle=30,
            keepalives_interval=10,
            keepalives_count=3,
        )
        try:
            connection.execute("SET statement_timeout='5s'")
            row = connection.execute("SELECT current_schema()").fetchone()
            assert row is not None
            self.schema = row[0]
            connection.execute(sql.SQL("LISTEN {}").format(sql.Identifier(self.channel)))
        except BaseException:
            connection.close()
            raise
        self.connection = connection
        return True

    def wait(self, seconds):
        assert self.connection is not None
        until = None if seconds is None else time.monotonic() + seconds
        while True:
            # Drain buffered notifications too, including commits during publication.
            notices = list(self.connection.notifies(timeout=0))
            if any(n.payload == self.schema for n in notices):
                return True
            ready, _, _ = select.select(
                [self.connection, self.reader],
                [],
                [],
                None if until is None else max(0, until - time.monotonic()),
            )
            if not ready or self.reader in ready:
                return False

    def interrupt(self):
        with contextlib.suppress(BlockingIOError, OSError):
            self.writer.send(b"x")

    def disconnect(self):
        if self.connection is not None:
            self.connection.close()
            self.connection = None

    def close(self):
        self.disconnect()
        self.reader.close()
        self.writer.close()
