"""Publish durable dispatch notifications using Google's official Pub/Sub client."""

import logging
import time

from google.api_core import retry
from google.cloud import pubsub_v1

from mobile_dev import (
    dispatch_store,
    failures,
)

LOGGER = logging.getLogger(__name__)


class Publisher:
    def __init__(self, db, config, *, client=None):
        self.outbox = dispatch_store.Outbox(db)
        self.config = config
        # Cloud Run uses its runtime identity via ADC; it never needs the Macs' key.
        # Google's client selects an anonymous local channel when the emulator is set.
        self.client = client or pubsub_v1.PublisherClient(
            client_options={"api_endpoint": f"{config.region}-pubsub.googleapis.com:443"}
        )

    def publish_one(self):
        publication = self.outbox.claim()
        if publication is None:
            return False
        topic = self.config.topic
        try:
            self.client.publish(
                self.client.topic_path(self.config.project, topic),
                publication.event.encode(),
                retry=retry.Retry(timeout=15),
                timeout=10,
            ).result(timeout=20)
        except failures.TRANSIENT_PUBLICATION_ERRORS:
            # A failed acknowledgement may follow successful publication. Repeating
            # it is safe because the notification identifies the same durable job.
            self.outbox.complete(publication, failed=True)
            raise failures.PublicationUnavailable("Pub/Sub dispatch publication failed") from None
        except failures.REJECTED_PUBLICATION_ERRORS as error:
            raise failures.PublicationRejected(
                f"Pub/Sub dispatch rejected: {type(error).__name__}"
            ) from None
        self.outbox.complete(publication)
        return True

    def close(self):
        self.client.stop()
        self.client.transport.close()


def publish_pending(dispatch):
    try:
        return 0 if dispatch.publish_one() else None
    except failures.PublicationUnavailable as error:
        LOGGER.warning("Dispatch publication unavailable: error=%s", type(error).__name__)
        return None


def next_delay(db, delay):
    if delay is not None:
        return delay
    with db.read() as connection:
        row = connection.execute(
            "SELECT MIN(due) AS due FROM ("
            "SELECT GREATEST(d.deadline,d.retry_at) AS due FROM dispatch_outbox d "
            "JOIN jobs j ON j.id=d.job JOIN sessions s ON s.id=j.session "
            "WHERE d.published_at=0 AND j.state='queued' AND s.state='open' "
            "UNION ALL "
            "SELECT deadline FROM jobs WHERE state IN ('running','cancelling')) pending"
        ).fetchone()
    return max(0, row["due"] - time.time()) if row["due"] is not None else None
