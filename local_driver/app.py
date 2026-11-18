"""Loopback-only client sending signed test events to a deployed coordinator."""

import argparse
import hashlib
import ipaddress
import json
import os
import uuid
from pathlib import Path
from typing import Literal

import fastapi
import httpx
import pydantic
import uvicorn
from fastapi.responses import FileResponse, JSONResponse

from local_driver import events

ROOT = Path(__file__).parent / "static"


class Session(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(extra="forbid", hide_input_in_errors=True)
    id: uuid.UUID
    provider: Literal["slack", "linear"]
    created_at: str = pydantic.Field(max_length=64)
    thread: str = pydantic.Field(pattern=r"^[0-9]{1,20}\.[0-9]{1,10}$")
    issue: uuid.UUID
    title: str = pydantic.Field(min_length=1, max_length=120)


class Delivery(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(extra="forbid", hide_input_in_errors=True)
    provider: Literal["slack", "linear"]
    request_id: uuid.UUID
    prompt: str = pydantic.Field(min_length=1, max_length=28000)
    created_at: str = pydantic.Field(max_length=64)
    session: Session | None = None

    @pydantic.model_validator(mode="after")
    def validate_input(self):
        if not self.prompt.strip() or not events.valid_time(self.created_at):
            raise ValueError("Describe the request and supply its creation time")
        if self.session and (
            self.session.provider != self.provider or not events.valid_time(self.session.created_at)
        ):
            raise ValueError("Select a session from the same provider")
        return self


def create_app(config_path=None, *, transport=None):
    if os.environ.get("K_SERVICE"):
        raise RuntimeError("The webhook driver runs only on localhost")
    config = events.load(config_path or os.environ.get("MOBILE_DEV_DRIVER_CONFIG", ""))
    app = fastapi.FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    @app.middleware("http")
    async def local_boundary(request, call_next):
        try:
            host = request.url.hostname
            peer = request.client.host if request.client else ""
            allowed = (
                host in ("localhost", "127.0.0.1", "::1") and ipaddress.ip_address(peer).is_loopback
            )
        except ValueError:
            allowed = False
        if not allowed:
            return JSONResponse({"detail": "Loopback access required"}, status_code=403)
        if request.method == "POST":
            origin = request.headers.get("origin")
            if request.headers.get("content-type", "").split(";")[0] != "application/json" or (
                origin and origin != str(request.base_url).rstrip("/")
            ):
                return JSONResponse({"detail": "Same-origin JSON required"}, status_code=403)
            body = bytearray()
            async for block in request.stream():
                if len(body) + len(block) > 256 * 1024:
                    return JSONResponse({"detail": "Delivery too large"}, status_code=413)
                body.extend(block)
            request._body = bytes(body)
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; style-src 'self'; script-src 'self'; connect-src 'self'; frame-ancestors 'none'; form-action 'self'"
        )
        return response

    @app.get("/")
    def index():
        return FileResponse(ROOT / "index.html")

    @app.get("/static/{name}")
    def static(name: Literal["app.js", "style.css"]):
        return FileResponse(ROOT / name)

    @app.get("/api/config")
    def public_config():
        public = {
            **config,
            "providers": {
                name: {key: value for key, value in settings.items() if key != "secret_file"}
                for name, settings in config["providers"].items()
            },
        }
        target = hashlib.sha256(json.dumps(public, sort_keys=True).encode()).hexdigest()
        return {
            "providers": list(config["providers"]),
            "dashboard_url": config["browser_url"],
            "target_id": target,
        }

    @app.post("/api/deliver")
    async def deliver(body: Delivery):
        if body.provider not in config["providers"]:
            raise fastapi.HTTPException(400, "Provider is not configured")
        try:
            encoded, headers, receipt = events.event(
                config,
                body.provider,
                body.request_id,
                body.prompt,
                body.created_at,
                body.session.model_dump(mode="json") if body.session else None,
            )
            async with httpx.AsyncClient(
                transport=transport, trust_env=False, timeout=15, follow_redirects=False
            ) as client:
                response = await client.post(
                    config["api_url"] + f"/integrations/{body.provider}/events",
                    content=encoded,
                    headers=headers,
                )
            if response.status_code != 200:
                raise fastapi.HTTPException(
                    502,
                    f"Coordinator returned HTTP {response.status_code}; retry the same delivery after resolving the error",
                )
        except httpx.HTTPError:
            raise fastapi.HTTPException(
                502, "Delivery not confirmed; retry the same delivery"
            ) from None
        except (OSError, RuntimeError, ValueError):
            raise fastapi.HTTPException(
                503, "Signing credential unavailable; no delivery confirmed"
            ) from None
        return {"request_id": str(body.request_id), "acknowledged": True, **receipt}

    return app


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("Choose a localhost port between 1 and 65535")
    uvicorn.run(
        create_app(args.config),
        host="127.0.0.1",
        port=args.port,
        access_log=False,
        proxy_headers=False,
    )


if __name__ == "__main__":
    main()
