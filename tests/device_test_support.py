"""Explicit synthetic per-Mac identities; no alternate issuer in production."""

import base64
import hashlib

from mobile_dev import device_credentials


def token(worker="mac"):
    digest = hashlib.sha256(("synthetic-device-test:" + worker).encode()).digest()
    return "mdw_" + base64.urlsafe_b64encode(digest).decode().rstrip("=")


def enroll(db, worker="mac"):
    """Provision through the real exchange, without reviving existing credentials."""
    with db.connect() as connection:
        current = connection.execute(
            "SELECT 1 FROM device_credentials WHERE worker=%s", (worker,)
        ).fetchone()
    if current:
        return
    draining = db.worker_status(worker)["draining"]
    db.set_worker_drain(worker, True)
    ticket = device_credentials.issue(db, worker)["ticket"]
    device_credentials.enroll(db, ticket, token(worker), expected_worker=worker)
    db.set_worker_drain(worker, draining)
