"""One session slot shared by jobs and on-demand viewers, with durable expiry."""

import concurrent.futures
import plistlib
import threading
from types import SimpleNamespace

import pytest
from job_support import start_job

from mobile_dev import preview_build, store
from mobile_dev import session_lifecycle as lifecycle


def setup_sessions(tmp_path, count=3):
    db = store.Store()
    sessions = []
    for i in range(count):
        job = db.submit(str(i), "owner", str(i), "test", "diagnostic", str(i))
        claimed = start_job(db, "mac", "test", max_active_sessions=1)
        assert claimed["id"] == job["id"]
        db.finish(claimed["id"], "mac", claimed["lease"], "succeeded", "done")
        sessions.append(job["session"])
    return db, sessions


def test_saved_sessions_are_free_jobs_and_viewers_share_one_slot(tmp_path):
    db, (a, b, c) = setup_sessions(tmp_path)
    assert db.worker_status("mac")["reserved_sessions"] == 0
    viewer = lifecycle.view(db, a)
    assert lifecycle.plan(db, "other") == []
    assert lifecycle.plan(db, "mac") == [a]
    lifecycle.acknowledge(db, "mac", a, "active")
    follow = db.submit("follow", "owner", "0", "same", "diagnostic", "follow", a)
    job = start_job(db, "mac", "test", max_active_sessions=1)
    assert job["id"] == follow["id"]
    assert db.worker_status("mac")["reserved_sessions"] == 1
    db.submit("other", "owner", "1", "other", "diagnostic", "other", b)
    db.finish(job["id"], "mac", job["lease"], "succeeded", "done")
    assert start_job(db, "mac", "test", max_active_sessions=1) is None
    lifecycle.leave(db, viewer)
    with db.connect() as connection:
        connection.execute("UPDATE preview_requests SET keep_until=0 WHERE session=%s", (a,))
    assert lifecycle.plan(db, "mac") == []
    # Shutdown acknowledgement, not an elapsed timestamp, releases simulator capacity.
    assert db.worker_status("mac")["reserved_sessions"] == 1
    lifecycle.acknowledge(db, "mac", a, "idle")
    assert start_job(db, "mac", "test", max_active_sessions=1)["session"] == b


def test_simultaneous_opens_deduplicate_and_queue_other_sessions(tmp_path):
    db, (a, b, c) = setup_sessions(tmp_path)
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        viewers = list(pool.map(lambda _: lifecycle.view(db, a), range(8)))
    lifecycle.view(db, b)
    assert lifecycle.plan(db, "mac") == [a]
    assert db.worker_status("mac")["reserved_sessions"] == 1
    for identity in viewers:
        lifecycle.leave(db, identity)
    with db.connect() as connection:
        connection.execute("UPDATE preview_requests SET keep_until=0 WHERE session=%s", (a,))
    lifecycle.plan(db, "mac")
    lifecycle.acknowledge(db, "mac", a, "idle")
    assert lifecycle.plan(db, "mac") == [b]


def test_job_claim_and_preview_plan_cannot_acquire_two_default_slots(tmp_path):
    db, (a, b) = setup_sessions(tmp_path, 2)
    with db.connect() as connection:
        connection.execute("DELETE FROM worker_capacity WHERE worker='mac'")
    lifecycle.view(db, a)
    db.submit("follow", "owner", "1", "other", "diagnostic", "work", b)
    barrier = threading.Barrier(2)

    def claim():
        barrier.wait()
        return start_job(db, "mac", "test")

    def preview():
        barrier.wait()
        return lifecycle.plan(db, "mac")

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        job, desired = pool.submit(claim), pool.submit(preview)
        job, desired = job.result(), desired.result()
    assert (job is None and desired == [a]) or (job["session"] == b and desired == [])
    assert db.worker_status("mac")["reserved_sessions"] == 1


def test_session_expiry_uses_21_day_inactivity_boundary(tmp_path, monkeypatch):
    db, (session,) = setup_sessions(tmp_path, 1)
    now = [100 + lifecycle.TTL - 0.001]
    monkeypatch.setattr(lifecycle, "time", SimpleNamespace(time=lambda: now[0]))
    with db.connect() as connection:
        connection.execute("UPDATE session_lifecycle SET touched=100")
    assert lifecycle.expiry_candidates(db, "mac") == []
    now[0] += 0.002
    assert [row["id"] for row in lifecycle.expiry_candidates(db, "mac")] == [session]


