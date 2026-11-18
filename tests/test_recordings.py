"""Private recording storage, retry reconciliation and session access."""

import hashlib
from unittest.mock import Mock

import pytest
from google.api_core import exceptions
from google_test_support import ADMIN, ALICE, BOB
from google_test_support import google_login as google_login

from mobile_dev import recordings


def proof():
    return dict(
        id="a" * 32, session="b" * 32, sha256=hashlib.sha256(b"recording").hexdigest(), size=50
    )


def storage():
    client = Mock()
    credentials = Mock(
        valid=True,
        service_account_email="coordinator@example.iam.gserviceaccount.com",
        token="private-token",
    )
    result = recordings.Recordings(
        "private-recordings", "https://mobile.example", client=client, credentials=credentials
    )
    blob = client.bucket.return_value.blob.return_value
    blob.size, blob.generation, blob.metadata = 50, "123", {"sha256": proof()["sha256"]}
    return result, blob


def test_upload_is_create_only_and_reconciles_accepted_upload(tmp_path):
    target = tmp_path / "after.mp4"
    target.write_bytes(b"recording")
    bucket, blob = storage()
    blob.upload_from_filename.side_effect = exceptions.PreconditionFailed("already accepted")
    assert bucket.upload(str(target), proof()) == "https://mobile.example/recordings/" + "a" * 32
    blob.upload_from_filename.assert_called_once_with(
        str(target), content_type="video/mp4", if_generation_match=0, timeout=120
    )
    blob.reload.assert_called_once()
    assert target.read_bytes() == b"recording"
    blob.size = 51
    with pytest.raises(recordings.Unavailable, match="differs"):
        bucket.upload(str(target), proof())


def test_playback_streams_only_requested_ranges_in_bounded_chunks(monkeypatch):
    bucket, blob = storage()
    monkeypatch.setattr(recordings, "CHUNK_BYTES", 4)
    data = b"0123456789"
    blob.download_as_bytes.side_effect = lambda **options: data[
        options["start"] : options["end"] + 1
    ]
    assert b"".join(bucket.stream(proof(), 2, 8)) == b"2345678"
    assert [
        (c.kwargs["start"], c.kwargs["end"]) for c in blob.download_as_bytes.call_args_list
    ] == [(2, 5), (6, 8)]
    assert all(
        c.kwargs["if_generation_match"] == 123 for c in blob.download_as_bytes.call_args_list
    )
    blob.metadata = {"sha256": "d" * 64}
    with pytest.raises(recordings.Unavailable):
        bucket.stream(proof(), 0, 9)
    assert blob.download_as_bytes.call_count == 2


@pytest.mark.parametrize(
    "header,expected",
    [
        ("", (0, 9)),
        ("bytes=2-4", (2, 4)),
        ("bytes=2-", (2, 9)),
        ("bytes=-3", (7, 9)),
        ("bytes=0-999", (0, 9)),
        ("bytes=-999", (0, 9)),
    ],
)
def test_byte_ranges(header, expected):
    assert recordings.byte_range(header, 10) == expected


@pytest.mark.parametrize(
    "header",
    [
        "bytes=10-",
        "bytes=5-2",
        "bytes=-0",
        "bytes=-",
        "bytes=1-2,3-4",
        "items=0-1",
        "bytes=" + "9" * 100 + "-",
    ],
)
def test_invalid_byte_ranges(header):
    with pytest.raises(ValueError):
        recordings.byte_range(header, 10)


def test_upstream_errors_do_not_expose_tokens_or_delete_source(tmp_path):
    bucket, blob = storage()
    blob.upload_from_filename.side_effect = exceptions.Forbidden("private upstream secret")
    target = tmp_path / "after.mp4"
    target.write_bytes(b"recording")
    with pytest.raises(recordings.Unavailable) as error:
        bucket.upload(str(target), proof())
    assert "secret" not in str(error.value)
    assert target.read_bytes() == b"recording"


