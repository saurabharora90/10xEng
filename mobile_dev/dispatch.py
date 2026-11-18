"""Coordinator scheduling: Pub/Sub hints, durable assignments, HTTPS workers."""

import concurrent.futures
import contextlib
import logging
import os
import threading

import psycopg
from google.cloud import pubsub_v1

from mobile_dev import dispatch_pubsub, dispatch_store, failures, outbox_wakeup, pubsub_config

LOGGER = logging.getLogger(__name__)
DATABASE_UNAVAILABLE = (psycopg.OperationalError, psycopg.InterfaceError, OSError, TimeoutError)


class Dispatch:
    """Supervise the job publisher, one subscriber, and the assignment scheduler."""

    def __init__(self, db, config, *, publisher=None, subscriber=None):
        self.db, self.config = db, config
        self.publisher = publisher or dispatch_pubsub.Publisher(db, config)
        self.subscriber = subscriber or pubsub_v1.SubscriberClient(
            client_options={"api_endpoint": f"{config.region}-pubsub.googleapis.com:443"}
        )
        self.subscription = self.subscriber.subscription_path(config.project, config.subscription)
        self.stopping = threading.Event()
        self.failures = {}
        self.wakeups = {
            "publisher": outbox_wakeup.Wakeup(db.database_url),
            "scheduler": outbox_wakeup.Wakeup(db.database_url, channel="mobile_dev_scheduler"),
        }
        self.threads = []
        self.future = None

    @classmethod
    def from_env(cls, db):
        config = pubsub_config.Config.from_env()
        return cls(db, config) if config is not None else None

    @property
    def failure(self):
        return "; ".join(f"{name}: {error}" for name, error in sorted(self.failures.items()))

    def failed(self, component, error):
        self.failures[component] = type(error).__name__
        self.stopping.set()
        for wakeup in self.wakeups.values():
            wakeup.interrupt()
        LOGGER.exception(
            "Dispatch component failed: component=%s error=%s", component, type(error).__name__
        )

    def validate(self):
        subscription = self.subscriber.get_subscription(
            request={"subscription": self.subscription}, timeout=5, retry=None
        )
        if (
            subscription.topic != f"projects/{self.config.project}/topics/{self.config.topic}"
            or subscription.filter
        ):
            raise failures.InvariantViolation("Job subscription has an incorrect topic or filter")
        # The emulator does not implement IAM. Cloud Run rejects emulator configuration.
        if not os.environ.get("PUBSUB_EMULATOR_HOST"):
            access = self.subscriber.test_iam_permissions(
                request={
                    "resource": self.subscription,
                    "permissions": ["pubsub.subscriptions.consume"],
                },
                timeout=5,
                retry=None,
            )
            if "pubsub.subscriptions.consume" not in access.permissions:
                raise failures.PublicationRejected("Coordinator cannot consume job notifications")

    def receive(self, message):
        if self.stopping.is_set() or self.failure:
            message.nack()
            return
        try:
            try:
                event = dispatch_store.Event.decode(bytes(message.data))
            except ValueError:
                raise failures.InvariantViolation("Malformed job notification") from None
            with self.db.connect(resource="dispatch-notification") as connection:
                row = connection.execute(
                    "SELECT j.session,d.job AS dispatched_job FROM jobs j "
                    "LEFT JOIN dispatch_outbox d ON d.job=j.id WHERE j.id=%s",
                    (event.job,),
                ).fetchone()
                if row is None or row["session"] != event.session or row["dispatched_job"] is None:
                    raise failures.InvariantViolation(
                        "Job notification has no matching durable job"
                    )
                connection.execute("SELECT require_job_integrity(%s)", (event.job,))
                connection.execute("SELECT wake_scheduler()")
            # Acknowledgement follows the transaction; the job remains durable
            # even if this process stops before the scheduler receives its wake-up.
            message.ack()
        except DATABASE_UNAVAILABLE as error:
            LOGGER.warning("Job notification database unavailable: error=%s", type(error).__name__)
            message.nack()
        except Exception as error:
            self.failed("subscriber", error)
            message.nack()

    def schedule(self):
        with self.db.read() as connection:
            workers = connection.execute(
                "SELECT w.id FROM workers w JOIN worker_names n ON n.worker=w.id "
                "JOIN worker_instances i ON i.worker=w.id WHERE n.enabled=1 AND w.admitted "
                "AND i.deadline>EXTRACT(EPOCH FROM clock_timestamp()) ORDER BY w.id"
            ).fetchall()
        delay = None
        for worker in workers:
            if self.stopping.is_set():
                return delay
            try:
                self.db.assign(worker["id"])
            except DATABASE_UNAVAILABLE as error:
                LOGGER.warning(
                    "Worker scheduling unavailable: worker=%s error=%s",
                    worker["id"],
                    type(error).__name__,
                )
                delay = 3
        return delay

    def run(self, name):
        wakeup = self.wakeups[name]
        try:
            while not self.stopping.is_set():
                try:
                    connected = wakeup.listen()
                    if connected and name == "publisher":
                        self.publisher.outbox.recover()
                    if name == "scheduler":
                        wakeup.wait(self.schedule())
                    else:
                        self.publisher.outbox.expire_due()
                        delay = dispatch_pubsub.publish_pending(self.publisher)
                        wakeup.wait(dispatch_pubsub.next_delay(self.db, delay))
                except DATABASE_UNAVAILABLE as error:
                    LOGGER.warning(
                        "Dispatch listener unavailable: component=%s error=%s",
                        name,
                        type(error).__name__,
                    )
                    wakeup.disconnect()
                    self.stopping.wait(3)
        except Exception as error:
            self.failed(name, error)

    def stream_finished(self, future):
        if self.stopping.is_set():
            return
        try:
            future.result()
            raise failures.InvariantViolation("Job subscription stopped unexpectedly")
        except Exception as error:
            self.failed("subscriber", error)

    def start(self):
        self.validate()
        self.future = self.subscriber.subscribe(
            self.subscription,
            callback=self.receive,
            flow_control=pubsub_v1.types.FlowControl(max_messages=1),
            await_callbacks_on_shutdown=True,
        )
        self.future.add_done_callback(self.stream_finished)
        for name in self.wakeups:
            thread = threading.Thread(target=self.run, args=(name,), name=f"dispatch-{name}")
            thread.start()
            self.threads.append(thread)

    def close(self):
        with contextlib.ExitStack() as cleanup:
            cleanup.callback(self.publisher.close)
            cleanup.callback(self.subscriber.close)
            for wakeup in self.wakeups.values():
                cleanup.callback(wakeup.close)
            for thread in self.threads:
                cleanup.callback(thread.join)
            self.stopping.set()
            for wakeup in self.wakeups.values():
                wakeup.interrupt()
            if self.future is not None:
                self.future.cancel()
                with contextlib.suppress(concurrent.futures.CancelledError):
                    self.future.result()