def test_restart_and_day_later_open_preserve_affinity_without_jobs(tmp_path, monkeypatch):
    db, (a,) = setup_sessions(tmp_path, 1)
    original = [j["id"] for j in db.snapshot()["jobs"]]
    now = lifecycle.time.time()
    monkeypatch.setattr(lifecycle.time, "time", lambda: now + 86400)
    restarted = store.Store()
    assert lifecycle.expiry_candidates(restarted, "mac") == []
    lifecycle.view(restarted, a)
    assert lifecycle.plan(restarted, "other") == []
    assert lifecycle.plan(restarted, "mac") == [a]
    assert [j["id"] for j in restarted.snapshot()["jobs"]] == original


def test_expiry_tombstone_cannot_reopen_and_pending_proof_blocks_cleanup(tmp_path, monkeypatch):
    db, (a, b) = setup_sessions(tmp_path, 2)
    jobs = db.snapshot()["jobs"]
    with db.connect() as connection:
        connection.execute(
            "INSERT INTO proofs(id,session,job,name,sha256,size,created) VALUES(%s,%s,%s,%s,%s,%s,%s)",
            ("p", b, jobs[1]["id"], "after.mp4", "a" * 64, 100, 0),
        )
        connection.execute(
            "UPDATE session_lifecycle SET touched=0,pr_url=%s",
            ("https://github.com/example/repo/pull/1",),
        )
    assert lifecycle.expiry_candidates(db, "other") == []
    assert [row["id"] for row in lifecycle.expiry_candidates(db, "mac")] == [a]
    with pytest.raises(store.Conflict, match="expired"):
        db.set_session_state(a, "open")
    with pytest.raises(ValueError):
        lifecycle.view(db, a)
    lifecycle.cleaned(db, "mac", a)
    snapshot = db.snapshot()
    assert snapshot["sessions"][0]["state"] == "expired"
    assert snapshot["sessions"][0]["title"] == "Expired session"
    assert snapshot["sessions"][0]["pr_url"].endswith("/1")
    assert snapshot["jobs"][0]["prompt"] == ""
    assert snapshot["sessions"][1]["state"] == "open"


def test_active_viewer_and_job_prevent_expiry(tmp_path):
    db, (a, b) = setup_sessions(tmp_path, 2)
    lifecycle.view(db, a)
    db.submit("follow", "owner", "1", "run", "diagnostic", "follow", b)
    start_job(db, "mac", "test", max_active_sessions=1)
    with db.connect() as connection:
        connection.execute("UPDATE session_lifecycle SET touched=0")
    assert lifecycle.expiry_candidates(db, "mac") == []


def test_saved_build_is_independent_and_checksum_and_compatibility_are_enforced(tmp_path):
    installed = tmp_path / "derived" / "Demo.app"
    installed.mkdir(parents=True)
    (installed / "Info.plist").write_bytes(
        plistlib.dumps(
            {
                "CFBundleIdentifier": "example.app",
                "CFBundleSupportedPlatforms": ["iPhoneSimulator"],
                "MinimumOSVersion": "17.0",
            }
        )
    )
    (installed / "executable").write_bytes(b"binary")
    metadata = preview_build.save(
        tmp_path / "state",
        "a" * 32,
        installed,
        revision="b" * 40,
        runtime="ios-26",
        device_type="iphone",
    )
    (installed / "executable").unlink()
    app = preview_build.load(
        tmp_path / "state", "a" * 32, metadata, runtime="ios-26", device_type="iphone"
    )
    assert app.is_dir() and metadata["bundle_id"] == "example.app"
    with pytest.raises(ValueError, match="incompatible"):
        preview_build.load(
            tmp_path / "state", "a" * 32, metadata, runtime="ios-27", device_type="iphone"
        )
    for field in ("architecture", "device_type"):
        with pytest.raises(ValueError, match="incompatible"):
            preview_build.load(
                tmp_path / "state",
                "a" * 32,
                metadata | {field: "different"},
                runtime="ios-26",
                device_type="iphone",
            )
    with pytest.raises(ValueError, match="outside its session"):
        preview_build.load(
            tmp_path / "state",
            "a" * 32,
            metadata | {"path": str(installed)},
            runtime="ios-26",
            device_type="iphone",
        )
    (installed / "external").symlink_to(tmp_path)
    with pytest.raises(ValueError, match="external symlink"):
        preview_build.save(
            tmp_path / "state",
            "a" * 32,
            installed,
            revision="b" * 40,
            runtime="ios-26",
            device_type="iphone",
        )
    (app / "executable").write_bytes(b"corruption")
    with pytest.raises(ValueError, match="checksum"):
        preview_build.load(
            tmp_path / "state", "a" * 32, metadata, runtime="ios-26", device_type="iphone"
        )


