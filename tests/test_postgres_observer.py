"""Performance measurements include unfetched database results."""

import psycopg
from postgres_observer import database_work, result_rows

from mobile_dev import database


def test_unfetched_rows_are_counted_once(database_url, monkeypatch):
    with result_rows(monkeypatch) as observed, psycopg.connect(database_url) as connection:
        cursor = connection.execute("SELECT i FROM generate_series(1,1000) i")
        assert cursor.fetchone() == {"i": 1}
        assert observed.count == 1000
        assert len(cursor.fetchall()) == 999
        assert observed.count == 1000


def test_aggregate_scan_counts_visits_even_when_only_one_row_is_returned(database_url, monkeypatch):
    with database.connect(database_url) as connection:
        connection.execute(
            "CREATE TABLE observer_values AS SELECT i FROM generate_series(1,1000) i"
        )
    with database_work(monkeypatch) as visits, result_rows(monkeypatch) as rows:
        with database.connect(database_url, read_only=True) as connection:
            assert connection.execute("SELECT SUM(i) AS total FROM observer_values").fetchone() == {
                "total": 500500
            }
    assert rows.count == 1
    assert visits.rows >= 1000 and visits.blocks > 0
