"""Real PostgreSQL schema upgrades, startup compatibility and atomic failure."""

import concurrent.futures
import os
import pathlib
import shutil
import subprocess
import sys
import tarfile
import threading

import psycopg
import pytest

from mobile_dev import bootstrap, database, migrations, store


def migration_files(tmp_path, *scripts):
    for version, script in enumerate(scripts, 1):
        (tmp_path / f"{version:04d}_test.sql").write_text(script)
    return tmp_path


def test_fresh_store_and_repeated_startup_preserve_jobs(database_url):
    first = store.Store(database_url)
    job = first.submit("Test", "owner", "thread", "Keep this", "diagnostic", "request")
    restarted = store.Store(database_url)
    assert restarted.snapshot()["jobs"][0]["id"] == job["id"]


def test_baseline_accepts_next_migration_without_losing_jobs(database_url, tmp_path):
    first = store.Store(database_url)
    job = first.submit("Keep", "owner", "thread", "Keep this", "diagnostic", "request")
    for path in migrations.DIRECTORY.glob("*.sql"):
        shutil.copyfile(path, tmp_path / path.name)
    next_version = len(list(tmp_path.glob("*.sql"))) + 1
    (tmp_path / f"{next_version:04d}_next.sql").write_text(
        "ALTER TABLE sessions ADD COLUMN next_release_note TEXT NOT NULL DEFAULT '';"
    )
    migrations.apply(database_url, directory=tmp_path)
    migrations.apply(database_url, directory=tmp_path)
    with database.connect(database_url, read_only=True) as connection:
        assert connection.execute("SELECT id FROM jobs").fetchone()["id"] == job["id"]
        assert connection.execute("SELECT next_release_note FROM sessions").fetchone() == {
            "next_release_note": ""
        }
        assert (
            connection.execute("SELECT MAX(version) AS version FROM schema_migrations").fetchone()[
                "version"
            ]
            == next_version
        )


def test_upgrade_existing_data_and_do_not_reapply(database_url, tmp_path):
    directory = migration_files(
        tmp_path, "CREATE TABLE example (id INTEGER PRIMARY KEY); INSERT INTO example VALUES(7);"
    )
    migrations.apply(database_url, directory=directory)
    (directory / "0002_label.sql").write_text(
        "ALTER TABLE example ADD COLUMN label TEXT NOT NULL DEFAULT 'retained; 100% value';"
    )
    migrations.apply(database_url, directory=directory)
    migrations.apply(database_url, directory=directory)
    with database.connect(database_url) as connection:
        assert connection.execute("SELECT * FROM example").fetchone() == {
            "id": 7,
            "label": "retained; 100% value",
        }
        assert [
            r["version"]
            for r in connection.execute("SELECT version FROM schema_migrations ORDER BY version")
        ] == [1, 2]


def test_failed_upgrade_rolls_back_all_pending_sql_and_versions(database_url, tmp_path):
    directory = migration_files(tmp_path, "CREATE TABLE example (id INTEGER);")
    migrations.apply(database_url, directory=directory)
    (directory / "0002_pending.sql").write_text("ALTER TABLE example ADD COLUMN label TEXT;")
    broken = directory / "0003_failure.sql"
    broken.write_text("INSERT INTO example(id) VALUES(9); SELECT * FROM missing_table;")
    with pytest.raises(psycopg.errors.UndefinedTable):
        migrations.apply(database_url, directory=directory)
    with database.connect(database_url) as connection:
        assert connection.execute("SELECT * FROM example").fetchall() == []
        assert (
            connection.execute("SELECT MAX(version) AS version FROM schema_migrations").fetchone()[
                "version"
            ]
            == 1
        )
        assert not connection.execute(
            "SELECT 1 FROM information_schema.columns WHERE table_schema=current_schema() "
            "AND table_name='example' AND column_name='label'"
        ).fetchall()
    broken.write_text("INSERT INTO example(id,label) VALUES(9,'recovered');")
    migrations.apply(database_url, directory=directory)
    with database.connect(database_url) as connection:
        assert connection.execute("SELECT * FROM example").fetchone() == {
            "id": 9,
            "label": "recovered",
        }


def test_failed_initialization_leaves_empty_schema(database_url, tmp_path):
    directory = migration_files(tmp_path, "CREATE TABLE partial (id INTEGER); SELECT 1/0;")
    with pytest.raises(psycopg.errors.DivisionByZero):
        migrations.apply(database_url, directory=directory)
    with database.connect(database_url) as connection:
        assert (
            connection.execute(
                "SELECT tablename FROM pg_tables WHERE schemaname=current_schema()"
            ).fetchall()
            == []
        )


def test_older_store_refuses_newer_database(database_url):
    store.Store(database_url)
    with database.connect(database_url) as connection:
        connection.execute(
            "INSERT INTO schema_migrations(version) SELECT MAX(version)+1 FROM schema_migrations"
        )
    with pytest.raises(RuntimeError, match="newer"):
        store.Store(database_url)


