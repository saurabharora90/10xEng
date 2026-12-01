"""Synthetic per-device files for local functional tests; no production auth bypass."""

import os
import uuid

import anyio.from_thread
import device_test_support
import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from mobile_dev import provider_sdk, worker


@pytest.fixture
def sdk_process():
    bridge = provider_sdk.Bridge()
    with anyio.from_thread.start_blocking_portal() as portal:
        portal.call(bridge.start)
        try:
            yield bridge
        finally:
            portal.call(bridge.close)


@pytest.fixture(autouse=True)
def device_identity(tmp_path_factory, monkeypatch, request):
    monkeypatch.setenv("MOBILE_DEV_LOCAL_TEST_DRIVER", "1")
    monkeypatch.setenv("MOBILE_DEV_WORKER_NAME", "mac")
    directory = tmp_path_factory.mktemp("device-identity")
    path = directory / "worker.token"
    name = getattr(request.module, "WORKER_NAME", "mac")
    path.write_text(device_test_support.token(name))
    path.chmod(0o600)
    monkeypatch.setenv("MOBILE_DEV_WORKER_TOKEN_FILE", str(path))
    if isinstance(getattr(request.module, "WORKER", None), str):
        monkeypatch.setattr(request.module, "WORKER", device_test_support.token(name))


@pytest.fixture
def database_url(monkeypatch):
    url = os.environ.get("MOBILE_DEV_TEST_DATABASE_URL")
    if not url:
        pytest.skip("Set MOBILE_DEV_TEST_DATABASE_URL to run PostgreSQL integration tests")
    schema = "test_" + uuid.uuid4().hex
    with psycopg.connect(url, autocommit=True) as connection:
        connection.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
    values = conninfo_to_dict(url)
    values["options"] = f"-csearch_path={schema}"
    try:
        scoped = make_conninfo(**values)
        monkeypatch.setenv("MOBILE_DEV_DATABASE_URL", scoped)
        yield scoped
    finally:
        with psycopg.connect(url, autocommit=True) as connection:
            connection.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))


@pytest.fixture(autouse=True)
def coordinator_database(database_url):
    """Use the same storage engine for local tests and production."""


@pytest.fixture(autouse=True)
def worker_intervals(monkeypatch):
    """Exercise periodic in-process consumers without production-sized idle waits.

    Subprocess lifecycle tests retain production polling intervals.
    Event barriers and real command supervision still control execution ordering.
    """
    monkeypatch.setattr(worker, "POLL_SECONDS", 0.01)
    monkeypatch.setattr(worker, "RETRY_SECONDS", 0.01)
