"""Private GCS recordings with stable, session-authorized browser links."""

import os
import re
import threading

import google.auth
import google.auth.exceptions
from google.api_core import exceptions
from google.cloud import storage

from mobile_dev import git_access

CHUNK_BYTES = 1024 * 1024


class Unavailable(RuntimeError):
    """Safe storage failure; retain local recordings for retry."""


def from_env():
    bucket = os.environ.get("MOBILE_DEV_RECORDINGS_BUCKET", "")
    if not bucket:
        return None
    return Recordings(bucket, os.environ.get("MOBILE_DEV_PUBLIC_URL", ""))


class Recordings:
    def __init__(self, bucket, public_url, *, client=None, credentials=None):
        if not re.fullmatch(r"[a-z0-9][a-z0-9._-]{1,220}[a-z0-9]", bucket):
            raise ValueError("Configure a valid private recordings bucket")
        self.bucket = bucket
        self.public_url = git_access.validate_server(public_url)
        self.client, self.credentials = client, credentials
        self.lock = threading.Lock()

    def connect(self):
        with self.lock:
            if self.client is None:
                self.credentials, project = google.auth.default(
                    scopes=["https://www.googleapis.com/auth/cloud-platform"]
                )
                self.client = storage.Client(project=project, credentials=self.credentials)
            return self.client

    def blob(self, proof):
        if not all(re.fullmatch(r"[a-f0-9]{32}", proof[key]) for key in ("id", "session")):
            raise ValueError("Invalid recording identity")
        if not re.fullmatch(r"[a-f0-9]{64}", proof["sha256"]):
            raise ValueError("Invalid recording checksum")
        return (
            self.connect()
            .bucket(self.bucket)
            .blob(
                f"recordings/{proof['session']}/{proof['id']}/{proof['sha256']}.mp4",
                chunk_size=8 * 1024 * 1024,
            )
        )

    def upload(self, filename, proof):
        try:
            blob = self.blob(proof)
            blob.metadata = {"sha256": proof["sha256"]}
            blob.cache_control = "private, max-age=0, no-store"
            try:
                blob.upload_from_filename(
                    filename, content_type="video/mp4", if_generation_match=0, timeout=120
                )
            except exceptions.PreconditionFailed:
                # A lost response can leave an accepted upload without a DB URL.
                blob.reload(timeout=30)
                if (
                    blob.size != proof["size"]
                    or (blob.metadata or {}).get("sha256") != proof["sha256"]
                ):
                    raise Unavailable(
                        "Stored recording differs; local recording retained"
                    ) from None
            return f"{self.public_url}/recordings/{proof['id']}"
        except (exceptions.GoogleAPICallError, google.auth.exceptions.GoogleAuthError, OSError):
            raise Unavailable("Recording upload unavailable; local recording retained") from None

    def stream(self, proof, start, end):
        """Serve immutable GCS ranges with at most one MiB buffered per request."""
        try:
            blob = self.blob(proof)
            blob.reload(timeout=30)
            generation = blob.generation
            if (
                blob.size != proof["size"]
                or (blob.metadata or {}).get("sha256") != proof["sha256"]
                or generation is None
            ):
                raise Unavailable("Stored recording is unavailable")
        except (exceptions.GoogleAPICallError, google.auth.exceptions.GoogleAuthError):
            raise Unavailable("Recording playback is temporarily unavailable") from None

        def chunks():
            for offset in range(start, end + 1, CHUNK_BYTES):
                last = min(end, offset + CHUNK_BYTES - 1)
                try:
                    data = blob.download_as_bytes(
                        start=offset,
                        end=last,
                        if_generation_match=int(generation),
                        checksum="auto",
                        timeout=30,
                    )
                except (exceptions.GoogleAPICallError, google.auth.exceptions.GoogleAuthError):
                    raise Unavailable("Recording playback interrupted; retry playback") from None
                if len(data) != last - offset + 1:
                    raise Unavailable("Recording playback interrupted; retry playback")
                yield data

        return chunks()


def byte_range(header, size):
    """Parse a single HTTP byte range; reject unsupported or unsatisfiable ranges."""
    if not header:
        return 0, size - 1
    match = re.fullmatch(r"bytes=([0-9]{0,20})-([0-9]{0,20})", header)
    if not match or not any(match.groups()):
        raise ValueError("Unsupported byte range")
    first, last = match.groups()
    if first:
        start, end = int(first), min(int(last), size - 1) if last else size - 1
    else:
        start, end = max(0, size - int(last)), size - 1
    if start > end or start >= size:
        raise ValueError("Unsatisfiable byte range")
    return start, end
