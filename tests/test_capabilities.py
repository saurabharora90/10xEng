"""Capability matching is durable and never bypasses session ownership or FIFO."""

import argparse
import asyncio
import json

import pytest
from job_support import start_job

from mobile_dev import capabilities, execution, store


def submit(db, key, requirements=(), session=None):
    return db.submit(key, key, key, "test", "diagnostic", key, session, requirements)


def test_matching_skips_incompatible_job_without_losing_it_or_affinity():
    db = store.Store()
    first = submit(db, "ios", ["platform:darwin", "xcode:26.6"])
    second = submit(db, "other", ["platform:linux"])
    picked = start_job(db, "linux", "ready", capability_labels=["platform:linux"])
    assert picked["id"] == second["id"]
    assert next(x for x in db.snapshot()["jobs"] if x["id"] == first["id"])["state"] == "queued"
    a = start_job(db, "mac", "ready", capability_labels=["xcode:26.6", "platform:darwin"])
    assert a["id"] == first["id"]
    db.finish(a["id"], "mac", a["lease"], "succeeded", "done")
    follow = submit(db, "follow", ["xcode:27.1"], session=a["session"])
    assert start_job(db, "other-mac", "ready", capability_labels=["xcode:27.1"]) is None
    assert start_job(db, "mac", "old toolchain", capability_labels=["xcode:26.6"]) is None
    # Removing requirements on a later job cannot jump the blocked earlier request.
    submit(db, "later", session=a["session"])
    assert start_job(db, "mac", "old toolchain", capability_labels=["xcode:26.6"]) is None
    assert start_job(db, "mac", "updated", capability_labels=["xcode:27.1"])["id"] == follow["id"]


def test_requirements_are_canonical_immutable_and_legacy_claim_clears_stale_labels():
    db = store.Store()
    job = submit(db, "one", ["xcode:26.6", "platform:darwin", "xcode:26.6"])
    assert submit(db, "one", ["platform:darwin", "xcode:26.6"])["id"] == job["id"]
    with pytest.raises(store.Conflict):
        submit(db, "one", [])
    assert (
        start_job(
            db,
            "mac",
            "paused",
            accept_jobs=False,
            capability_labels=["platform:darwin", "xcode:26.6"],
        )
        is None
    )
    assert db.snapshot()["workers"][0]["capabilities"] == ["platform:darwin", "xcode:26.6"]
    restarted = store.Store()
    assert start_job(restarted, "mac", "legacy") is None
    assert restarted.snapshot()["workers"][0]["capabilities"] == []
    assert restarted.snapshot()["jobs"][0]["requirements"] == ["platform:darwin", "xcode:26.6"]
    assert (
        start_job(restarted, "mac", "ready", capability_labels=["platform:darwin", "xcode:26.6"])[
            "id"
        ]
        == job["id"]
    )


def test_discovery_reports_only_verified_tools_and_selected_available_runtime(monkeypatch):
    monkeypatch.setattr(capabilities.sys, "platform", "darwin")
    monkeypatch.setattr(capabilities.platform, "machine", lambda: "arm64")
    monkeypatch.setattr(capabilities.platform, "mac_ver", lambda: ("26.5.1", (), ""))
    monkeypatch.setattr(capabilities.os, "cpu_count", lambda: 8)
    monkeypatch.setattr(capabilities.shutil, "which", lambda _: "/tools/claude")
    runtime = "com.apple.CoreSimulator.SimRuntime.iOS-26-5"

    class Worker:
        args = argparse.Namespace(agent="claude", runtime=runtime)
        available = True

        async def command(self, argv, **_):
            if argv == ["sysctl", "-n", "hw.memsize"]:
                return str(24 * 1024**3)
            if argv == ["claude", "--version"]:
                return "2.1.0 (Claude Code)"
            if argv == ["xcodebuild", "-version"]:
                return "Xcode 26.6\nBuild version 17F113"
            if "--show-sdk-version" in argv:
                return "26.5\n"
            return json.dumps(
                {"runtimes": [{"identifier": runtime, "isAvailable": self.available}]}
            )

    async def run():
        worker = Worker()
        labels = await capabilities.discover(worker)
        assert set(labels) == {
            "platform:darwin",
            "os:macos:26.5.1",
            "cpu-cores:8",
            "memory-gib:24",
            "agent-version:claude:2.1.0",
            "arch:arm64",
            "agent:claude",
            "xcode:26.6",
            "sdk:iphonesimulator:26.5",
            "simulator:ios",
            "runtime:" + runtime,
        }
        worker.available = False
        labels = await capabilities.discover(worker)
        assert "simulator:ios" not in labels and "runtime:" + runtime not in labels

    asyncio.run(run())


@pytest.mark.parametrize("value", ["one", [None], ["bad label"], ["a"] * 65])
def test_invalid_capabilities_are_rejected(value):
    with pytest.raises(ValueError):
        capabilities.normalize(value)


@pytest.mark.parametrize("failure", [execution.CommandTimeout, execution.Aborted])
def test_optional_probe_timeout_is_omitted_but_cancellation_propagates(monkeypatch, failure):
    monkeypatch.setattr(capabilities.sys, "platform", "darwin")
    monkeypatch.setattr(capabilities.shutil, "which", lambda _: "/tools/claude")

    class Worker:
        args = argparse.Namespace(agent="claude", runtime="missing")

        async def command(self, *_, **__):
            raise failure("probe stopped")

    async def run():
        if failure is execution.Aborted:
            with pytest.raises(execution.Aborted):
                await capabilities.discover(Worker())
        else:
            labels = await capabilities.discover(Worker())
            assert "agent:claude" not in labels
            assert not any(
                x.startswith(("xcode:", "sdk:", "runtime:", "memory-gib:")) for x in labels
            )
            assert "simulator:ios" not in labels

    asyncio.run(run())