@pytest.mark.parametrize("last_version", [1, 16])
def test_legacy_history_requires_explicit_conversion(database_url, last_version):
    with database.connect(database_url) as connection:
        connection.execute(
            "CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, "
            "applied_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP)"
        )
        connection.execute(
            "INSERT INTO schema_migrations(version) SELECT generate_series(1,%s)", (last_version,)
        )
    with pytest.raises(RuntimeError, match="verified baseline conversion"):
        migrations.apply(database_url)
    with database.connect(database_url, read_only=True) as connection:
        assert (
            connection.execute("SELECT COUNT(*) AS n FROM schema_migrations").fetchone()["n"]
            == last_version
        )


def test_unrecognized_baseline_is_rejected(database_url):
    migrations.apply(database_url)
    with database.connect(database_url) as connection:
        connection.execute("UPDATE schema_migrations SET baseline='other-project'")
    with pytest.raises(RuntimeError, match="baseline is not supported"):
        migrations.apply(database_url)


def test_unversioned_database_is_not_adopted(database_url):
    with database.connect(database_url) as connection:
        connection.execute("CREATE TABLE existing (id INTEGER); INSERT INTO existing VALUES(7)")
    with pytest.raises(RuntimeError, match="Unversioned"):
        store.Store(database_url)
    with database.connect(database_url) as connection:
        assert connection.execute("SELECT id FROM existing").fetchone()["id"] == 7


def test_incomplete_history_is_rejected(database_url, tmp_path):
    directory = migration_files(tmp_path, "SELECT 1;", "SELECT 2;")
    migrations.apply(database_url, directory=directory)
    with database.connect(database_url) as connection:
        connection.execute("DELETE FROM schema_migrations WHERE version=1")
    with pytest.raises(RuntimeError, match="incomplete"):
        migrations.apply(database_url, directory=directory)


def test_concurrent_startup_applies_migration_once(database_url, tmp_path):
    directory = migration_files(
        tmp_path, "CREATE TABLE example (id INTEGER); INSERT INTO example VALUES(1);"
    )
    barrier = threading.Barrier(2)

    def start():
        barrier.wait(timeout=5)
        migrations.apply(database_url, directory=directory)

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(start) for _ in range(2)]
        for future in futures:
            future.result(timeout=15)
    with database.connect(database_url) as connection:
        assert connection.execute("SELECT * FROM example").fetchall() == [{"id": 1}]


def test_worker_package_initializes_the_complete_current_schema(tmp_path, database_url):
    root = pathlib.Path(__file__).resolve().parents[1]
    archive = tmp_path / "worker.tar.gz"
    bootstrap.make_package(root, archive)
    extracted = tmp_path / "extracted"
    with tarfile.open(archive) as bundle:
        bundle.extractall(extracted, filter="data")
    program = """
import sys, uuid
sys.path.insert(0, sys.argv[1])
from mobile_dev import store, provider_work, outbox_wakeup, worker_instances
store_db = store.Store()
wakeup = outbox_wakeup.Wakeup(store_db.database_url)
wakeup.listen()
job = store_db.submit('Package test', 'owner', 'package', 'check', 'diagnostic', 'packaged')
assert wakeup.wait(1), 'Packaged schema did not wake its publisher'
wakeup.close()
with store_db.connect() as connection:
    connection.execute('INSERT INTO slack_inputs(job,message_ts) VALUES(%s,%s)', (job['id'], '1.000001'))
store_db.register_worker('mac')
store_db.set_worker_drain('mac', False)
run = uuid.uuid4().hex
instance = worker_instances.acquire(store_db, 'mac', uuid.uuid4().hex, run)
fence = worker_instances.Fence('mac', run, instance['epoch'])
with worker_instances.scope(store_db, fence):
    store_db.presence('mac', 'ready', admitted=True)
claimed = store_db.assign('mac')
assert store_db.start_assignment(claimed['id'], 'mac', claimed['lease'], fence)['state'] == 'running'
store_db.finish(claimed['id'], 'mac', claimed['lease'], 'succeeded', 'Done')
with store_db.read() as connection:
    result = connection.execute('SELECT state,result,result_revision FROM jobs WHERE id=%s', (job['id'],)).fetchone()
event = provider_work.Queue(store_db).next('slack')
assert event.surface == 'slack' and event.session == job['session']
assert result['state'] == 'succeeded' and result['result'] == 'Done' and result['result_revision'] > 0
"""
    subprocess.run(
        [sys.executable, "-I", "-c", program, str(extracted)],
        cwd=extracted,
        env=dict(os.environ, MOBILE_DEV_DATABASE_URL=database_url),
        capture_output=True,
        text=True,
        check=True,
    )
