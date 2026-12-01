"""Authenticated local dashboard and outbound worker API."""

import asyncio
import contextlib
import email.message
import hashlib
import hmac
import json
import math
import os
import re
import tempfile
import time
import uuid
from pathlib import Path
from typing import Annotated, Literal

import fastapi
import fastapi.responses
import httpx
import psycopg
import pydantic
from fastapi import Header
from starlette.concurrency import run_in_threadpool

from mobile_dev import (
    agent_response,
    build_info,
    capabilities,
    cloud_reads,
    device_credentials,
    dispatch,
    failures,
    github_app,
    github_replies,
    github_repository,
    github_sessions,
    google_signin,
    google_tokens,
    integrations,
    linear_client,
    linear_replies,
    live,
    operations,
    pairing,
    provider,
    provider_sdk,
    recordings,
    replies,
    requester_names,
    runtime_config,
    session_lifecycle,
    setup_protocol,
    slack_context,
    slack_replies,
    source_links,
    stop_check,
    store,
    task_results,
    ui_access,
    worker_auth,
    worker_instances,
    workflow,
)

ROOT = Path(__file__).parent
IDENTIFIER = re.compile(r"^[a-f0-9]{32}$")
JobKind = Literal["diagnostic", "agent", "publish"]


Capability = Annotated[
    str, pydantic.Field(pattern="^" + capabilities.PATTERN + "$", max_length=120)
]


class Submission(pydantic.BaseModel):
    requirements: list[Capability] = pydantic.Field(default_factory=list, max_length=64)
    title: str = pydantic.Field(default="", max_length=120)
    owner: str = pydantic.Field(default="local-user", min_length=1, max_length=120)
    source: str = pydantic.Field(min_length=1, max_length=300)
    prompt: str = pydantic.Field(min_length=1, max_length=30000)
    kind: JobKind = "diagnostic"
    request_key: str = pydantic.Field(min_length=1, max_length=300)
    session_id: str | None = None

    @pydantic.model_validator(mode="after")
    def derive_title(self):
        if not self.prompt.strip():
            raise ValueError("Describe the request")
        if not self.title.strip():
            self.title = re.sub(r"\s+", " ", self.prompt).strip()[:120]
        return self


class WorkerRequest(pydantic.BaseModel):
    worker: str = pydantic.Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")
    detail: str = pydantic.Field(default="", max_length=500)


class GitHubRevocation(WorkerRequest):
    model_config = pydantic.ConfigDict(extra="forbid", hide_input_in_errors=True)
    token: pydantic.SecretStr = pydantic.Field(min_length=1, max_length=4096)

    @pydantic.field_validator("token")
    @classmethod
    def bearer_token(cls, value):
        if not re.fullmatch(r"[A-Za-z0-9._~+/-]+={0,2}", value.get_secret_value()):
            raise ValueError("Provide a valid bearer credential")
        return value