def test_unregistered_local_proof_protects_session_before_expiry(tmp_path):
    db, (a,) = setup_sessions(tmp_path, 1)
    with db.connect() as connection:
        connection.execute("UPDATE session_lifecycle SET touched=0")
    assert lifecycle.expiry_candidates(db, "mac", protected=[a]) == []
    assert db.snapshot()["sessions"][0]["state"] == "open"


def test_preview_pruning_preserves_current_and_other_sessions_and_rejects_unsafe_paths(tmp_path):
    app = tmp_path / "Demo.app"
    app.mkdir()
    (app / "Info.plist").write_bytes(
        plistlib.dumps(
            {
                "CFBundleIdentifier": "example.app",
                "CFBundleSupportedPlatforms": ["iPhoneSimulator"],
            }
        )
    )
    root = tmp_path / "state"
    session = "a" * 32
    options = dict(revision="b" * 40, runtime="ios", device_type="iphone")
    previous = preview_build.save(root, session, app, **options)
    current = preview_build.save(root, session, app, **options)
    other = preview_build.save(root, "b" * 32, app, **options)
    parent = root / "preview-builds" / session
    linked = parent / "build-linked"
    linked.symlink_to((root / other["path"]).parent)
    notes = parent / "notes"
    notes.mkdir()
    for path in (other["path"], "../outside/App.app", str(linked / "App.app")):
        with pytest.raises(ValueError, match="outside its session or unavailable"):
            preview_build.prune(root, session, current | {"path": path})
        assert (root / previous["path"]).exists()
    preview_build.prune(root, session, current)
    assert not (root / previous["path"]).parent.exists()
    assert (root / current["path"]).is_dir()
    assert (root / other["path"]).is_dir() and linked.is_symlink() and notes.is_dir()
    preview_build.prune(root, session, current)


def test_disconnect_grace_reuses_slot_then_requires_shutdown_confirmation(tmp_path, monkeypatch):
    from types import SimpleNamespace

    clock = {"now": 1000.0}
    monkeypatch.setattr(lifecycle, "time", SimpleNamespace(time=lambda: clock["now"]))
    monkeypatch.setenv("MOBILE_DEV_PREVIEW_GRACE_SECONDS", "3")
    db, (a,) = setup_sessions(tmp_path, 1)
    viewer = lifecycle.view(db, a)
    assert lifecycle.plan(db, "mac") == [a]
    lifecycle.acknowledge(db, "mac", a, "active")
    lifecycle.leave(db, viewer)
    clock["now"] += 2
    assert lifecycle.plan(db, "mac") == [a]
    again = lifecycle.view(db, a)
    assert lifecycle.plan(db, "mac") == [a]
    assert db.worker_status("mac")["reserved_sessions"] == 1
    lifecycle.leave(db, again)
    clock["now"] += 4
    assert lifecycle.plan(db, "mac") == []
    assert db.worker_status("mac")["reserved_sessions"] == 1
    lifecycle.acknowledge(db, "mac", a, "idle")
    assert db.worker_status("mac")["reserved_sessions"] == 0


def test_unassigned_inactive_queue_expires_without_a_mac_cleanup():
    db = store.Store()
    db.submit("Never started", "owner", "source", "old task", "agent", "old")
    with db.connect() as connection:
        connection.execute("UPDATE session_lifecycle SET touched=0")
    assert lifecycle.expiry_candidates(db, "mac") == []
    snapshot = db.snapshot()
    assert snapshot["sessions"][0]["state"] == "expired"
    assert snapshot["sessions"][0]["title"] == "Expired session"
    assert snapshot["jobs"][0]["state"] == "cancelled"
    assert snapshot["jobs"][0]["prompt"] == ""


def test_completed_job_reserves_unconfirmed_simulator_until_shutdown_and_finish_is_idempotent(
    tmp_path,
):
    db, (a, b) = setup_sessions(tmp_path, 2)
    db.submit("follow", "owner", "0", "work", "diagnostic", "follow", a)
    job = start_job(db, "mac", "test", max_active_sessions=1)
    db.finish(job["id"], "mac", job["lease"], "succeeded", "done", simulator_active=True)
    assert db.worker_status("mac")["reserved_sessions"] == 1
    db.submit("other", "owner", "1", "work", "diagnostic", "other", b)
    assert start_job(db, "mac", "test", max_active_sessions=1) is None
    assert lifecycle.plan(db, "mac") == []
    lifecycle.acknowledge(db, "mac", a, "idle")
    # A retry after a lost finish response cannot re-reserve the stopped device.
    db.finish(job["id"], "mac", job["lease"], "succeeded", "done", simulator_active=True)
    assert db.worker_status("mac")["reserved_sessions"] == 0
    assert start_job(db, "mac", "test", max_active_sessions=1)["session"] == b
