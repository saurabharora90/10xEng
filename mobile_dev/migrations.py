"""Apply numbered, transactional coordinator SQL migrations at startup."""

import pathlib
import re

from mobile_dev import database

DIRECTORY = pathlib.Path(__file__).with_name("migrations")
BASELINE = "standalone-v1"


def apply(url, *, directory=DIRECTORY):
    """Upgrade an empty or versioned schema; reject unversioned and newer databases."""
    files = sorted(directory.glob("*.sql"))
    if not files or any(
        not re.fullmatch(rf"{number:04d}_[a-z0-9_]+\.sql", path.name)
        for number, path in enumerate(files, 1)
    ):
        raise RuntimeError("Schema migrations must be consecutively numbered from 0001")
    # database.connect holds the coordinator advisory lock until commit/rollback.
    # Do not split on semicolons: SQL function bodies and literals can contain them.
    with database.connect(url) as connection:
        tables = {
            row["tablename"]
            for row in connection.execute(
                "SELECT tablename FROM pg_tables WHERE schemaname=current_schema()"
            )
        }
        if tables and "schema_migrations" not in tables:
            raise RuntimeError("Unversioned database: initial deployment requires an empty schema")
        if "schema_migrations" in tables:
            columns = {
                row["column_name"]
                for row in connection.execute(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_schema=current_schema() AND table_name='schema_migrations'"
                )
            }
            if "baseline" not in columns:
                raise RuntimeError("Legacy schema history requires a verified baseline conversion")
        connection.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations ("
            "version INTEGER PRIMARY KEY CHECK(version>0), "
            "baseline TEXT NOT NULL DEFAULT 'standalone-v1', "
            "applied_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP)"
        )
        if connection.execute(
            "SELECT 1 FROM schema_migrations WHERE baseline IS DISTINCT FROM %s LIMIT 1",
            (BASELINE,),
        ).fetchone():
            raise RuntimeError("Database schema baseline is not supported by this release")
        versions = [
            row["version"]
            for row in connection.execute("SELECT version FROM schema_migrations ORDER BY version")
        ]
        if versions and versions[-1] > len(files):
            raise RuntimeError("Database schema is newer than this release supports")
        if versions != list(range(1, len(versions) + 1)) or (tables and not versions):
            raise RuntimeError("Database schema migration history is incomplete")
        for version, path in enumerate(files[len(versions) :], len(versions) + 1):
            connection.execute(path.read_text(encoding="utf-8"), None)
            connection.execute("INSERT INTO schema_migrations(version) VALUES(%s)", (version,))
