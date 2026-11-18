"""Real transactional enrollment, rotation and revocation on PostgreSQL."""

import concurrent.futures
import hashlib
import json

import pytest
from job_support import start_job

from mobile_dev import device_credentials, store, worker_instances


@pytest.fixture
def db(request, tmp_path):
    url = request.getfixturevalue("database_url")
    instance = store.Store(database_url=url)
    instance.register_worker("mac-a")
    instance.register_worker("mac-b")
    return instance


def enroll(db, worker="mac-a"):
    ticket = device_credentials.issue(db, worker)["ticket"]
    token = device_credentials.new_token()
    result = device_credentials.enroll(db, ticket, token, expected_worker=worker)
    return ticket, token, result


def test_tokens_are_bound_to_a_single_mac_and_only_hashes_are_persisted(db):
    ticket, token, result = enroll(db)
    assert result == {"worker": "mac-a", "generation": 1}
    assert device_credentials.authenticate(db, token, "mac-a") == result
    with pytest.raises(device_credentials.Rejected):
        device_credentials.authenticate(db, token, "mac-b")
    with db.connect() as connection:
        credential = dict(connection.execute("SELECT * FROM device_credentials").fetchone())
        enrollment = dict(connection.execute("SELECT * FROM device_enrollments").fetchone())
    assert credential["token_hash"] == hashlib.sha256(token.encode()).hexdigest()
    assert enrollment["ticket_hash"] == hashlib.sha256(ticket.encode()).hexdigest()
    assert ticket not in json.dumps(enrollment) and token not in json.dumps(credential)
    assert ticket not in json.dumps(db.snapshot()) and token not in json.dumps(db.snapshot())
    restarted = store.Store(database_url=db.database_url)
    assert device_credentials.authenticate(restarted, token, "mac-a") == result


def test_lost_enrollment_response_can_be_retried_with_the_same_persisted_token(db):
    ticket = device_credentials.issue(db, "mac-a")["ticket"]
    token = device_credentials.new_token()
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        results = list(
            pool.map(
                lambda _: device_credentials.enroll(db, ticket, token, expected_worker="mac-a"),
                range(4),
            )
        )
    assert results == [{"worker": "mac-a", "generation": 1}] * 4
    with pytest.raises(device_credentials.Rejected, match="already been used"):
        device_credentials.enroll(
            db, ticket, device_credentials.new_token(), expected_worker="mac-a"
        )


def test_competing_enrollment_tokens_cannot_both_win(db):
    ticket = device_credentials.issue(db, "mac-a")["ticket"]
    tokens = [device_credentials.new_token(), device_credentials.new_token()]

    def attempt(token):
        try:
            return device_credentials.enroll(db, ticket, token, expected_worker="mac-a")
        except device_credentials.Rejected:
            return None

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(attempt, tokens))
    assert sum(result is not None for result in results) == 1
    winner = tokens[next(index for index, value in enumerate(results) if value is not None)]
    assert device_credentials.authenticate(db, winner, "mac-a")["generation"] == 1


def test_new_ticket_supersedes_old_ticket_and_rotation_invalidates_old_token(db):
    expired = device_credentials.issue(db, "mac-a")["ticket"]
    ticket, token, _ = enroll(db)
    with pytest.raises(device_credentials.Rejected, match="invalid or expired"):
        device_credentials.enroll(
            db, expired, device_credentials.new_token(), expected_worker="mac-a"
        )
    next_ticket = device_credentials.issue(db, "mac-a")["ticket"]
    next_token = device_credentials.new_token()
    assert (
        device_credentials.enroll(db, next_ticket, next_token, expected_worker="mac-a")[
            "generation"
        ]
        == 2
    )
    with pytest.raises(device_credentials.Rejected):
        device_credentials.authenticate(db, token, "mac-a")
    with pytest.raises(device_credentials.Rejected):
        device_credentials.enroll(db, ticket, token, expected_worker="mac-a")
    assert device_credentials.authenticate(db, next_token, "mac-a")["generation"] == 2


