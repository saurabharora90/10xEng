"""Real coordinator with explicitly registered names for functional suites."""

import time

import device_test_support

from mobile_dev import server, worker_instances

FENCE = {"X-Mobile-Dev-Run": "b" * 32, "X-Mobile-Dev-Epoch": "1"}


def seed_instance(db, name):
    """Functional route fixtures use a fixed fence; lifecycle tests acquire real leases."""
    device_test_support.enroll(db, name)
    worker_instances.acquire(db, name, "a" * 32, "b" * 32)
    with db.connect() as connection:
        connection.execute(
            "UPDATE worker_instances SET deadline=%s WHERE worker=%s", (time.time() + 3600, name)
        )


def create_app(ui_token, *, workers=("mac", "other")):
    app = server.create_app(ui_token)
    db = app.state.store
    registered = {row["id"] for row in db.snapshot()["workers"] if row["registered"]}
    for name in workers:
        if name not in registered:
            db.register_worker(name)
            db.set_worker_drain(name, False)
        if db.worker_enabled(name):
            seed_instance(db, name)
    return app


def start_job(client, *, json=None, **kwargs):
    """Exercise worker presence, coordinator assignment, and confirmed start over HTTP."""
    body = dict(json or {})
    presence = client.post("/worker/presence", json=body, **kwargs)
    if presence.status_code != 200 or not body.get("accept_jobs", True):
        return presence
    app = client.app
    while not hasattr(app, "state"):
        app = app.app
    assigned = app.state.store.assign(body["worker"])
    if assigned is not None:
        response = client.post(
            f"/worker/jobs/{assigned['id']}/start",
            json={"worker": body["worker"], "lease": assigned["lease"]},
            **kwargs,
        )
        if response.status_code != 200:
            return response
    return client.post("/worker/presence", json=body, **kwargs)
