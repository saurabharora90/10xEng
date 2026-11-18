"""Synthetic file inputs for the real admission reader; no renderer is started."""

import json
import os
import time

import pytest

from mobile_dev import render_admission


def settings(path="~/.local/state/rendering/render-activity.json"):
    return {
        "activity_file": str(path) if path is not None else None,
        "max_age_seconds": 10,
        "min_available_memory_gib": 0,
    }


def update_signal(path, **fields):
    data = json.loads(path.read_text())
    path.write_text(json.dumps(data | {"at": time.time()} | fields))


@pytest.fixture
def render_signal(tmp_path, monkeypatch):
    path = tmp_path / "render-activity.json"
    path.write_text(
        json.dumps(
            {
                "kind": "render-activity",
                "version": 1,
                "writer": "a" * 32,
                "pid": os.getpid(),
                "at": time.time(),
                "ready": True,
                "active": 0,
                "capacity": 2,
                "pending_uploads": 0,
            }
        )
    )
    path.chmod(0o600)
    for key, value in render_admission.Policy(**settings(path)).environment().items():
        monkeypatch.setenv(key, value)
    return path