def test_expired_tickets_fail_without_issuing_a_device_credential(db):
    ticket = device_credentials.issue(db, "mac-a")["ticket"]
    with db.connect() as connection:
        connection.execute("UPDATE device_enrollments SET expires=0")
    with pytest.raises(device_credentials.Rejected):
        device_credentials.enroll(
            db, ticket, device_credentials.new_token(), expected_worker="mac-a"
        )
    with db.connect() as connection:
        assert connection.execute("SELECT 1 FROM device_credentials").fetchone() is None


def test_enrollment_requires_drain_and_stopped_instance_at_issue_and_exchange(db):
    ticket = device_credentials.issue(db, "mac-a")["ticket"]
    db.set_worker_drain("mac-a", False)
    with pytest.raises(device_credentials.Rejected, match="Drain and stop"):
        device_credentials.issue(db, "mac-a")
    with pytest.raises(device_credentials.Rejected, match="Drain and stop"):
        device_credentials.enroll(
            db, ticket, device_credentials.new_token(), expected_worker="mac-a"
        )
    db.set_worker_drain("mac-a", True)
    worker_instances.acquire(db, "mac-a", "a" * 32, "b" * 32)
    with pytest.raises(device_credentials.Rejected, match="Drain and stop"):
        device_credentials.issue(db, "mac-a")
    with pytest.raises(device_credentials.Rejected, match="Drain and stop"):
        device_credentials.enroll(
            db, ticket, device_credentials.new_token(), expected_worker="mac-a"
        )


def test_revocation_fences_process_and_cancels_work_without_changing_affinity(db):
    ticket, token, _ = enroll(db)
    instance = worker_instances.acquire(db, "mac-a", "a" * 32, "b" * 32)
    fence = worker_instances.Fence("mac-a", "b" * 32, instance["epoch"])
    db.set_worker_drain("mac-a", False)
    submitted = db.submit("Title", "owner", "thread", "work", "diagnostic", "event")
    job = start_job(db, "mac-a", "test")
    assert job["id"] == submitted["id"]
    device_credentials.revoke(db, "mac-a")
    with pytest.raises(device_credentials.Rejected):
        device_credentials.authenticate(db, token, "mac-a")
    with pytest.raises(worker_instances.Lost):
        worker_instances.validate(db, fence)
    with pytest.raises(device_credentials.Rejected):
        device_credentials.enroll(db, ticket, token, expected_worker="mac-a")
    snapshot = db.snapshot()
    assert snapshot["sessions"][0]["worker"] == "mac-a"
    assert snapshot["jobs"][0]["state"] == "cancelling"
    assert snapshot["jobs"][0]["lease"] == job["lease"]
    assert start_job(db, "mac-b", "test") is None
    _, next_token, result = enroll(db)
    assert result["generation"] == 2
    assert device_credentials.authenticate(db, next_token, "mac-a") == result
    # Re-enrollment neither replays a job nor clears its uncertain outcome.
    assert db.snapshot()["jobs"][0]["state"] == "cancelling"


def test_token_cannot_be_reused_for_another_mac(db):
    _, token, _ = enroll(db)
    other_ticket = device_credentials.issue(db, "mac-b")["ticket"]
    with pytest.raises(device_credentials.Rejected, match="new device credential"):
        device_credentials.enroll(db, other_ticket, token, expected_worker="mac-b")


@pytest.mark.parametrize("ttl", [True, 0, 59, 1801, "600"])
def test_invalid_ticket_lifetime_is_rejected(db, ttl):
    with pytest.raises(ValueError):
        device_credentials.issue(db, "mac-a", ttl=ttl)


@pytest.mark.parametrize("token", ["", "x" * 47, "mdw_" + "a" * 42, "mdw_" + "☃" * 43])
def test_malformed_credentials_and_unknown_worker_names_are_rejected(db, token):
    with pytest.raises(device_credentials.Rejected):
        device_credentials.authenticate(db, token, "mac-a")
    with pytest.raises(device_credentials.Rejected):
        device_credentials.issue(db, "not-registered")
