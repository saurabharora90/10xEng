"""Real encoding checks for worker-owned PR recordings."""

import json
import shutil
import subprocess

import pytest

from mobile_dev import proof_video


@pytest.mark.parametrize("audio", [False, True])
def test_prepared_video_is_sped_up_compressed_and_retryable(tmp_path, audio):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg and ffprobe required for the real encoding check")
    source, output = tmp_path / "capture.mp4", tmp_path / ".prepared/demo.mp4"
    command = [
        "ffmpeg",
        "-nostdin",
        "-v",
        "error",
        "-f",
        "lavfi",
        "-i",
        "testsrc2=size=720x1440:rate=30:duration=3",
    ]
    if audio:
        command += ["-f", "lavfi", "-i", "sine=frequency=440:duration=3", "-c:a", "aac"]
    subprocess.run(command + ["-c:v", "libx264", "-preset", "ultrafast", str(source)], check=True)
    original = source.read_bytes()
    assert proof_video.prepare(source, output) == output
    prepared = output.read_bytes()
    metadata = json.loads(
        subprocess.check_output(
            ["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(output)]
        )
    )
    video = next(s for s in metadata["streams"] if s["codec_type"] == "video")
    assert video["codec_name"] == "h264" and video["height"] <= 1280
    assert video["r_frame_rate"] == "24/1"
    assert 1.4 <= float(metadata["format"]["duration"]) <= 1.7
    assert any(s["codec_type"] == "audio" for s in metadata["streams"]) == audio
    assert 32 < len(prepared) < len(original)
    modified = output.stat().st_mtime_ns
    assert proof_video.prepare(source, output) == output
    assert output.stat().st_mtime_ns == modified and output.read_bytes() == prepared
    assert source.read_bytes() == original


def test_invalid_capture_preserves_original_without_partial_output(tmp_path):
    if not shutil.which("ffmpeg"):
        pytest.skip("FFmpeg required")
    source, output = tmp_path / "capture.mp4", tmp_path / ".prepared/demo.mp4"
    source.write_bytes(b"incomplete recording")
    with pytest.raises(subprocess.CalledProcessError):
        proof_video.prepare(source, output)
    assert source.read_bytes() == b"incomplete recording" and not output.exists()
