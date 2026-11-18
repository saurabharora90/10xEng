"""Read-only Google broker with deployment-owned resources and bounded responses."""

import base64
import json
import os
import re
import threading
from pathlib import Path
from urllib.parse import quote

import google.auth
import google.auth.exceptions
import google.auth.transport.requests
import httpx

CHUNK_BYTES = 1024 * 1024


class Rejected(RuntimeError):
    """Safe broker failure; upstream bodies and credentials must not be exposed."""


class Policy:
    def __init__(self, value):
        try:
            if not isinstance(value, dict) or set(value) != {"objects"}:
                raise ValueError()
            objects = value["objects"]
            if not isinstance(objects, list) or len(objects) > 32:
                raise ValueError()
            self.objects = []
            for item in objects:
                if set(item) != {"uri_prefix", "name_pattern", "max_bytes", "bootstrap"}:
                    raise ValueError()
                prefix = item["uri_prefix"]
                if not re.fullmatch(r"gs://[a-z0-9][a-z0-9._-]{1,221}/[A-Za-z0-9_/-]+/", prefix):
                    raise ValueError()
                if any(part in (".", "..") for part in prefix.split("/")[3:]):
                    raise ValueError()
                if type(item["max_bytes"]) is not int or not 1 <= item["max_bytes"] <= 2**32:
                    raise ValueError()
                if type(item["bootstrap"]) is not bool:
                    raise ValueError()
                pattern = item["name_pattern"]
                if not isinstance(pattern, str) or not 1 <= len(pattern) <= 256:
                    raise ValueError()
                self.objects.append(
                    (prefix, re.compile(pattern), item["max_bytes"], item["bootstrap"])
                )
        except (KeyError, TypeError, ValueError, re.error):
            raise RuntimeError("Invalid cloud-read resource configuration") from None

    def object_limit(self, uri, *, bootstrap=False):
        if not isinstance(uri, str) or not re.fullmatch(r"gs://[A-Za-z0-9._/-]{1,1024}", uri):
            raise Rejected("Object is not approved")
        if any(part in (".", "..", "") for part in uri[5:].split("/")):
            raise Rejected("Object is not approved")
        for prefix, pattern, limit, allowed in self.objects:
            if uri.startswith(prefix) and pattern.fullmatch(uri[len(prefix) :]):
                if bootstrap and not allowed:
                    raise Rejected("Object is not approved for bootstrap")
                return limit
        raise Rejected("Object is not approved")


def from_env():
    path = os.environ.get("MOBILE_DEV_CLOUD_READS_PATH")
    if not path:
        return None
    try:
        data = Path(path).read_bytes()
        if len(data) > 65536:
            raise ValueError()
        return Reader(Policy(json.loads(data)))
    except (OSError, ValueError):
        raise RuntimeError("Cannot load cloud-read resource configuration") from None


class Reader:
    def __init__(self, policy, *, credentials=None, transport=None):
        self.policy, self.credentials, self.transport = policy, credentials, transport
        self.lock = threading.Lock()

    def _headers(self, method, url):
        try:
            # Google credentials refresh automatically here, never on a Mac.
            with self.lock:
                if self.credentials is None:
                    self.credentials, _ = google.auth.default(
                        scopes=["https://www.googleapis.com/auth/cloud-platform"]
                    )
                headers = {}
                self.credentials.before_request(
                    google.auth.transport.requests.Request(), method, url, headers
                )
                return headers
        except google.auth.exceptions.GoogleAuthError:
            raise Rejected("Coordinator Google authentication is unavailable") from None

    def _read(self, url, *, limit, headers=None, params=None):
        headers = self._headers("GET", url) | (headers or {})
        try:
            with httpx.Client(
                transport=self.transport, trust_env=False, timeout=60, follow_redirects=False
            ) as client:
                with client.stream("GET", url, headers=headers, params=params) as response:
                    if response.status_code not in (200, 206):
                        raise Rejected(f"Google read failed (HTTP {response.status_code})")
                    data = bytearray()
                    for block in response.iter_raw():
                        if len(data) + len(block) > limit:
                            raise Rejected("Google read exceeds its response limit")
                        data.extend(block)
                    return response.status_code, response.headers, bytes(data)
        except httpx.HTTPError:
            raise Rejected("Google read is unavailable") from None

    def object(self, uri, offset, length, generation=None, *, bootstrap=False):
        limit = self.policy.object_limit(uri, bootstrap=bootstrap)
        if type(offset) is not int or not 0 <= offset < limit:
            raise Rejected("Invalid object offset")
        if type(length) is not int or not 1 <= length <= CHUNK_BYTES:
            raise Rejected("Invalid object chunk length")
        if generation is not None and not re.fullmatch(r"[1-9][0-9]{0,29}", str(generation)):
            raise Rejected("Invalid object generation")
        if offset and generation is None:
            raise Rejected("Subsequent chunks require the original object generation")
        bucket, name = uri[5:].split("/", 1)
        url = f"https://storage.googleapis.com/storage/v1/b/{bucket}/o/{quote(name, safe='')}"
        params = {"alt": "media"}
        if generation is not None:
            params["generation"] = str(generation)
        status, headers, data = self._read(
            url,
            limit=length,
            headers={"Range": f"bytes={offset}-{offset + length - 1}", "Accept-Encoding": "gzip"},
            params=params,
        )
        version = headers.get("x-goog-generation", "")
        if (
            not re.fullmatch(r"[1-9][0-9]{0,29}", version)
            or generation is not None
            and version != str(generation)
        ):
            raise Rejected("Object generation was not confirmed")
        if status == 206:
            match = re.fullmatch(
                r"bytes ([0-9]+)-([0-9]+)/([0-9]+)", headers.get("content-range", "")
            )
            if not match:
                raise Rejected("Object range was not confirmed")
            start, end, total = map(int, match.groups())
            if (
                start != offset
                or end != min(offset + length, total) - 1
                or len(data) != end - start + 1
            ):
                raise Rejected("Object range was not confirmed")
        else:
            total = len(data)
            if offset or headers.get("content-length") != str(total):
                raise Rejected("Object range was not confirmed")
        if not 0 < total <= limit or not data:
            raise Rejected("Object exceeds its configured size limit or is empty")
        return {"data": base64.b64encode(data).decode(), "total": total, "generation": version}
