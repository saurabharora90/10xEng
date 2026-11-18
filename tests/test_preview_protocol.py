"""Audio uses the existing authenticated media channel and bounded packet format."""

import shutil
import struct
import subprocess
from pathlib import Path

import pytest

from mobile_dev import preview_protocol


def audio(*, timestamp=12345, rate=48000, channels=2, frames=128):
    return struct.pack(">BdIB", 4, timestamp, rate, channels) + b"\0" * (frames * channels * 4)


@pytest.mark.parametrize("packet", [audio(), audio(channels=1), b"\1" + b"\0" * 8 + b"video"])
def test_valid_media(packet):
    assert preview_protocol.valid_packet(packet)


@pytest.mark.parametrize(
    "packet",
    [
        b"",
        b"\5" + b"\0" * 20,
        audio()[:-1],
        audio(frames=0),
        audio(frames=8193),
        audio(channels=3),
        audio(channels=0),
        audio(rate=7999),
        audio(rate=192001),
        audio(timestamp=float("nan")),
        audio(timestamp=float("inf")),
        audio(timestamp=-1),
        audio(timestamp=9_007_199_254_741),
    ],
)
def test_rejects_invalid_audio(packet):
    assert not preview_protocol.valid_packet(packet)


@pytest.mark.parametrize("script", ["audio_bridge.cjs", "preview_playback.cjs"])
def test_media_behavior(script):
    if not shutil.which("node"):
        pytest.skip("Node is required for media behavior checks")
    result = subprocess.run(
        ["node", str(Path(__file__).with_name(script))],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode == 0, result.stdout + result.stderr
