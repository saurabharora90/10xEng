"""Synthetic snapshots exercise real admission; malformed/stale inputs fail closed."""

import asyncio
import dataclasses
import json
import os
import plistlib
import time
from types import SimpleNamespace

import pytest
from render_support import render_signal as render_signal
from render_support import update_signal
from test_worker import make_worker

from mobile_dev import preview_build, render_admission


def policy(path):
    return render_admission.Policy(str(path), min_available_memory_gib=0)


def test_explicit_opt_out_skips_rendering_but_still_checks_memory(monkeypatch):
    monkeypatch.delenv("MOBILE_DEV_RENDER_ACTIVITY_FILE", raising=False)
    with pytest.raises(RuntimeError, match="Configure shared-Mac"):
        render_admission.Policy.from_env()
    monkeypatch.setenv("MOBILE_DEV_RENDER_ACTIVITY_FILE", "")
    monkeypatch.setenv("MOBILE_DEV_MIN_AVAILABLE_MEMORY_GIB", "1")
    gate = render_admission.Policy.from_env()
    assert gate.activity_file is None
    monkeypatch.setattr(
        render_admission.psutil, "virtual_memory", lambda: SimpleNamespace(available=0)
    )
    assert render_admission.check(gate) == "memory_pressure"
    monkeypatch.setattr(
        render_admission.psutil, "virtual_memory", lambda: SimpleNamespace(available=2**30)
    )
    assert render_admission.check(gate) == "ready"


def test_rendering_busy_defers_new_preview_boots_and_preserves_existing_preview(
    tmp_path, render_signal
):
    async def run():
        instance = make_worker(tmp_path)
        session = "a" * 32
        instance.args.runtime, instance.args.device_type = "runtime", "type"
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
        build = preview_build.save(
            instance.root, session, app, revision="b" * 40, runtime="runtime", device_type="type"
        )
        instance.save_metadata(session, {"simulator": "device", "preview_build": build})
        instance.admission_policy = policy(render_signal)
        commands = []
        input_sent, stream_started = asyncio.Event(), asyncio.Event()

        async def command(argv, **_options):
            commands.append(argv)
            if "list" in argv:
                return json.dumps(
                    {"devices": {"runtime": [{"udid": "device", "state": "Shutdown"}]}}
                )
            if argv[:2] == ["axe", "button"]:
                input_sent.set()
            return ""

        async def post(endpoint, _body):
            assert endpoint == "/worker/preview"
            return {
                "desired": [session],
                "actions": [{"session": session, "payload": '{"kind":"home"}'}],
            }

        async def stream(selected_session, device):
            assert (selected_session, device) == (session, "device")
            stream_started.set()
            await asyncio.Event().wait()

        instance.command = command
        try:
            update_signal(render_signal, active=1)
            assert await instance.restore_preview(session) is False
            assert not commands and not instance.previews
            update_signal(render_signal, active=0)
            assert await instance.restore_preview(session) is True
            assert session in instance.preview_ready
            update_signal(render_signal, active=1)
            commands.clear()
            instance.post = post
            instance.stream = stream
            tasks = [
                asyncio.create_task(instance.preview()),
                asyncio.create_task(instance.live_preview()),
            ]
            try:
                await asyncio.wait_for(asyncio.gather(input_sent.wait(), stream_started.wait()), 3)
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
            assert instance.previews[session] == "device" and session in instance.preview_ready
            assert any(argv[:2] == ["axe", "button"] for argv in commands)
            assert not any("shutdown" in argv or "boot" in argv for argv in commands)
            update_signal(render_signal, active=0)
        finally:
            await instance.client.aclose()
            instance.lock.close()

    asyncio.run(run())


def test_snapshot_activity_and_memory_control_admission(render_signal, monkeypatch):
    gate = policy(render_signal)
    assert render_admission.check(gate) == "ready"
    update_signal(render_signal, active=1)
    assert render_admission.check(gate) == "rendering_busy"
    update_signal(render_signal, active=2)
    assert render_admission.check(gate) == "rendering_busy"
    update_signal(render_signal, active=0)
    assert render_admission.check(gate) == "ready"
    monkeypatch.setattr(
        render_admission.psutil, "virtual_memory", lambda: SimpleNamespace(available=0)
    )
    assert (
        render_admission.check(dataclasses.replace(gate, min_available_memory_gib=1))
        == "memory_pressure"
    )
    update_signal(render_signal, ready=False)
    assert render_admission.check(gate) == "render_service_not_ready"


@pytest.mark.parametrize(
    "update,reason",
    [
        ({"kind": "other"}, "render_signal_invalid"),
        ({"version": True}, "render_signal_invalid"),
        ({"writer": "other"}, "render_signal_invalid"),
        ({"pid": True}, "render_signal_invalid"),
        ({"pid": 10**400}, "render_signal_invalid"),
        ({"pid": 2147483647}, "render_service_stopped"),
        ({"at": 0}, "render_signal_stale"),
        ({"at": float("nan")}, "render_signal_invalid"),
        ({"at": 10**400}, "render_signal_invalid"),
        ({"at": time.time() + 3600}, "render_signal_stale"),
        ({"ready": "yes"}, "render_signal_invalid"),
        ({"active": True}, "render_signal_invalid"),
        ({"active": -1}, "render_signal_invalid"),
        ({"active": 3}, "render_signal_invalid"),
        ({"capacity": 0}, "render_signal_invalid"),
    ],
)
def test_untrusted_or_stale_snapshot_is_never_idle(render_signal, update, reason):
    original = json.loads(render_signal.read_text())
    render_signal.write_text(json.dumps(original | update))
    assert render_admission.check(policy(render_signal)) == reason


def test_private_regular_signal_required_including_fifo_and_link_cases(render_signal, tmp_path):
    gate = policy(render_signal)
    render_signal.chmod(0o644)
    assert render_admission.check(gate) == "render_signal_invalid"
    render_signal.chmod(0o600)
    os.link(render_signal, tmp_path / "linked")
    assert render_admission.check(gate) == "render_signal_invalid"
    render_signal.unlink()
    render_signal.symlink_to(tmp_path / "linked")
    assert render_admission.check(gate) == "render_signal_invalid"
    render_signal.unlink()
    os.mkfifo(render_signal, mode=0o600)
    assert render_admission.check(gate) == "render_signal_invalid"
    render_signal.unlink()
    assert render_admission.check(gate) == "render_signal_missing"


@pytest.mark.parametrize(
    "pending_uploads,reason",
    [(None, "render_signal_invalid"), (1, "rendering_busy"), (0, "ready")],
)
def test_pending_upload_snapshot_controls_admission(render_signal, pending_uploads, reason):
    update_signal(render_signal, pending_uploads=pending_uploads)
    assert render_admission.check(policy(render_signal)) == reason
