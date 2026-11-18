"""Shared HTTP boundary for provider-owned authentication and queue normalization."""

import re
from collections.abc import Mapping, Sequence
from typing import ClassVar, Protocol, Self

import fastapi
from starlette.concurrency import run_in_threadpool
from starlette.responses import PlainTextResponse

from mobile_dev import provider_sdk, store
from mobile_dev.session_access import ForbiddenRequest


class InvalidRequest(Exception):
    """Provider signature, identity or freshness verification failed."""


class Adapter(Protocol):
    name: ClassVar[str]
    label: ClassVar[str]
    max_body: ClassVar[int]

    @classmethod
    def from_env(cls, db: store.Store, sdk: provider_sdk.Bridge | None, /) -> Self | None: ...

    @staticmethod
    def valid_actor(alias: str) -> bool: ...

    def receive(self, body: bytes, headers: Mapping[str, str], db: store.Store) -> str | None: ...


def mount(app, db, adapters: Sequence[type[Adapter]], sdk):
    """Mount one bounded ingress; adapters retain signature and payload semantics."""
    configured = {}
    for adapter in adapters:
        if (
            not re.fullmatch(r"[a-z][a-z0-9-]{0,31}", adapter.name)
            or adapter.name in configured
            or type(adapter.max_body) is not int
            or not 1 <= adapter.max_body <= 1024 * 1024
        ):
            raise ValueError("Invalid or duplicate provider registration")
        configured[adapter.name] = (adapter, adapter.from_env(db, sdk))

    @app.post("/integrations/{provider_name}/events")
    async def event(provider_name: str, request: fastapi.Request):
        registration = configured.get(provider_name)
        if registration is None:
            raise fastapi.HTTPException(404, "Unknown integration")
        adapter, instance = registration
        if instance is None:
            raise fastapi.HTTPException(404, f"{adapter.label} integration is disabled")
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > adapter.max_body:
                raise fastapi.HTTPException(413, f"{adapter.label} event is too large")
            body.extend(chunk)
        try:
            challenge = await run_in_threadpool(instance.receive, bytes(body), request.headers, db)
        except InvalidRequest:
            raise fastapi.HTTPException(
                401, f"Invalid {adapter.label} signature or timestamp"
            ) from None
        except ForbiddenRequest:
            raise fastapi.HTTPException(403, f"{adapter.label} action is not permitted") from None
        except (OSError, RuntimeError):
            raise fastapi.HTTPException(
                503, f"{adapter.label} integration is unavailable"
            ) from None
        except ValueError:
            raise fastapi.HTTPException(400, f"Malformed {adapter.label} event") from None
        return PlainTextResponse(challenge) if challenge is not None else {"ok": True}
