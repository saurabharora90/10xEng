"""The coordinator's local process boundary for the official TypeScript SDKs."""

import asyncio
import base64
import contextlib
import tempfile
from pathlib import Path
from typing import Literal

import httpx
import pydantic

from mobile_dev import failures, operations


class ErrorEvidence(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(extra="forbid", strict=True)
    provider: Literal["github", "linear"]
    kind: Literal[
        "unavailable",
        "uncertain",
        "rate_limited",
        "unauthorized",
        "credential_rejected",
        "credential_unavailable",
        "invalid_response",
        "not_found",
        "rejected",
        "content_rejected",
        "superseded",
    ]
    status: int = pydantic.Field(ge=0, le=599)
    retry_at: float = pydantic.Field(ge=0, allow_inf_nan=False)


class APIError(Exception):
    """Provider evidence returned by an SDK, without credentials or raw error payloads."""

    def __init__(self, provider, kind, status, retry_at):
        self.provider, self.kind = provider, kind
        self.status, self.retry_at = status, retry_at
        super().__init__(f"{provider} SDK {kind}")


class Bridge:
    def __init__(self):
        self.directory = tempfile.TemporaryDirectory(prefix="mobile-dev-sdk-")
        self.socket = Path(self.directory.name) / "sdk.sock"
        self.client = httpx.Client(
            base_url="http://provider-sdk",
            transport=httpx.HTTPTransport(uds=str(self.socket)),
            # The SDK owns upstream request timing; IPC must not add a second
            # deadline that interrupts a valid SDK retry or throttled request.
            timeout=None,
            trust_env=False,
        )
        self.process = None
        self.watcher = None
        self.failure = None
        self.closing = False

    async def start(self):
        entry = Path(__file__).resolve().parents[1] / "provider-sdk/dist/main.js"
        try:
            self.process = await asyncio.create_subprocess_exec(
                "node", str(entry), str(self.socket), stdout=asyncio.subprocess.PIPE
            )
            self.watcher = asyncio.create_task(self.watch(), name="provider-sdk")
            assert self.process.stdout is not None
            if await self.process.stdout.readline() != b"ready\n":
                raise failures.InvariantViolation("Provider SDK process did not become ready")
            self.check()
        except BaseException:
            await self.close()
            raise

    async def watch(self):
        assert self.process is not None
        code = await self.process.wait()
        if not self.closing:
            self.failure = failures.InvariantViolation("Provider SDK process exited unexpectedly")
            operations.emit(
                "coordinator", "provider_sdk_stopped", severity="ERROR", outcome=f"exit_{code}"
            )

    def check(self):
        if self.failure is not None:
            raise self.failure
        if self.process is None or self.process.returncode is not None:
            raise failures.InvariantViolation("Provider SDK process is not running")

    def call(self, operation, **arguments):
        self.check()
        try:
            response = self.client.post("/call", json={"operation": operation, **arguments})
            response.raise_for_status()
            payload = response.json()
            if not isinstance(payload, dict) or set(payload) not in ({"error"}, {"result"}):
                raise ValueError("Invalid SDK response envelope")
            if "error" in payload:
                error = ErrorEvidence.model_validate(payload["error"])
                if error.provider != operation.split(".")[0]:
                    raise ValueError("SDK error belongs to a different provider")
                raise APIError(error.provider, error.kind, error.status, error.retry_at)
            return payload["result"]
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as error:
            self.failure = failures.InvariantViolation("Provider SDK response was not confirmed")
            operations.emit(
                "coordinator",
                "provider_sdk_failed",
                severity="ERROR",
                error_type=type(error).__name__,
            )
            raise self.failure from error

    def verify(self, provider, secret_path, body, signature):
        try:
            valid = self.call(
                provider + ".verify",
                secretPath=str(secret_path),
                body=base64.b64encode(body).decode("ascii"),
                signature=signature,
            )
        except APIError as error:
            if error.kind == "credential_unavailable":
                raise RuntimeError("Provider signing credential unavailable") from None
            raise
        if type(valid) is not bool:
            self.failure = failures.InvariantViolation("Provider SDK signature result is invalid")
            operations.emit(
                "coordinator",
                "provider_sdk_failed",
                severity="ERROR",
                error_type="InvalidSignatureResult",
            )
            raise self.failure
        return valid

    async def close(self):
        self.closing = True
        async with contextlib.AsyncExitStack() as cleanup:
            cleanup.callback(self.directory.cleanup)
            cleanup.callback(self.client.close)
            if self.process is not None and self.process.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    self.process.terminate()
                await self.process.wait()
            if self.watcher is not None:
                await self.watcher