def test_recording_login_and_session_permissions(google_login, monkeypatch):
    bucket = Mock()
    bucket.stream.side_effect = lambda proof, start, end: iter([b"0123456789"[start : end + 1]])
    monkeypatch.setattr(recordings, "from_env", lambda: bucket)
    with google_login.client() as client:
        job = client.post(
            "/api/requests",
            headers=google_login.headers(ALICE),
            json={"source": "private", "prompt": "fix", "request_key": "one"},
        ).json()
        db = client.app.state.store
        identity = "a" * 32
        with db.connect() as connection:
            connection.execute(
                "INSERT INTO proofs(id,session,job,name,sha256,size,created,url) VALUES(%s,%s,%s,%s,%s,%s,%s,%s)",
                (
                    identity,
                    job["session"],
                    job["id"],
                    "after.mp4",
                    "c" * 64,
                    10,
                    1,
                    "https://mobile.example/recordings/" + identity,
                ),
            )
        path = "/recordings/" + identity
        response = client.get(path, follow_redirects=False)
        assert response.status_code == 307
        assert response.headers["location"] == "/login?next=" + path
        response = client.get(path, headers=google_login.headers(BOB), follow_redirects=False)
        assert response.status_code == 200
        assert response.content == b"0123456789"
        for account in (ALICE, ADMIN):
            response = client.get(
                path, headers=google_login.headers(account), follow_redirects=False
            )
            assert response.status_code == 200
            assert response.content == b"0123456789"
            assert response.headers["content-type"] == "video/mp4"
            assert response.headers["cache-control"] == "no-store"
        response = client.get(path, headers=google_login.headers(ALICE) | {"Range": "bytes=2-4"})
        assert response.status_code == 206 and response.content == b"234"
        assert response.headers["content-range"] == "bytes 2-4/10"
        response = client.get(
            path, headers=google_login.headers(ALICE) | {"Range": "bytes=2-4", "If-Range": "stale"}
        )
        assert response.status_code == 200 and response.content == b"0123456789"
        response = client.get(path, headers=google_login.headers(ALICE) | {"Range": "bytes=999-"})
        assert response.status_code == 416
        with db.connect() as connection:
            connection.execute(
                "INSERT INTO session_grants VALUES(%s,%s,'deny')", (job["session"], ALICE)
            )
        assert (
            client.get(
                path, headers=google_login.headers(ALICE), follow_redirects=False
            ).status_code
            == 200
        )


def test_latest_recording_uses_source_job_order_not_upload_order(google_login, monkeypatch):
    bucket = Mock()
    selected = []

    def stream(proof, start, end):
        selected.append(proof)
        return iter([b"0123456789"[start : end + 1]])

    bucket.stream.side_effect = stream
    monkeypatch.setattr(recordings, "from_env", lambda: bucket)
    with google_login.client() as client:
        headers = google_login.headers(ALICE)
        first = client.post(
            "/api/requests",
            headers=headers,
            json={"source": "private", "prompt": "first", "request_key": "first"},
        ).json()
        second = client.post(
            "/api/requests",
            headers=headers,
            json={
                "source": "private",
                "prompt": "followup",
                "request_key": "second",
                "session_id": first["session"],
            },
        ).json()
        db = client.app.state.store
        with db.connect() as connection:
            for identity, job, created in (
                ("a" * 32, first["id"], 200),
                ("b" * 32, second["id"], 100),
            ):
                connection.execute(
                    "INSERT INTO proofs(id,session,job,name,sha256,size,created,url,state) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,'uploaded')",
                    (
                        identity,
                        first["session"],
                        job,
                        "after.mp4",
                        "c" * 64,
                        10,
                        created,
                        "https://mobile.example/recordings/" + identity,
                    ),
                )
        path = "/recordings/session/" + first["session"]

        def view_latest():
            # The fixture supplies authentication as a Cookie header, not a browser cookie jar.
            redirect = client.get(path, headers=headers, follow_redirects=False)
            assert redirect.status_code == 303
            return client.get(redirect.headers["location"], headers=headers)

        assert client.get(path, follow_redirects=False).headers["location"] == "/login?next=" + path
        response = client.get(path, headers=headers, follow_redirects=False)
        assert response.status_code == 303
        assert response.headers["location"] == "/recordings/" + "b" * 32
        assert view_latest().status_code == 200
        assert selected[-1]["job"] == second["id"]
        # An older job's recording uploaded/retried later must not take over the link.
        with db.connect() as connection:
            connection.execute(
                "UPDATE proofs SET created=999,state='attached' WHERE id=%s", ("a" * 32,)
            )
        assert view_latest().status_code == 200
        assert selected[-1]["job"] == second["id"]
        client.post(
            "/api/requests",
            headers=headers,
            json={
                "source": "private",
                "prompt": "discussion without recording",
                "request_key": "third",
                "session_id": first["session"],
            },
        ).raise_for_status()
        assert view_latest().status_code == 200
        assert selected[-1]["job"] == second["id"]
        assert client.get("/recordings/" + "a" * 32, headers=headers).status_code == 200
        assert selected[-1]["job"] == first["id"]
        calls = bucket.stream.call_count
        assert (
            client.get(path, headers=google_login.headers(BOB), follow_redirects=False).status_code
            == 303
        )
        assert bucket.stream.call_count == calls
