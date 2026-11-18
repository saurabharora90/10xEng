"""Measure real PostgreSQL work and result rows crossing the driver boundary."""

import contextlib
from types import SimpleNamespace

import psycopg
from psycopg.rows import dict_row, tuple_row

from mobile_dev import database


@contextlib.contextmanager
def database_work(monkeypatch):
    """Measure heap tuple visits and heap/index block requests across transactions."""
    observed = SimpleNamespace(rows=0, blocks=0, queries=[])
    execute = database.Connection.execute
    query = (
        "SELECT (SELECT COALESCE(SUM(COALESCE(seq_tup_read,0)+COALESCE(idx_tup_fetch,0)),0) "
        "FROM pg_stat_xact_user_tables WHERE schemaname=current_schema()), "
        "(SELECT COALESCE(SUM(pg_stat_get_xact_blocks_fetched(c.oid)),0) "
        "FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace "
        "WHERE n.nspname=current_schema() AND c.relkind IN ('r','i','t'))"
    )

    def measuring(connection, sql, parameters=()):
        # A raw cursor keeps the observer's own result out of result_rows().
        with connection.connection.cursor(row_factory=tuple_row) as stats:
            stats.execute(query)
            before = stats.fetchone()
            result = execute(connection, sql, parameters)
            stats.execute(query)
            after = stats.fetchone()
            observed.rows += after[0] - before[0]
            observed.blocks += after[1] - before[1]
            observed.queries.append((sql[:160], after[0] - before[0], after[1] - before[1]))
            return result

    with monkeypatch.context() as scope:
        scope.setattr(database.Connection, "execute", measuring)
        yield observed


@contextlib.contextmanager
def result_rows(monkeypatch):
    """Count complete result tuples, including rows the caller never fetches."""
    observed = SimpleNamespace(count=0)
    connect = psycopg.Connection.connect

    def row_factory(cursor):
        if cursor.pgresult is not None:
            observed.count += cursor.pgresult.ntuples
        return dict_row(cursor)

    def connecting(*args, **kwargs):
        return connect(*args, **(kwargs | {"row_factory": row_factory}))

    with monkeypatch.context() as scope:
        scope.setattr(psycopg.Connection, "connect", staticmethod(connecting))
        scope.setattr(psycopg, "connect", connecting)
        yield observed
        assert observed.count > 0, "No PostgreSQL result rows were observed"
