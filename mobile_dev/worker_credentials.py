"""Protected per-Mac credentials for HTTP, Git helpers and preview handshakes."""

import asyncio
import os
import re
from pathlib import Path

import httpx

from mobile_dev import private_files


class CredentialError(RuntimeError):
    """Safe authentication failure without credential or file contents."""


class DeviceToken(httpx.Auth):
    def __init__(self, path):
        self.path = Path(path).expanduser()
        if not path or not self.path.is_absolute():
            raise CredentialError("Configure an absolute worker credential file")

    def headers(self):
        try:
            if self.path.lstat().st_size > 128:
                raise ValueError()
            token = private_files.read_private(self.path)
            if not re.fullmatch(r"mdw_[A-Za-z0-9_-]{43}", token):
                raise ValueError()
        except (OSError, RuntimeError, ValueError):
            raise CredentialError("Worker credential file is unavailable or invalid") from None
        return {"Authorization": "Bearer " + token}

    def auth_flow(self, request):
        try:
            request.headers.update(self.headers())
        except CredentialError:
            raise httpx.RequestError("Worker credential is unavailable", request=request) from None
        yield request

    async def async_auth_flow(self, request):
        try:
            request.headers.update(await asyncio.to_thread(self.headers))
        except CredentialError:
            raise httpx.RequestError("Worker credential is unavailable", request=request) from None
        yield request


def from_env():
    return DeviceToken(os.environ.get("MOBILE_DEV_WORKER_TOKEN_FILE", ""))


def environment():
    return {
        key: os.environ.get(key, "")
        for key in ("MOBILE_DEV_WORKER_TOKEN_FILE", "MOBILE_DEV_WORKER_NAME")
    }