class EnrollmentRequest(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(extra="forbid", hide_input_in_errors=True)
    worker: str = pydantic.Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")
    ticket: str = pydantic.Field(pattern=r"^mde_[A-Za-z0-9_-]{43}$")
    token: str = pydantic.Field(pattern=r"^mdw_[A-Za-z0-9_-]{43}$")


class PairingRequest(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(extra="forbid", hide_input_in_errors=True)
    token: str = pydantic.Field(pattern=r"^mdw_[A-Za-z0-9_-]{43}$")
    hostname: str = pydantic.Field(min_length=1, max_length=120)
    platform: str = pydantic.Field(default="", max_length=200)


class PairingPoll(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(extra="forbid", hide_input_in_errors=True)
    token: str = pydantic.Field(pattern=r"^mdw_[A-Za-z0-9_-]{43}$")


class PairingApproval(WorkerRequest):
    code: str = pydantic.Field(pattern=r"^[A-Z2-9]{4}-[A-Z2-9]{4}$")


class SetupProgress(WorkerRequest):
    stage: str = pydantic.Field(min_length=1, max_length=120)
    status: Literal["running", "failed", "ready"]
    installation: str = pydantic.Field(default="", pattern=r"^(?:[a-f0-9]{32})?$")
    run: str = pydantic.Field(default="", pattern=r"^(?:[a-f0-9]{32})?$")


class JobUpdate(WorkerRequest):
    lease: str
    message: str = pydantic.Field(default="", max_length=agent_response.MAX_RESPONSE)
    state: Literal["succeeded", "failed", "cancelled"] = "succeeded"
    simulator_active: pydantic.StrictBool = False
    enrichment_pending: pydantic.StrictBool = False
    summary: str = pydantic.Field(default="", max_length=900, pattern=r"^[^\x00]*$")
    summary_outcome: Literal["", "completed", "needs_input", "incomplete"] = ""


class ActivityBatch(WorkerRequest):
    lease: str
    messages: list[Annotated[str, pydantic.Field(min_length=1, max_length=2000)]] = pydantic.Field(
        max_length=20
    )


class CloudObjectRequest(WorkerRequest):
    model_config = pydantic.ConfigDict(extra="forbid", hide_input_in_errors=True)
    uri: str = pydantic.Field(min_length=1, max_length=1030)
    offset: int = pydantic.Field(default=0, ge=0, strict=True)
    length: int = pydantic.Field(
        default=cloud_reads.CHUNK_BYTES, ge=1, le=cloud_reads.CHUNK_BYTES, strict=True
    )
    generation: str | None = pydantic.Field(default=None, pattern=r"^[1-9][0-9]{0,29}$")


class PreviewState(WorkerRequest):
    session: str = pydantic.Field(pattern=r"^[a-f0-9]{32}$")
    state: Literal["active", "idle", "error", "cleaned"]
    error: str = pydantic.Field(default="", max_length=300)


class PreviewManifest(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(extra="forbid")
    revision: str = pydantic.Field(pattern=r"^[a-f0-9]{40,64}$")
    bundle_id: str = pydantic.Field(pattern=r"^[A-Za-z0-9.-]{1,255}$")
    runtime: str = pydantic.Field(min_length=1, max_length=256)
    device_type: str = pydantic.Field(min_length=1, max_length=256)
    architecture: str = pydantic.Field(min_length=1, max_length=32)
    minimum_os: str = pydantic.Field(default="", max_length=32)
    source_dirty: bool = False
    verification: Literal["not_verified"] = "not_verified"
    sha256: str = pydantic.Field(pattern=r"^[a-f0-9]{64}$")


class PreviewBuild(WorkerRequest):
    lease: str
    build: PreviewManifest | None = None
    pr_url: str = pydantic.Field(default="", pattern=r"^(https://[^\s]+)?$", max_length=2048)


class ClaimRequest(WorkerRequest):
    version: str = pydantic.Field(default="unknown", pattern="^" + build_info.VERSION_PATTERN + "$")
    commit: str = pydantic.Field(default="", pattern="^" + build_info.COMMIT_PATTERN + "$")
    capabilities: list[Capability] = pydantic.Field(default_factory=list, max_length=64)
    accept_jobs: pydantic.StrictBool = True
    max_active_sessions: int = pydantic.Field(default=1, ge=1, le=8, strict=True)
    kinds: list[JobKind] = pydantic.Field(
        default=["diagnostic", "agent"], min_length=1, max_length=6
    )


class SessionUpdate(pydantic.BaseModel):
    state: Literal["open", "closed"]


class PreviewRequest(WorkerRequest):
    consume_actions: pydantic.StrictBool = True
    maintenance: pydantic.StrictBool = False
    protected_sessions: list[Annotated[str, pydantic.Field(pattern=r"^[a-f0-9]{32}$")]] = (
        pydantic.Field(default_factory=list, max_length=10000)
    )


OperationName = Annotated[str, pydantic.Field(pattern=r"^[A-Za-z0-9_.-]{1,100}$")]
OperationNumber = Annotated[int, pydantic.Field(strict=True, ge=0, le=2**63 - 1)]
OperationId = Annotated[str, pydantic.Field(pattern=r"^[a-f0-9]{32}$")]


class WorkerOperation(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(extra="forbid")
    event: OperationName
    severity: Literal["INFO", "WARNING", "ERROR"] = "INFO"
    session: OperationId | None = None
    job: OperationId | None = None
    state: OperationName | None = None
    kind: OperationName | None = None
    outcome: OperationName | None = None
    error_type: OperationName | None = None
    ready: pydantic.StrictBool | None = None
    elapsed_ms: OperationNumber | None = None
    free_bytes: OperationNumber | None = None
    state_bytes: OperationNumber | None = None
    cache_bytes: OperationNumber | None = None


class OperationBatch(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(extra="forbid")
    records: list[WorkerOperation] = pydantic.Field(min_length=1, max_length=32)


class SessionContext(pydantic.BaseModel):
    instructions: str = pydantic.Field(max_length=8000)


class WorkerDrain(pydantic.BaseModel):
    draining: pydantic.StrictBool


class InstanceRequest(WorkerRequest):
    installation: str = pydantic.Field(pattern=r"^[a-f0-9]{32}$")
    run: str = pydantic.Field(pattern=r"^[a-f0-9]{32}$")


class IdentityBinding(pydantic.BaseModel):
    alias: str = pydantic.Field(min_length=1, max_length=200)
    email: str | None = pydantic.Field(default=None, max_length=254)


class SessionGrant(pydantic.BaseModel):
    email: str = pydantic.Field(min_length=1, max_length=254)
    access: Literal["read", "write", "deny", "remove"]


class ProofRequest(WorkerRequest):
    lease: str
    proof_job: str = pydantic.Field(pattern=r"^[a-f0-9]{32}$")
    name: Literal["before.mp4", "after.mp4", "demo.mp4"]
    sha256: str = pydantic.Field(pattern=r"^[a-f0-9]{64}$")
    size: int = pydantic.Field(gt=32, le=100 * 1024 * 1024)


def create_app(ui_token=None):
    runtime_config.validate_api()
    ui_token = ui_token or os.environ.get("MOBILE_DEV_UI_TOKEN", "")
    local_test_driver = os.environ.get(
        "MOBILE_DEV_LOCAL_TEST_DRIVER"
    ) == "1" and not os.environ.get("K_SERVICE")
    session_lifecycle.grace_seconds()
    access = ui_access.Access.from_env(None, ui_token)
    db = store.Store()
    access.db = db
    if access.google is not None:
        access.google.db = db
    auth = worker_auth.WorkerAuth(db)
    dispatcher = dispatch.Dispatch.from_env(db)
    relay = live.Relay(db, ui_token, worker_auth=auth, access=access)
    sdk = (
        provider_sdk.Bridge()
        if any(
            os.environ.get(name)
            for name in (
                "MOBILE_DEV_GITHUB_APP_ID",
                "MOBILE_DEV_GITHUB_WEBHOOK_SECRET_PATH",
                "MOBILE_DEV_LINEAR_SIGNING_SECRET_PATH",
                "MOBILE_DEV_LINEAR_CLIENT_SECRET_PATH",
            )
        )
        else None
    )

    @contextlib.asynccontextmanager
    async def lifespan(_app):
        async with contextlib.AsyncExitStack() as resources:
            if sdk is not None:
                resources.push_async_callback(sdk.close)
            if dispatcher is not None:
                resources.push_async_callback(run_in_threadpool, dispatcher.close)
            if sdk is not None:
                await sdk.start()
            if dispatcher is not None:
                await run_in_threadpool(dispatcher.start)
            _app.state.replies = await resources.enter_async_context(replies.lifespan(db, sdk))
            resources.push_async_callback(names.close)
            yield

    app = fastapi.FastAPI(title="10XEng", docs_url=None, redoc_url=None, lifespan=lifespan)
    app.state.store = db
    app.state.dispatch = dispatcher
    app.state.provider_sdk = sdk
    cloud_reader = cloud_reads.from_env()
    google_broker = google_tokens.from_env()
    github = github_app.GitHubApp.from_env(db, sdk)
    names = requester_names.Names(sdk, github=github)
    recording_store = recordings.from_env()
    # Cloud Run temporary files consume memory; admit one staged video upload at a time.
    recording_upload = asyncio.Semaphore(1)
    provider.mount(app, db, integrations.ADAPTERS, sdk)

    @app.exception_handler(google_signin.Rejected)
    async def browser_error(_request, error):
        return fastapi.responses.JSONResponse({"detail": str(error)}, status_code=error.status)

    @app.exception_handler(github_repository.GitHubAppError)
    async def github_error(_request, error):
        headers = {
            "X-Mobile-Dev-GitHub-Error": (
                "transient"
                if isinstance(error, github_repository.GitHubUnavailable)
                else "permanent"
            )
        }
        if isinstance(error, github_repository.GitHubRateLimited):
            headers["Retry-After"] = str(max(1, math.ceil(error.retry_at - time.time())))
        return fastapi.responses.JSONResponse(
            {"detail": str(error)},
            status_code=502,
            headers=headers,
        )

    @app.exception_handler(store.Conflict)
    async def conflict(_request, error):
        return fastapi.responses.JSONResponse({"detail": str(error)}, status_code=409)

    @app.exception_handler(TimeoutError)
    @app.exception_handler(psycopg.errors.QueryCanceled)
    @app.exception_handler(psycopg.errors.LockNotAvailable)
    async def database_busy(_request, _error):
        return fastapi.responses.JSONResponse(
            {"detail": "Coordinator database is busy; retry shortly"},
            status_code=503,
            headers={"Retry-After": "1"},
        )

    @app.exception_handler(recordings.Unavailable)
    async def recording_error(_request, error):
        return fastapi.responses.JSONResponse({"detail": str(error)}, status_code=503)

    @app.exception_handler(cloud_reads.Rejected)
    async def cloud_read_error(_request, error):
        return fastapi.responses.JSONResponse({"detail": str(error)}, status_code=400)

    @app.exception_handler(google_tokens.Unavailable)
    async def google_token_error(_request, error):
        return fastapi.responses.JSONResponse(
            {"detail": str(error)}, status_code=503, headers={"Cache-Control": "no-store"}
        )

    @app.exception_handler(provider.ForbiddenRequest)
    async def forbidden_action(_request, _error):
        return fastapi.responses.JSONResponse(
            {"detail": "Session write access required"}, status_code=403
        )

    @app.exception_handler(worker_instances.Lost)
    async def instance_lost(_request, error):
        return fastapi.responses.JSONResponse(
            {"detail": str(error)}, status_code=409, headers={"X-Mobile-Dev-Fence-Lost": "1"}
        )

    @app.middleware("http")
    async def headers(request, call_next):
        started = time.monotonic()
        request_id = uuid.uuid4().hex
        status, error_type = 500, None
        try:
            response = await call_next(request)
            worker = getattr(request.state, "worker", None)
            if worker is not None and response.status_code < 400:
                try:
                    await run_in_threadpool(
                        auth.authorize, request.headers.get("authorization", ""), worker
                    )
                except worker_auth.AuthenticationError:
                    response = fastapi.responses.JSONResponse(
                        {"detail": "Device authentication required"}, status_code=401
                    )
            fence = getattr(request.state, "fence", None)
            if (
                fence is not None
                and response.status_code < 400
                and request.url.path != "/worker/instance/release"
            ):
                try:
                    await run_in_threadpool(worker_instances.validate, db, fence)
                except worker_instances.Lost as error:
                    response = await instance_lost(request, error)
            status = response.status_code
        except Exception as error:
            error_type = type(error).__name__
            raise
        finally:
            route = getattr(request.scope.get("route"), "path", None)
            # Avoid logging every idle poll, heartbeat, frame, or dashboard refresh.
            polling = route in (
                "/worker/claim",
                "/worker/presence",
                "/worker/instance/renew",
                "/worker/preview",
                "/worker/operations",
                "/worker/jobs/{job}/heartbeat",
                "/worker/jobs/{job}/stop-request",
                "/worker/jobs/{job}/events",
            )
            if status >= 400 or request.method not in ("GET", "HEAD") and not polling:
                operations.emit(
                    "coordinator",
                    "request_completed",
                    severity="ERROR" if status >= 500 else "WARNING" if status >= 400 else "INFO",
                    request_id=request_id,
                    route=route,
                    method=request.method,
                    status=status,
                    worker=getattr(request.state, "worker", None),
                    session=request.path_params.get("session"),
                    job=request.path_params.get("job"),
                    elapsed_ms=int((time.monotonic() - started) * 1000),
                    error_type=error_type,
                )
        response.headers["X-Request-ID"] = request_id
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = (
            "no-referrer-when-downgrade"
            if access.google is not None and not access.google.secure
            else "strict-origin-when-cross-origin"
            if access.google is not None
            else "no-referrer"
        )
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; img-src 'self' blob:; style-src 'self' https://accounts.google.com/gsi/style; "
            "script-src 'self' https://accounts.google.com/gsi/client; "
            "frame-src https://accounts.google.com/gsi/; "
            "connect-src 'self' https://accounts.google.com/gsi/; "
            "frame-ancestors 'none'; form-action 'self'; base-uri 'none'"
        )
        response.headers["Cross-Origin-Opener-Policy"] = "same-origin-allow-popups"
        return response

    def require_ui(request: fastapi.Request):
        try:
            principal = access.authenticate(request.headers, request.cookies)
        except ui_access.AuthError as error:
            detail = "Identity unavailable" if error.status == 503 else "Browser access denied"
            raise fastapi.HTTPException(error.status, detail) from None
        if request.method not in ("GET", "HEAD"):
            if request.headers.get("content-type", "").split(";")[0] != "application/json":
                raise fastapi.HTTPException(415, "JSON required")
            if access.google is not None:
                access.google.same_origin(request.headers)
            origin = request.headers.get("origin")
            if origin and origin != str(request.base_url).rstrip("/"):
                raise fastapi.HTTPException(403, "Cross-origin request rejected")
        request.state.principal = principal
        return principal

    def require_admin(principal: Annotated[ui_access.Principal, fastapi.Depends(require_ui)]):
        if not principal.admin:
            raise fastapi.HTTPException(403, "Administrator access required")
        return principal

    def require_session(request, session, *, write=False, connection=None):
        if not access.session(request.state.principal, session, write=write, connection=connection):
            raise fastapi.HTTPException(404, "Session unavailable")

    def require_session_view(request, session, *, connection):
        # A session link is readable by any admitted work-domain account. Browser
        # authentication remains mandatory; write controls retain their ACLs.
        if access.google is None:
            require_session(request, session, connection=connection)
        elif not connection.execute("SELECT 1 FROM sessions WHERE id=%s", (session,)).fetchone():
            raise fastapi.HTTPException(404, "Session unavailable")

    def job_session(job):
        with db.read() as connection:
            row = connection.execute("SELECT session FROM jobs WHERE id=%s", (job,)).fetchone()
        if not row:
            raise fastapi.HTTPException(404, "Job unavailable")
        return row["session"]

    async def require_worker(request: fastapi.Request, authorization: str = Header(default="")):
        try:
            principal = await run_in_threadpool(auth.authenticate, authorization)
            claims = [
                request.query_params.get("worker"),
                request.headers.get("x-mobile-dev-worker"),
            ]
            # Match FastAPI's JSON media-type handling, including structured
            # suffixes, case/parameters and bodies without a Content-Type.
            media_type = email.message.Message()
            media_type["content-type"] = request.headers.get("content-type") or "application/json"
            subtype = media_type.get_content_subtype()
            if (
                request.method == "POST"
                and media_type.get_content_maintype() == "application"
                and (subtype == "json" or subtype.endswith("+json"))
            ):
                try:
                    body = await request.json()
                except ValueError:
                    body = None  # FastAPI reports the malformed body after authentication.
                if isinstance(body, dict) and "worker" in body:
                    claims.append(body["worker"])
            for claimed in claims:
                if claimed is not None:
                    auth.bind(principal, claimed)
            if not any(claims):
                raise worker_auth.AuthenticationError("Configured worker name required")
            if len({value for value in claims if value is not None}) > 1:
                raise worker_auth.AuthenticationError("Conflicting worker names")
            request.state.worker = next((value for value in claims if value is not None), None)
        except worker_auth.AuthenticationError as error:
            raise fastapi.HTTPException(401, str(error)) from None
        # Installation preflight and source fetch run before process acquisition.
        # Every execution/preview operation uses the current process fence.
        if getattr(request.scope.get("route"), "path", None) == (
            "/worker/jobs/{job}/stop-request"
        ) or request.url.path in (
            "/worker/identity",
            "/worker/status",
            "/worker/setup",
            "/worker/github-token",
            "/worker/github-token/revoke",
            "/worker/cloud/bootstrap-object",
            "/worker/instance/acquire",
        ):
            yield
            return
        fence = worker_instances.Fence.from_headers(request.state.worker, request.headers)
        request.state.fence = fence
        if request.url.path == "/worker/instance/renew":
            # The renewal transaction verifies identity/epoch even after expiry.
            yield
            return
        with worker_instances.scope(db, fence):
            await run_in_threadpool(worker_instances.validate, db, fence)
            yield

    ui = [fastapi.Depends(require_ui)]
    admin = [fastapi.Depends(require_admin)]
    workers = [fastapi.Depends(require_worker)]

    def configured_cloud_reader():
        if cloud_reader is None:
            raise fastapi.HTTPException(503, "Cloud reads are not configured")
        return cloud_reader

    @app.post("/worker/cloud/bootstrap-object", dependencies=workers)
    def bootstrap_object(body: CloudObjectRequest):
        return configured_cloud_reader().object(
            body.uri, body.offset, body.length, body.generation, bootstrap=True
        )

    @app.get("/health")
    def health():
        if sdk is not None:
            try:
                sdk.check()
            except failures.InvariantViolation:
                raise fastapi.HTTPException(503, "Provider SDK process failed") from None
        if dispatcher is not None and dispatcher.failure:
            raise fastapi.HTTPException(503, "Job dispatch processing failed")
        if getattr(getattr(app.state, "replies", None), "failure", None):
            raise fastapi.HTTPException(503, "Provider notification processing failed")
        return {"ok": True}

    @app.exception_handler(failures.InvariantViolation)
    async def invariant_failure(request, error):
        operations.emit(
            "coordinator", "invariant_violation", severity="ERROR", error_type=type(error).__name__
        )
        return fastapi.responses.JSONResponse(
            {"detail": str(error)}, status_code=500, headers={"X-Mobile-Dev-Invariant": "failed"}
        )

    @app.get("/bootstrap/capabilities")
    def bootstrap_capabilities():
        return {"setup_api": setup_protocol.VERSION}

    @app.get("/auth-mode")
    def auth_mode():
        return {"mode": access.mode}

    def page(admin_page=False):
        html = (
            (ROOT / "static/index.html")
            .read_text()
            .replace('data-ui-auth="token"', f'data-ui-auth="{access.mode}"')
            .replace(
                'data-page="preview"', 'data-page="admin"' if admin_page else 'data-page="preview"'
            )
        )
        if admin_page:
            html = html.replace(
                "<h1>Simulator preview</h1>", "<h1>Sessions and simulator previews</h1>"
            )
        if access.mode == "google":
            html = html.replace('<section id="login">', '<section id="login" hidden>')
        return fastapi.responses.HTMLResponse(html)

    @app.get("/")
    def index():
        return page()

    @app.get("/admin")
    def admin_index():
        return page(admin_page=True)

    @app.get("/recordings/session/{identity}")
    @app.get("/recordings/{identity}")
    def recording(identity: str, request: fastapi.Request):
        if not IDENTIFIER.fullmatch(identity):
            raise fastapi.HTTPException(404, "Recording unavailable")
        try:
            require_ui(request)
        except fastapi.HTTPException as error:
            if error.status_code == 401 and access.google is not None:
                return fastapi.responses.RedirectResponse("/login?next=" + request.url.path)
            raise
        with db.read() as connection:
            if request.url.path.startswith("/recordings/session/"):
                require_session_view(request, identity, connection=connection)
                row = connection.execute(
                    "SELECT p.* FROM proofs p JOIN jobs j ON j.id=p.job "
                    "WHERE p.session=%s AND p.url<>'' "
                    "ORDER BY j.created DESC,j.rowid DESC,p.created DESC,p.id DESC LIMIT 1",
                    (identity,),
                ).fetchone()
            else:
                row = connection.execute("SELECT * FROM proofs WHERE id=%s", (identity,)).fetchone()
        if row is None:
            raise fastapi.HTTPException(404, "Recording unavailable")
        with db.read() as connection:
            require_session_view(request, row["session"], connection=connection)
        if request.url.path.startswith("/recordings/session/"):
            return fastapi.responses.RedirectResponse("/recordings/" + row["id"], status_code=303)
        if not row["url"] or recording_store is None:
            raise fastapi.HTTPException(404, "Recording unavailable")
        etag = '"' + row["sha256"] + '"'
        range_header = request.headers.get("range", "")
        if request.headers.get("if-range", etag) != etag:
            range_header = ""
        try:
            start, end = recordings.byte_range(range_header, row["size"])
        except ValueError:
            raise fastapi.HTTPException(
                416, "Invalid byte range", headers={"Content-Range": f"bytes */{row['size']}"}
            ) from None
        headers = {
            "Accept-Ranges": "bytes",
            "ETag": etag,
            "Content-Length": str(end - start + 1),
            "Content-Disposition": 'inline; filename="recording.mp4"',
        }
        if range_header:
            headers["Content-Range"] = f"bytes {start}-{end}/{row['size']}"
        return fastapi.responses.StreamingResponse(
            recording_store.stream(dict(row), start, end),
            media_type="video/mp4",
            status_code=206 if range_header else 200,
            headers=headers,
        )

    @app.get("/login")
    def login_page():
        if access.google is None:
            return fastapi.responses.RedirectResponse("/admin")
        return fastapi.responses.HTMLResponse((ROOT / "static/login.html").read_text())

    @app.get("/static/{name}")
    def static(
        name: Literal[
            "app.js", "live.js", "style.css", "google-login.js", "marked.umd.js", "purify.min.js"
        ],
    ):
        return fastapi.responses.FileResponse(ROOT / "static" / name)

    @app.get("/auth/google/start")
    def google_start(request: fastapi.Request):
        if access.google is None:
            raise fastapi.HTTPException(404, "Google sign-in is not configured")
        nonce = access.google.begin(request.cookies.get(access.google.challenge_cookie, ""))
        response = fastapi.responses.JSONResponse(
            {"client_id": access.google.client_id, "nonce": nonce, "domain": access.google.domain}
        )
        response.set_cookie(
            access.google.challenge_cookie,
            nonce,
            httponly=True,
            secure=access.google.secure,
            samesite="strict",
            max_age=300,
        )
        return response

    @app.post("/auth/google/login")
    async def google_login(request: fastapi.Request):
        if access.google is None:
            raise fastapi.HTTPException(404, "Google sign-in is not configured")
        access.google.same_origin(request.headers)
        if request.headers.get("content-type", "").split(";")[0] != "application/json":
            raise fastapi.HTTPException(415, "JSON required")
        # Bound untrusted login input without FastAPI echoing credential values.
        raw = bytearray()
        async for chunk in request.stream():
            if len(raw) + len(chunk) > 10000:
                raise fastapi.HTTPException(413, "Login request too large")
            raw.extend(chunk)
        try:
            body = json.loads(raw)
        except ValueError:
            raise fastapi.HTTPException(400, "Invalid login request") from None
        if not isinstance(body, dict):
            raise fastapi.HTTPException(400, "Invalid login request")
        claims = await run_in_threadpool(
            access.google.login,
            body.get("credential"),
            body.get("nonce"),
            request.cookies.get(access.google.challenge_cookie, ""),
        )
        try:
            account = ui_access.email(claims["email"])
        except ValueError:
            raise google_signin.Rejected(403) from None
        if not access.allowed(account):
            raise google_signin.Rejected(403)
        token, expires, revoked = await run_in_threadpool(
            access.google.issue, claims, request.cookies.get(access.google.cookie_name, "")
        )
        await asyncio.gather(*(relay.close_login(session_hash) for session_hash in revoked))
        response = fastapi.responses.JSONResponse({"ok": True})
        response.set_cookie(
            access.google.cookie_name,
            token,
            httponly=True,
            secure=access.google.secure,
            samesite="strict",
            max_age=max(0, int(expires - time.time())),
        )
        response.delete_cookie(
            access.google.challenge_cookie,
            secure=access.google.secure,
            httponly=True,
            samesite="strict",
        )
        return response

    @app.post("/logout")
    async def logout(request: fastapi.Request):
        if access.google is not None:
            access.google.same_origin(request.headers)
            token = request.cookies.get(access.google.cookie_name, "")
            await run_in_threadpool(access.google.logout, token)
            await relay.close_login(google_signin.digest(token))
        else:
            await relay.close_login("")
        response = fastapi.responses.JSONResponse({"ok": True})
        if access.google is not None:
            response.delete_cookie(
                access.google.cookie_name,
                secure=access.google.secure,
                httponly=True,
                samesite="strict",
            )
        response.delete_cookie("mobile_dev")
        return response

    @app.post("/login")
    async def login(request: fastapi.Request):
        if access.mode != "token":
            raise fastapi.HTTPException(404, "Use the authenticated dashboard URL")
        body = await request.json()
        credential = str(body.get("token", ""))
        if not credential.isascii() or not hmac.compare_digest(credential, ui_token):
            raise fastapi.HTTPException(401, "Invalid dashboard token")
        response = fastapi.responses.JSONResponse({"ok": True})
        response.set_cookie(
            "mobile_dev",
            ui_token,
            httponly=True,
            samesite="strict",
            secure=request.url.scheme == "https",
            max_age=28800,
        )
        return response

    def viewer(request):
        principal = request.state.principal
        return {"mode": access.mode, "admin": principal.admin, "email": principal.email}

    @app.get("/api/preview-state", dependencies=ui)
    def browser_preview_state(
        request: fastapi.Request,
        session: str = "",
        source: str = "",
        history_limit: int = fastapi.Query(20, ge=1, le=10000),
    ):
        sessions, jobs, events, workers = [], [], [], []
        active_work = False
        if session or source:
            with db.read() as connection:
                row = connection.execute(
                    "SELECT id,title,state,split_part(source,':',1) AS provider,created,worker,"
                    "EXISTS(SELECT 1 FROM session_lifecycle l "
                    "WHERE l.session=sessions.id AND l.build<>'') AS preview_available,"
                    "EXISTS(SELECT 1 FROM jobs j WHERE j.session=sessions.id AND "
                    "j.state IN ('queued','assigned','running','cancelling','interrupted')) AS preview_busy,"
                    "EXISTS(SELECT 1 FROM jobs j WHERE j.session=sessions.id "
                    "AND j.enrichment_pending) AS pending_enrichment "
                    "FROM sessions WHERE " + ("id=%s" if session else "source=%s"),
                    (session or source,),
                ).fetchone()
                if row:
                    require_session_view(request, row["id"], connection=connection)
                    pending_enrichment = row.pop("pending_enrichment")
                    active_work = row["preview_busy"] or pending_enrichment
                    writable = access.session(
                        request.state.principal, row["id"], write=True, connection=connection
                    )
                    jobs = [
                        dict(job)
                        for job in connection.execute(
                            "SELECT id,session,CASE WHEN state IN ('running','cancelling') "
                            "AND deadline<EXTRACT(EPOCH FROM clock_timestamp()) THEN 'interrupted' "
                            "ELSE state END AS state,kind,prompt,result,summary,summary_outcome,enrichment_pending,created,worker,requester FROM jobs "
                            "WHERE session=%s ORDER BY rowid DESC LIMIT %s",
                            (row["id"], history_limit),
                        )
                    ]
                    jobs.reverse()
                    artifacts, recordings_by_job = task_results.browser_artifacts(
                        connection, row["id"], [job["id"] for job in jobs]
                    )
                    sessions = [dict(row, writable=writable, **artifacts)]
                    for job in jobs:
                        url = recordings_by_job.get(job["id"])
                        job["links"] = [{"label": "View recording", "url": url}] if url else []
                    events = [
                        dict(event)
                        for event in connection.execute(
                            "SELECT id,session,job,at,message FROM events WHERE session=%s "
                            "ORDER BY id DESC LIMIT 500",
                            (row["id"],),
                        )
                    ]
                    workers = [
                        dict(worker)
                        for worker in connection.execute(
                            "SELECT id,seen FROM workers WHERE id=(SELECT worker FROM sessions WHERE id=%s)",
                            (row["id"],),
                        )
                    ]
        return {
            "viewer": viewer(request),
            "sessions": sessions,
            "jobs": jobs,
            "proofs": [],
            "events": events,
            "workers": workers,
            "features": {"local_test_driver": False},
            "active_work": active_work,
        }

    @app.get("/api/sessions/{session}/requesters", dependencies=ui)
    async def session_requesters(
        session: str,
        request: fastapi.Request,
        history_limit: int = fastapi.Query(20, ge=1, le=10000),
    ):
        def read_jobs():
            with db.read() as connection:
                require_session_view(request, session, connection=connection)
                return connection.execute(
                    "SELECT id,requester FROM jobs WHERE session=%s ORDER BY rowid DESC LIMIT %s",
                    (session, history_limit),
                ).fetchall()

        jobs = await run_in_threadpool(read_jobs)
        # Provider requests must never hold a database transaction or delay state polling.
        return {job["id"]: await names.get(job["requester"]) for job in jobs}

    @app.get("/api/state", dependencies=admin)
    def state(
        request: fastapi.Request,
        session: str = "",
        source: str = "",
        session_limit: int = fastapi.Query(20, ge=1, le=10000),
        history_limit: int = fastapi.Query(20, ge=1, le=10000),
    ):
        if source and not session:
            with db.read() as connection:
                linked = connection.execute(
                    "SELECT id FROM sessions WHERE source=%s", (source,)
                ).fetchone()
                session = linked["id"] if linked else ""
        snapshot = db.snapshot(
            session_limit=session_limit, selected=session, history_limit=history_limit
        )
        setup = pairing.progress(db)
        for worker in snapshot["workers"]:
            worker["setup"] = setup.get(worker["id"])
        snapshot["pairings"] = pairing.pending(db)
        snapshot["sessions"] = [dict(row, writable=True, pr_url="") for row in snapshot["sessions"]]
        # Lease credentials belong only to workers, never the browser.
        for job in snapshot["jobs"]:
            job.pop("lease", None)
        with db.read() as connection:
            selected_session = next(
                (row for row in snapshot["sessions"] if row["id"] == session), None
            )
            if selected_session is not None:
                artifacts, recordings_by_job = task_results.browser_artifacts(
                    connection,
                    session,
                    [job["id"] for job in snapshot["jobs"] if job["session"] == session],
                )
                selected_session.update(artifacts)
                for job in snapshot["jobs"]:
                    if job["session"] == session:
                        url = recordings_by_job.get(job["id"])
                        job["links"] = [{"label": "View recording", "url": url}] if url else []
        with db.read() as connection:
            counts = connection.execute(
                "SELECT (SELECT COUNT(*) FROM jobs WHERE state='queued') AS queued_count,"
                "(EXISTS(SELECT 1 FROM jobs WHERE state IN ('queued','assigned','running','cancelling','interrupted')) OR "
                "EXISTS(SELECT 1 FROM jobs WHERE enrichment_pending)) AS active_work"
            ).fetchone()
        return (
            snapshot
            | dict(counts)
            | {
                "viewer": viewer(request),
                "features": {"local_test_driver": local_test_driver},
                "coordinator": build_info.current(),
            }
        )

    @app.get("/api/sessions/{session}/source", dependencies=ui)
    def session_source(session: str, request: fastapi.Request):
        with db.read() as connection:
            require_session_view(request, session, connection=connection)
            row = connection.execute(
                "SELECT source FROM sessions WHERE id=%s", (session,)
            ).fetchone()
        if row is None:
            raise fastapi.HTTPException(404, "Session unavailable")
        try:
            with httpx.Client(trust_env=False) as client:
                url = source_links.resolve(row["source"], client, sdk)
        except (
            source_links.Unavailable,
            linear_client.APIError,
            slack_context.Unavailable,
            httpx.HTTPError,
            OSError,
            ValueError,
            RuntimeError,
        ):
            raise fastapi.HTTPException(503, "Source link unavailable. Please try again.") from None
        return fastapi.responses.RedirectResponse(url, status_code=302)

    @app.get("/api/access/bindings", dependencies=admin)
    def identity_bindings():
        with db.read() as connection:
            return [
                dict(row)
                for row in connection.execute(
                    "SELECT alias,email FROM identity_bindings ORDER BY alias"
                )
            ]

    @app.post("/api/access/bindings", dependencies=admin)
    def bind_identity(body: IdentityBinding):
        try:
            access.bind(body.alias, body.email)
        except ValueError:
            raise fastapi.HTTPException(400, "Valid actor and allowed account required") from None
        return {"ok": True}

    @app.post("/api/sessions/{session}/access", dependencies=admin)
    def grant_session(session: str, body: SessionGrant):
        try:
            access.grant(session, body.email, body.access)
        except ValueError:
            raise fastapi.HTTPException(400, "Allowed account required") from None
        return {"ok": True}

    @app.get("/api/integrations/slack/replies", dependencies=admin)
    def slack_reply_status():
        return slack_replies.status(db)

    @app.get("/api/integrations/linear/replies", dependencies=admin)
    def linear_reply_status():
        return linear_replies.status(db)

    @app.get("/api/integrations/github/replies", dependencies=admin)
    def github_reply_status(job: str | None = None):
        return github_replies.status(db, job)

    @app.post("/api/sessions/{session}/context", dependencies=ui)
    def session_context(session: str, body: SessionContext, request: fastapi.Request):
        if not local_test_driver:
            raise fastapi.HTTPException(
                403, "Session instructions must come from the task provider"
            )
        require_session(request, session, write=True)
        db.set_context(session, body.instructions)
        return {"ok": True}

    @app.post("/api/requests", dependencies=ui)
    def submit(body: Submission, request: fastapi.Request):
        if not local_test_driver:
            raise fastapi.HTTPException(403, "Submit tasks through a configured provider")
        values = body.model_dump()
        if access.mode == "google":
            owner = "user:" + request.state.principal.email
            values.update(
                owner=owner,
                source=f"{owner}:{body.source}",
                request_key=f"{owner}:{body.request_key}",
            )
        with db.connect() as connection:
            # Source lookup and idempotent returns must obey the same ACL as an
            # explicit session ID, under the queue's serialized transaction.
            targets = {body.session_id} if body.session_id else set()
            previous = connection.execute(
                "SELECT session FROM jobs WHERE request_key=%s", (values["request_key"],)
            ).fetchone()
            if previous:
                targets.add(previous["session"])
            if not body.session_id:
                existing = connection.execute(
                    "SELECT id FROM sessions WHERE source=%s", (values["source"],)
                ).fetchone()
                if existing:
                    targets.add(existing["id"])
            for target in targets:
                require_session(request, target, write=True, connection=connection)
            job = db.submit_in_transaction(connection, **values)
        job.pop("lease", None)
        return job

    @app.post("/api/workers/{worker}/drain", dependencies=admin)
    def worker_drain(worker: str, body: WorkerDrain):
        if not body.draining:
            setup = pairing.progress(db).get(worker)
            if setup and setup["status"] != "ready":
                raise fastapi.HTTPException(409, "Complete worker setup before enabling tasks")
        db.set_worker_drain(worker, body.draining)
        return {"ok": True, "draining": body.draining}

    @app.post("/api/workers/register", dependencies=admin)
    def register_worker(body: WorkerRequest):
        db.register_worker(body.worker)
        return {"worker": body.worker}

    @app.post("/api/workers/pair", dependencies=admin)
    def approve_pairing(body: PairingApproval):
        if dispatcher is None and not local_test_driver:
            raise fastapi.HTTPException(503, "Coordinator dispatch is not configured")
        try:
            return pairing.approve(db, body.code, body.worker)
        except pairing.Rejected as error:
            raise fastapi.HTTPException(409, str(error)) from None

    async def pairing_body(request, model):
        raw = bytearray()
        async for chunk in request.stream():
            if len(raw) + len(chunk) > 1024:
                raise fastapi.HTTPException(413, "Pairing request is too large")
            raw.extend(chunk)
        try:
            return model.model_validate_json(raw)
        except pydantic.ValidationError:
            raise fastapi.HTTPException(400, "Invalid pairing request") from None

    @app.post("/bootstrap/pair")
    async def begin_pairing(request: fastapi.Request):
        body = await pairing_body(request, PairingRequest)
        try:
            result = await run_in_threadpool(
                pairing.begin,
                db,
                body.token,
                body.hostname,
                body.platform,
                client=request.client.host if request.client else "unknown",
            )
        except pairing.Throttled as error:
            raise fastapi.HTTPException(
                429,
                str(error),
                headers={"Retry-After": str(error.retry_after), "Cache-Control": "no-store"},
            ) from None
        except pairing.Rejected as error:
            raise fastapi.HTTPException(409, str(error)) from None
        return fastapi.responses.JSONResponse(result, headers={"Cache-Control": "no-store"})

    @app.post("/bootstrap/pair/status")
    async def pairing_status(request: fastapi.Request):
        body = await pairing_body(request, PairingPoll)
        try:
            result = await run_in_threadpool(pairing.poll, db, body.token)
        except pairing.Rejected as error:
            raise fastapi.HTTPException(401, str(error)) from None
        return fastapi.responses.JSONResponse(result, headers={"Cache-Control": "no-store"})

    @app.post("/worker/setup", dependencies=workers)
    def setup_progress(body: SetupProgress):
        try:
            return pairing.setup(
                db,
                body.worker,
                body.stage,
                body.status,
                body.detail,
                installation=body.installation,
                run=body.run,
            )
        except pairing.Rejected as error:
            raise fastapi.HTTPException(409, str(error)) from None

    @app.post("/api/workers/{worker}/enrollment", dependencies=admin)
    def issue_worker_enrollment(worker: str):
        try:
            result = device_credentials.issue(db, worker)
        except device_credentials.Rejected as error:
            raise fastapi.HTTPException(409, str(error)) from None
        return fastapi.responses.JSONResponse(result, headers={"Cache-Control": "no-store"})

    @app.post("/bootstrap/enroll")
    async def enroll_worker(request: fastapi.Request):
        # Validate manually: FastAPI's default validation response includes input,
        # which must never echo a ticket or device credential to proxies/loggers.
        raw = bytearray()
        async for chunk in request.stream():
            if len(raw) + len(chunk) > 1024:
                raise fastapi.HTTPException(413, "Enrollment request is too large")
            raw.extend(chunk)
        try:
            body = EnrollmentRequest.model_validate_json(raw)
        except pydantic.ValidationError:
            raise fastapi.HTTPException(400, "Invalid enrollment request") from None
        try:
            result = await run_in_threadpool(
                device_credentials.enroll, db, body.ticket, body.token, expected_worker=body.worker
            )
        except device_credentials.Rejected:
            raise fastapi.HTTPException(401, "Enrollment rejected") from None
        return fastapi.responses.JSONResponse(result, headers={"Cache-Control": "no-store"})

    @app.post("/api/workers/{worker}/enable", dependencies=admin)
    def enable_worker(worker: str):
        db.enable_worker(worker)
        return {"ok": True, "draining": True}

    @app.get("/worker/identity", dependencies=workers)
    def worker_identity(worker: str):
        return {
            "worker": worker,
            "registered": db.worker_enabled(worker),
            "dispatch_configured": dispatcher is not None,
        }

    @app.put("/worker/operations", dependencies=workers)
    async def worker_operations(
        request: fastapi.Request,
        worker: Annotated[str, fastapi.Query(pattern=r"^[A-Za-z0-9_-]{1,64}$")],
    ):
        if request.headers.get("content-type", "").split(";")[0] != "application/json":
            raise fastapi.HTTPException(415, "JSON required")
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > 65536:
                raise fastapi.HTTPException(413, "Operational batch is too large")
            body.extend(chunk)
        try:
            batch = OperationBatch.model_validate_json(body)
        except pydantic.ValidationError:
            raise fastapi.HTTPException(400, "Invalid operational batch") from None
        await run_in_threadpool(worker_instances.validate, db, request.state.fence)
        for record in batch.records:
            operations.emit("worker", worker=worker, **record.model_dump(exclude_none=True))
        return {"accepted": len(batch.records)}

    @app.get("/worker/status", dependencies=workers)
    def worker_status(worker: str):
        return db.worker_status(worker)

    @app.post("/worker/instance/acquire", dependencies=workers)
    async def acquire_instance(body: InstanceRequest, request: fastapi.Request):
        lease = await run_in_threadpool(
            worker_instances.acquire, db, body.worker, body.installation, body.run
        )
        request.state.fence = worker_instances.Fence(body.worker, body.run, lease["epoch"])
        # Drop stale preview producers across relay instances before the new
        # process begins. Session state, ownership and worktrees are preserved.
        snapshot = await run_in_threadpool(db.snapshot)
        sessions = [
            row["id"]
            for row in snapshot["sessions"]
            if row["worker"] == body.worker and row["state"] == "open"
        ]
        await asyncio.gather(*(relay.close(session) for session in sessions))
        return lease

    @app.post("/worker/instance/renew", dependencies=workers)
    def renew_instance(request: fastapi.Request):
        return worker_instances.renew(db, request.state.fence)

    @app.post("/worker/instance/release", dependencies=workers)
    def release_instance(request: fastapi.Request):
        worker_instances.release(db, request.state.fence)
        return {"ok": True}

    @app.post("/api/workers/{worker}/revoke", dependencies=admin)
    async def revoke_worker(worker: str):
        await run_in_threadpool(db.revoke_worker, worker)
        snapshot = await run_in_threadpool(db.snapshot)
        for session in snapshot["sessions"]:
            if session["worker"] == worker:
                await relay.close(session["id"])
        return {"ok": True}

    @app.post("/api/jobs/{job}/cancel", dependencies=ui)
    def cancel(job: str, request: fastapi.Request):
        require_session(request, job_session(job), write=True)
        db.cancel(job)
        return {"ok": True}

    @app.post("/api/sessions/{session}", dependencies=ui)
    async def session_state(session: str, body: SessionUpdate, request: fastapi.Request):
        await run_in_threadpool(require_session, request, session, write=True)
        await run_in_threadpool(db.set_session_state, session, body.state)
        if body.state == "closed":
            await relay.close(session)
        return {"ok": True}

    @app.websocket("/worker/live/{session}")
    async def worker_live(ws: fastapi.WebSocket, session: str, worker: str):
        try:
            fence = worker_instances.Fence.from_headers(worker, ws.headers)
            with worker_instances.scope(db, fence):
                await relay.worker(ws, session, worker)
        except worker_instances.Lost:
            await ws.close(code=1008)

    @app.websocket("/api/sessions/{session}/live")
    async def viewer_live(ws: fastapi.WebSocket, session: str):
        await relay.viewer(ws, session)

    @app.get("/preview/{session}")
    def preview_link(session: str):
        if not IDENTIFIER.fullmatch(session):
            raise fastapi.HTTPException(404)
        return fastapi.responses.RedirectResponse("/#session=" + session)

    @app.post("/worker/presence", dependencies=workers)
    def presence(body: ClaimRequest, request: fastapi.Request):
        db.presence(
            body.worker,
            body.detail,
            body.kinds,
            max_active_sessions=body.max_active_sessions,
            capability_labels=body.capabilities,
            version=body.version,
            commit=body.commit,
            admitted=body.accept_jobs,
        )
        job = db.assignment(body.worker, request.state.fence)
        if job and job["kind"] == "agent":
            job.update(workflow.policy())
            job["session_context"] = db.context(job["session"])
        return db.worker_status(body.worker) | {"assignment": job}

    @app.post("/worker/jobs/{job}/start", dependencies=workers)
    def start_assignment(job: str, body: JobUpdate, request: fastapi.Request):
        return db.start_assignment(job, body.worker, body.lease, request.state.fence)

    @app.post("/worker/github-token", dependencies=workers)
    def github_token():
        if github is None:
            raise fastapi.HTTPException(503, "GitHub App is not configured")
        return github.read_token().payload()

    @app.post("/worker/github-token/revoke", dependencies=workers)
    def revoke_github_token(body: GitHubRevocation):
        if github is None:
            raise fastapi.HTTPException(503, "GitHub App is not configured")
        # Possession already permits revocation. Cleanup remains possible after
        # the execution lease has expired; it cannot grant new permissions.
        github.request("revoke", token=body.token.get_secret_value())
        return {"ok": True}

    @app.post("/worker/recover", dependencies=workers)
    def recover(body: WorkerRequest):
        db.recover(body.worker)
        return {"ok": True}

    @app.post("/worker/jobs/{job}/github-token", dependencies=workers)
    def github_job_token(job: str, body: JobUpdate):
        row = db.publishing_job(job, body.worker, body.lease, "agent")
        if github is None:
            raise fastapi.HTTPException(503, "GitHub App is not configured")
        assignment = github_sessions.assignment(db, row["session"], db.repository_config.repository)
        token = github.agent_token()
        db.publishing_job(job, body.worker, body.lease, "agent")
        return token.payload() | {"branch": assignment["branch"]}

    @app.post("/worker/jobs/{job}/google-token", dependencies=workers)
    def google_job_token(job: str, body: JobUpdate):
        db.publishing_job(job, body.worker, body.lease, "agent")
        result = {"enabled": False}
        if google_broker is not None:
            result = {"enabled": True, **google_broker.mint()}
        # Revalidate after the external call: cancellation or expiry must fence delivery too.
        db.publishing_job(job, body.worker, body.lease, "agent")
        return fastapi.responses.JSONResponse(result, headers={"Cache-Control": "no-store"})

    @app.post("/worker/jobs/{job}/slack-inputs", dependencies=workers)
    def slack_inputs(job: str, body: JobUpdate):
        db.publishing_job(job, body.worker, body.lease, "agent")
        with db.read() as connection:
            row = connection.execute(
                "SELECT s.source,i.message_ts FROM slack_inputs i JOIN jobs j ON j.id=i.job "
                "JOIN sessions s ON s.id=j.session WHERE i.job=%s",
                (job,),
            ).fetchone()
        if not row:
            raise fastapi.HTTPException(404, "Slack input metadata is unavailable")
        parts = row["source"].split(":")
        try:
            config = slack_replies.Config.from_env()
            if len(parts) != 4 or parts[:2] != ["slack", config.team]:
                raise fastapi.HTTPException(409, "Slack input belongs to another installation")
            with httpx.Client(trust_env=False) as client:
                result = slack_context.Reader(config, client).fetch(
                    parts[2], parts[3], row["message_ts"]
                )
        except slack_context.Unavailable as error:
            with db.connect() as connection:
                connection.execute(
                    "UPDATE slack_inputs SET error=%s WHERE job=%s", (str(error), job)
                )
            return fastapi.responses.JSONResponse({"error": str(error)}, status_code=422)
        except (httpx.HTTPError, OSError, ValueError, RuntimeError):
            message = "Slack inputs are temporarily unavailable; please mention me again to retry."
            with db.connect() as connection:
                connection.execute("UPDATE slack_inputs SET error=%s WHERE job=%s", (message, job))
            raise fastapi.HTTPException(503, message) from None
        db.publishing_job(job, body.worker, body.lease, "agent")
        with db.connect() as connection:
            connection.execute("UPDATE slack_inputs SET error='' WHERE job=%s", (job,))
        return fastapi.responses.JSONResponse(result, headers={"Cache-Control": "no-store"})

    @app.post("/worker/jobs/{job}/publish-check", dependencies=workers)
    def publish_check(job: str, body: JobUpdate):
        row = db.publishing_job(
            job, body.worker, body.lease, ("publish", "agent"), allow_completed=True
        )
        proof_job = (
            job
            if row["kind"] == "agent"
            else db.publication_context(row["session"], job)["proof_job"]
        )
        if github is None:
            raise fastapi.HTTPException(503, "GitHub App is not configured")
        assignment = github_sessions.assignment(db, row["session"], db.repository_config.repository)
        existing = github.pull_request(
            row["session"], branch=assignment["branch"], number=assignment["pr"]
        )
        if not existing or existing["state"] != "open":
            if row["kind"] == "agent":
                return {"ok": True, "proof_job": proof_job, "pr": {}}
            raise fastapi.HTTPException(
                409, "Publish an agent-authored draft before retrying proof"
            )
        public_url = os.environ.get("MOBILE_DEV_PUBLIC_URL", "").rstrip("/")
        if not public_url:
            raise fastapi.HTTPException(503, "Public session URL is not configured")
        db.publishing_job(job, body.worker, body.lease, ("publish", "agent"), allow_completed=True)
        with db.connect() as connection:
            assignment = github_sessions.associate(
                connection,
                row["session"],
                assignment["repository"],
                assignment["branch"],
                existing["number"],
            )
            connection.execute(
                "UPDATE session_lifecycle SET pr_url=%s WHERE session=%s",
                (existing["html_url"], row["session"]),
            )
        github.attach_session(
            row["session"], public_url, branch=assignment["branch"], number=assignment["pr"]
        )
        with db.read() as connection:
            proof_jobs = [
                record["id"]
                for record in connection.execute(
                    "SELECT id FROM jobs WHERE session=%s AND kind='agent' AND rowid<=%s "
                    "AND state IN ('succeeded','failed','cancelled') ORDER BY rowid",
                    (row["session"], row["rowid"]),
                )
            ]
        return {"ok": True, "proof_job": proof_job, "proof_jobs": proof_jobs, "pr": existing}

    @app.post("/worker/jobs/{job}/proofs", dependencies=workers)
    def register_proof(job: str, body: ProofRequest):
        return db.register_proof(
            job, body.worker, body.lease, body.proof_job, body.name, body.sha256, body.size
        )

    @app.put("/worker/jobs/{job}/proofs/{identity}", dependencies=workers)
    async def upload_proof(job: str, identity: str, request: fastapi.Request):
        worker = request.headers.get("x-mobile-dev-worker", "")
        lease = request.headers.get("x-mobile-dev-lease", "")
        proof = await run_in_threadpool(db.proof_for_publish, job, worker, lease, identity)
        if github is None:
            raise fastapi.HTTPException(503, "GitHub App is not configured")
        assignment = await run_in_threadpool(
            github_sessions.publication, db, proof["session"], db.repository_config.repository
        )
        if proof["pr_number"] is not None and proof["pr_number"] != assignment["pr"]:
            raise failures.InvariantViolation(
                "Recording proof conflicts with its GitHub session association"
            )
        if proof["state"] == "attached":
            return proof
        if not proof["url"]:
            # Admit one staged recording, without accumulating waiting worker
            # requests while its sender or the storage SDK is slow.
            if recording_upload.locked():
                raise fastapi.HTTPException(
                    503, "Recording upload busy; retry shortly", headers={"Retry-After": "3"}
                )
            async with recording_upload:
                if recording_store is None:
                    raise fastapi.HTTPException(503, "Private recordings storage is not configured")
                digest, size = hashlib.sha256(), 0
                with tempfile.NamedTemporaryFile(suffix=".mp4") as temporary:
                    async for block in request.stream():
                        size += len(block)
                        if size > proof["size"]:
                            raise fastapi.HTTPException(413, "Proof exceeds its registered size")
                        digest.update(block)
                        temporary.write(block)
                    temporary.flush()
                    temporary.seek(0)
                    if size != proof["size"] or digest.hexdigest() != proof["sha256"]:
                        raise fastapi.HTTPException(400, "Proof checksum or size mismatch")
                    if b"ftyp" not in temporary.read(32):
                        raise fastapi.HTTPException(415, "MP4 recording required")
                    await run_in_threadpool(db.proof_for_publish, job, worker, lease, identity)
                    url = await asyncio.to_thread(recording_store.upload, temporary.name, proof)
                    await run_in_threadpool(db.proof_uploaded, identity, url)
        proof = await run_in_threadpool(db.proof_for_publish, job, worker, lease, identity)
        await run_in_threadpool(
            db.publishing_job, job, worker, lease, ("publish", "agent"), allow_completed=True
        )
        if recording_store is None:
            raise fastapi.HTTPException(503, "Private recordings storage is not configured")
        recording_url = recording_store.public_url + "/recordings/session/" + proof["session"]
        assignment = await run_in_threadpool(
            github_sessions.publication, db, proof["session"], db.repository_config.repository
        )
        number, comment_url = await asyncio.to_thread(
            github.attach_proof,
            proof["session"],
            recording_url,
            branch=assignment["branch"],
            number=assignment["pr"],
        )
        await run_in_threadpool(db.proof_attached, identity, number, comment_url)
        return await run_in_threadpool(db.proof_for_publish, job, worker, lease, identity)

    @app.post("/worker/jobs/{job}/agent-token", dependencies=workers)
    def agent_token(job: str, body: JobUpdate):
        db.publishing_job(
            job,
            body.worker,
            body.lease,
            "agent",
        )
        path = os.environ.get("MOBILE_DEV_CLAUDE_TOKEN_PATH")
        if not path:
            raise fastapi.HTTPException(503, "Claude credential is not configured")
        try:
            token = Path(path).read_text().strip()
        except OSError:
            raise fastapi.HTTPException(503, "Claude credential is unavailable") from None
        if not re.fullmatch(r"sk-ant-oat01-[A-Za-z0-9_-]+", token):
            raise fastapi.HTTPException(503, "Claude OAuth credential has an invalid format")
        return {
            "token": token,
            "stop_check_instructions": stop_check.instructions(),
        }

    @app.post("/worker/jobs/{job}/heartbeat", dependencies=workers)
    def heartbeat(job: str, body: JobUpdate):
        return db.heartbeat(job, body.worker, body.lease)

    @app.post("/worker/jobs/{job}/stop-request", dependencies=workers)
    def stop_request(job: str, body: JobUpdate):
        return db.stop_request(job, body.worker, body.lease)

    @app.post("/worker/jobs/{job}/finish", dependencies=workers)
    def finish(job: str, body: JobUpdate):
        db.finish(
            job,
            body.worker,
            body.lease,
            body.state,
            body.message,
            simulator_active=body.simulator_active,
            enrichment_pending=body.enrichment_pending,
            summary=body.summary,
            summary_outcome=body.summary_outcome,
        )
        return {"ok": True}

    @app.post("/worker/jobs/{job}/enrich", dependencies=workers)
    def enrich(job: str, body: JobUpdate):
        db.enrich(
            job,
            body.worker,
            body.lease,
            body.message,
            body.summary,
            body.summary_outcome,
            pending=body.enrichment_pending,
        )
        return {"ok": True}

    @app.post("/worker/jobs/{job}/reconcile", dependencies=workers)
    def reconcile_completion(job: str, body: JobUpdate):
        return db.reconcile_completion(job, body.worker, body.lease)

    @app.post("/worker/preview", dependencies=workers)
    def preview(body: PreviewRequest):
        reply = db.preview_poll(body.worker, consume_actions=body.consume_actions)
        reply["desired"] = session_lifecycle.plan(
            db, body.worker, viewers=relay.connected_viewers()
        )
        with db.read() as connection:
            reply["stopping"] = [
                r["session"]
                for r in connection.execute(
                    "SELECT p.session FROM preview_requests p JOIN sessions s ON s.id=p.session "
                    "WHERE s.worker=%s AND p.state='stopping'",
                    (body.worker,),
                )
            ]
        reply["expired"] = (
            session_lifecycle.expiry_candidates(db, body.worker, protected=body.protected_sessions)
            if body.maintenance
            else []
        )
        return reply

    @app.post("/worker/preview-state", dependencies=workers)
    def preview_state(body: PreviewState):
        try:
            if body.state == "cleaned":
                session_lifecycle.cleaned(db, body.worker, body.session)
            else:
                session_lifecycle.acknowledge(db, body.worker, body.session, body.state, body.error)
        except ValueError as error:
            raise fastapi.HTTPException(409, str(error)) from None
        return {"ok": True}

    @app.post("/worker/jobs/{job}/events", dependencies=workers)
    def job_activity(job: str, body: ActivityBatch):
        with db.connect(worker=body.worker) as connection:
            db.expire(connection, body.worker)
            assignment = db.owned_job(connection, job, body.worker, body.lease)
            if (
                assignment["state"] not in ("running", "cancelling")
                or assignment["deadline"] <= time.time()
            ):
                raise store.Conflict("Job no longer active")
            for message in body.messages:
                db.add_event(connection, assignment["session"], "[activity] " + message, job)
            connection.execute(
                "DELETE FROM events WHERE job=%s AND message LIKE '[activity] %%' AND id NOT IN "
                "(SELECT id FROM events WHERE job=%s AND message LIKE '[activity] %%' ORDER BY id DESC LIMIT 500)",
                (job, job),
            )
        return {"ok": True}

    @app.post("/worker/jobs/{job}/preview-build", dependencies=workers)
    def preview_build(job: str, body: PreviewBuild):
        assignment = db.publishing_job(job, body.worker, body.lease, "agent", allow_completed=True)
        with db.connect(worker=body.worker) as connection:
            session_lifecycle.touch(connection, assignment["session"])
            if body.pr_url:
                connection.execute(
                    "UPDATE session_lifecycle SET pr_url=%s WHERE session=%s",
                    (body.pr_url, assignment["session"]),
                )
            if body.build:
                connection.execute(
                    "UPDATE session_lifecycle SET build=%s WHERE session=%s",
                    (json.dumps(body.build.model_dump() | {"job_id": job}), assignment["session"]),
                )
        return {"ok": True}

    return app
