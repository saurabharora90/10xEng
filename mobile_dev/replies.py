"""Provider delivery consumes durable PostgreSQL work independently per connector."""

import asyncio
import contextlib
import dataclasses
import logging
import os
import re
import threading
import traceback
from collections.abc import Callable

import httpx
import psycopg

from mobile_dev import (
    failures,
    github_app,
    github_replies,
    linear_client,
    linear_replies,
    outbox_wakeup,
    provider_work,
    slack_api,
    slack_replies,
)

LOGGER = logging.getLogger(__name__)


@dataclasses.dataclass
class Adapter:
    name: str
    step: Callable[[str], bool | provider_work.Deferred]


class Replies:
    def __init__(self, adapters, db):
        names = [adapter.name for adapter in adapters]
        if len(set(names)) != len(names) or any(
            name not in ("slack", "linear", "github") for name in names
        ):
            raise ValueError("Invalid provider adapter configuration")
        self.adapters, self.db = adapters, db
        self.queue = provider_work.Queue(db)
        self.stopping = threading.Event()
        self.failure = None
        self.failures = {}
        self.threads = []
        self.resources = contextlib.ExitStack()
        self.wakeups = {
            adapter.name: outbox_wakeup.Wakeup(db.database_url, channel="mobile_dev_providers")
            for adapter in adapters
        }

    @classmethod
    def from_env(cls, db, sdk):
        adapters = []
        with contextlib.ExitStack() as clients:
            if os.environ.get("MOBILE_DEV_GITHUB_WEBHOOK_SECRET_PATH"):
                app = github_app.GitHubApp.from_env(db, sdk)
                url = os.environ.get("MOBILE_DEV_PUBLIC_URL", "").rstrip("/")
                if app is None or not re.fullmatch(r"https://[A-Za-z0-9.-]+(?::[0-9]{1,5})?", url):
                    raise RuntimeError("Configure the GitHub App and HTTPS public URL")
                delivery = github_replies.Delivery(db, app, url)
                adapters.append(Adapter("github", delivery.step))
            if os.environ.get("MOBILE_DEV_SLACK_BOT_TOKEN_PATH"):
                config = slack_replies.Config.from_env()
                delivery = slack_replies.Delivery(db, config, slack_api.Client(config))
                adapters.append(Adapter("slack", delivery.poll))
            if os.environ.get("MOBILE_DEV_LINEAR_CLIENT_SECRET_PATH"):
                config = linear_replies.Config.from_env()
                client = clients.enter_context(httpx.Client(follow_redirects=False))
                delivery = linear_replies.Delivery(
                    db, config, linear_client.Client(config.auth, client, sdk)
                )
                adapters.append(Adapter("linear", delivery.step))
            runner = cls(adapters, db)
            # Close Python OAuth resources only after delivery threads have stopped.
            runner.resources = clients.pop_all()
            return runner

    def deliver_one(self, surface):
        adapter = next(adapter for adapter in self.adapters if adapter.name == surface)
        work = self.queue.next(surface)
        if work is None:
            return False
        # Each adapter atomically claims its external operation, saves its evidence,
        # and owns its cooldown/reconciliation policy. The queue owns only wake-ups.
        while not self.stopping.is_set():
            result = adapter.step(work.session)
            if self.stopping.is_set():
                break
            if result is True:
                continue
            if result is False:
                self.queue.complete(work)
            elif isinstance(result, provider_work.Deferred):
                self.queue.complete(work, result.until)
            else:
                raise failures.InvariantViolation("Provider returned an invalid delivery outcome")
            break
        return True

    def run(self, adapter):
        wakeup = self.wakeups[adapter.name]
        try:
            while not self.stopping.is_set():
                try:
                    # LISTEN before draining closes the idle lost-wakeup window.
                    wakeup.listen()
                    while not self.stopping.is_set() and self.deliver_one(adapter.name):
                        pass
                    if not self.stopping.is_set():
                        wakeup.wait(self.queue.delay(adapter.name))
                except (
                    psycopg.OperationalError,
                    psycopg.InterfaceError,
                    OSError,
                    TimeoutError,
                ) as error:
                    LOGGER.warning(
                        "Provider connection unavailable: surface=%s error=%s",
                        adapter.name,
                        type(error).__name__,
                    )
                    wakeup.disconnect()
                    self.stopping.wait(3)
        except Exception as error:
            # An unexpected fault stops this connector; other connectors can drain.
            self.failures[adapter.name] = error
            self.failure = adapter.name + ":" + type(error).__name__
            LOGGER.error(
                "Provider delivery stopped: surface=%s error=%s traceback=%s",
                adapter.name,
                type(error).__name__,
                " <- ".join(
                    f"{frame.filename}:{frame.lineno} in {frame.name}"
                    for frame in traceback.extract_tb(error.__traceback__)
                ),
            )
        finally:
            wakeup.close()

    def start(self):
        for adapter in self.adapters:
            thread = threading.Thread(
                target=self.run, args=(adapter,), name="provider-" + adapter.name
            )
            thread.start()
            self.threads.append(thread)

    def close(self):
        with contextlib.ExitStack() as cleanup:
            cleanup.callback(self.resources.close)
            for wakeup in self.wakeups.values():
                cleanup.callback(wakeup.close)
            for thread in self.threads:
                cleanup.callback(thread.join)
            self.stopping.set()
            for wakeup in self.wakeups.values():
                wakeup.interrupt()


@contextlib.asynccontextmanager
async def lifespan(db, sdk):
    runner = Replies.from_env(db, sdk)
    try:
        runner.start()
        yield runner
    finally:
        await asyncio.to_thread(runner.close)
