"""Prepare simulator recordings for PR playback without modifying the capture."""

import argparse
import os
import subprocess
import tempfile
from pathlib import Path

MAX_BYTES = 100 * 1024 * 1024


def prepare(source: Path, output: Path):
    """Encode a compact H.264 MP4 at 2x, preserving audio when present."""
    if source.is_symlink() or not source.is_file() or source.resolve() == output.resolve():
        raise ValueError("A separate, regular source recording is required")
    output.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if output.is_symlink():
        raise ValueError("Prepared recording cannot be a symbolic link")
    if output.exists():
        if not 32 < output.stat().st_size <= MAX_BYTES:
            raise ValueError("Prepared recording exceeds the upload limit or is empty")
        return output
    with tempfile.TemporaryDirectory(prefix="encode-", dir=output.parent) as directory:
        temporary = Path(directory) / "video.mp4"
        subprocess.run(
            [
                "ffmpeg",
                "-nostdin",
                "-hide_banner",
                "-loglevel",
                "error",
                "-i",
                str(source),
                "-map",
                "0:v:0",
                "-map",
                "0:a:0?",
                "-map_metadata",
                "-1",
                "-vf",
                r"setpts=(PTS-STARTPTS)/2,scale=-2:min(1280\,ih)",
                "-af",
                "atempo=2",
                "-r",
                "24",
                "-c:v",
                "libx264",
                "-preset",
                "fast",
                "-crf",
                "28",
                "-pix_fmt",
                "yuv420p",
                "-c:a",
                "aac",
                "-b:a",
                "96k",
                "-movflags",
                "+faststart",
                str(temporary),
            ],
            check=True,
            timeout=600,
        )
        if not 32 < temporary.stat().st_size <= MAX_BYTES:
            raise ValueError("Compressed recording exceeds the 100 MiB upload limit or is empty")
        temporary.chmod(0o600)
        os.replace(temporary, output)
    return output


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    print(prepare(args.source, args.output))


if __name__ == "__main__":
    main()
