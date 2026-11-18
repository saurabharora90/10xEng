"""Ephemeral authenticated H.264 and ordered input relay; never persist video."""

import asyncio
import contextlib
import hmac
import json
import logging
import time

import anyio
import fastapi
import psycopg
import pydantic

from mobile_dev import (
    database,
    preview_protocol,
    session_lifecycle,
    store,
    ui_access,
    worker_auth,
    worker_instances,
)

LOGGER = logging.getLogger(__name__)
REFRESH_SECONDS = 30
AUTHORIZATION_SECONDS = 32
DATABASE_SECONDS = 0.75
# Demand updates wait for scheduling writes without extending read authority.
DEMAND_SECONDS = 5


async def database_work(function, *args, timeout=DATABASE_SECONDS):
    deadline = time.monotonic() + timeout

    def run():
        left = deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError("Preview database work expired before starting")
        with database.budget(left):
            return function(*args)

    return await asyncio.wait_for(asyncio.to_thread(run), timeout)


class Authorization:
    """Event-loop-owned permissions; offloaded checks return data, never mutate this cache."""

    def __init__(self, check):
        self.check = check
        self.state = (False, False, 0.0)
        self.generation = 0

    def allowed(self, *, write=False):
        read, writable, expires = self.state
        return read and (not write or writable) and time.monotonic() < expires

    def invalidate(self):
        self.generation += 1
        self.state = (False, False, 0.0)

    async def refresh(self, timeout=DATABASE_SECONDS):
        started = time.monotonic()
        generation = self.generation
        read, writable = await database_work(self.check, timeout=timeout)
        if generation != self.generation:
            return False
        self.state = (read, writable, started + AUTHORIZATION_SECONDS)
        return self.allowed()

    async def watch(self, ws, disconnect):
        try:
            while self.allowed():
                # Schedule from the previous check's start, not its completion.
                wait = self.state[2] - AUTHORIZATION_SECONDS + REFRESH_SECONDS - time.monotonic()
                await asyncio.sleep(max(0, wait))
                remaining = self.state[2] - time.monotonic()
                if remaining <= 0:
                    break
                writable = self.state[1]
                try:
                    refreshed = await self.refresh(min(DATABASE_SECONDS, remaining))
                except (TimeoutError, psycopg.Error):
                    # Retry within the existing permission lease. A transient database
                    # delay must not tear down a healthy stream or extend authority.
                    await asyncio.sleep(min(0.25, max(0, self.state[2] - time.monotonic())))
                    continue
                if not refreshed:
                    break
                if writable and not self.state[1]:
                    # Reconnect with read-only authority after a write grant is withdrawn.
                    break
        except Exception as error:
            LOGGER.warning("Preview authorization unavailable: %s", type(error).__name__)
        finally:
            self.invalidate()
            await disconnect(ws, code=1008)


class ViewerAuthorization:
    """Connection permission bounded by the browser login, without renewal polling."""

    def __init__(self, principal):
        self.principal = principal
        self.active = True
        self.identity = ""

    def allowed(self, *, write=False):
        return self.active and time.time() < self.principal.expires

    def invalidate(self):
        self.active = False


class Input(pydantic.BaseModel):
    kind: str = pydantic.Field(pattern=r"^(touch|home|key|release|text|restart)$")
    text: str = pydantic.Field(default="", max_length=500)
    phase: str = pydantic.Field(default="end", pattern=r"^(begin|move|end)$")
    x: float = pydantic.Field(default=0, ge=0, le=1, allow_inf_nan=False)
    y: float = pydantic.Field(default=0, ge=0, le=1, allow_inf_nan=False)
    # USB keyboard usages: letters, digits, Enter, Backspace, punctuation.
    key: int = pydantic.Field(default=40, ge=4, le=56)
    shift: bool = False
    id: int = pydantic.Field(default=0, ge=0, le=2**53 - 1)


class Channel:
    def __init__(self):
        self.producer = None
        self.authorization = None
        self.description = None
        self.viewers = {}
        self.controller = None
        self.permissions = {}
        self.inputs = asyncio.Queue(maxsize=64)


class Relay:
    def __init__(self, db, ui_token, *, worker_auth, access=None):
        self.db = db
        self.ui_token = ui_token
        self.worker_auth = worker_auth
        self.access = access
        self.channels = {}
        self.retiring = set()
        self.viewer_authorizations = {}

    async def disconnect(self, ws, code=1013):
        with contextlib.suppress(RuntimeError, fastapi.WebSocketDisconnect, TimeoutError):
            await asyncio.wait_for(ws.close(code=code), 2)

    def retire(self, ws):
        task = asyncio.create_task(self.disconnect(ws))
        self.retiring.add(task)
        task.add_done_callback(self.retiring.discard)

    def owns(self, session, worker=None, *, connection):
        row = connection.execute("SELECT * FROM sessions WHERE id=%s", (session,)).fetchone()
        return bool(row and row["state"] == "open" and (worker is None or row["worker"] == worker))

    async def close(self, session):
        sockets = set()
        for ws, (identity, permission) in list(self.viewer_authorizations.items()):
            if identity == session:
                permission.invalidate()
                sockets.add(ws)
        channel = self.channels.pop(session, None)
        if channel:
            sockets.update(channel.viewers)
            for permission in channel.permissions.values():
                permission.invalidate()
            if channel.producer:
                if channel.authorization is not None:
                    channel.authorization.invalidate()
                sockets.add(channel.producer)
        await asyncio.gather(*(self.disconnect(ws, code=1012) for ws in sockets))

    async def close_login(self, session_hash):
        sockets = []
        for ws, (_, permission) in list(self.viewer_authorizations.items()):
            if permission.principal.session_hash == session_hash:
                permission.invalidate()
                sockets.append(ws)
        await asyncio.gather(*(self.disconnect(ws, code=1008) for ws in sockets))

    def viewer_principal(self, ws, session):
        origin = ws.headers.get("origin", "")
        expected = f"{'https' if ws.url.scheme == 'wss' else 'http'}://{ws.url.netloc}"
        if origin != expected:
            return None
        with self.db.read() as connection:
            if self.access is not None:
                try:
                    principal = self.access.authenticate(
                        ws.headers, ws.cookies, websocket=True, connection=connection
                    )
                except ui_access.AuthError:
                    return None
            else:
                credential = ws.cookies.get("mobile_dev", "")
                if not credential.isascii() or not hmac.compare_digest(credential, self.ui_token):
                    return None
                principal = ui_access.Principal(None, True, float("inf"))
            return principal if self.owns(session, connection=connection) else None

    def permissions(self, ws, session, worker):
        if self.worker_auth is None:
            return False, False
        try:
            fence = worker_instances.Fence.from_headers(worker, ws.headers)
            with worker_instances.scope(self.db, fence), self.db.read() as connection:
                self.worker_auth.authorize(
                    ws.headers.get("authorization", ""), worker, connection=connection
                )
                valid = self.owns(session, worker, connection=connection)
                return valid, valid
        except (worker_auth.AuthenticationError, worker_instances.Lost):
            return False, False

    async def authenticate_viewer(self, ws, session):
        try:
            principal = await database_work(self.viewer_principal, ws, session)
            if principal is not None:
                permission = ViewerAuthorization(principal)
                await ws.accept()
                self.viewer_authorizations[ws] = (session, permission)
                return permission
        except (Exception, asyncio.CancelledError) as error:
            if not isinstance(error, asyncio.CancelledError):
                LOGGER.warning("Preview authentication unavailable: %s", type(error).__name__)
        with anyio.CancelScope(shield=True):
            await self.disconnect(ws, code=1008)
        return None

    async def authenticate(self, ws, session, worker):
        authorization = Authorization(lambda: self.permissions(ws, session, worker))
        try:
            if await authorization.refresh():
                await ws.accept()
                return authorization
        except (Exception, asyncio.CancelledError) as error:
            if not isinstance(error, asyncio.CancelledError):
                LOGGER.warning("Preview authentication unavailable: %s", type(error).__name__)
        authorization.invalidate()
        with anyio.CancelScope(shield=True):
            await self.disconnect(ws, code=1008)
        return None

    async def worker(self, ws: fastapi.WebSocket, session: str, worker: str):
        authorization = await self.authenticate(ws, session, worker)
        if authorization is None:
            return
        channel = self.channels.setdefault(session, Channel())
        if channel.producer:
            await ws.close(code=1008)
            return
        channel.producer = ws
        channel.authorization = authorization

        async def inputs():
            try:
                while True:
                    body = await channel.inputs.get()
                    if isinstance(body, tuple):
                        body, permission = body
                        if not permission.allowed(write=True):
                            continue
                    if not authorization.allowed():
                        return
                    await asyncio.wait_for(ws.send_text(body), 2)
            finally:
                with contextlib.suppress(RuntimeError, fastapi.WebSocketDisconnect):
                    await ws.close()

        sender = asyncio.create_task(inputs())
        checking = asyncio.create_task(authorization.watch(ws, self.disconnect))
        try:
            while True:
                # An unchanged simulator framebuffer may emit no video. Transport
                # ping/pong and the authorization watcher detect lost connections.
                message = await ws.receive()
                if not authorization.allowed():
                    break
                if message["type"] == "websocket.disconnect":
                    break
                data = message.get("bytes")
                text = message.get("text")
                if data is not None:
                    if not preview_protocol.valid_packet(data):
                        break
                    if data[0] == 1:
                        channel.description = data
                elif text:
                    # Only small input acknowledgments may return from the native bridge.
                    if len(text) > 1000:
                        break
                    ack = json.loads(text)
                    if (
                        not isinstance(ack, dict)
                        or not isinstance(ack.get("id"), int)
                        or ack.get("ok") is not True
                    ):
                        break
                else:
                    break
                for viewer, queue in list(channel.viewers.items()):
                    try:
                        queue.put_nowait(data if data is not None else text)
                    except asyncio.QueueFull:
                        try:
                            # A network burst can fill a healthy viewer's queue before
                            # its sender runs. Allow it to drain before declaring it slow.
                            await asyncio.wait_for(
                                queue.put(data if data is not None else text), 0.25
                            )
                        except TimeoutError:
                            # Never discard H.264 references for a persistently slow viewer.
                            channel.viewers.pop(viewer, None)
                            self.retire(viewer)
        except (
            fastapi.WebSocketDisconnect,
            asyncio.CancelledError,
            TimeoutError,
            ValueError,
            RuntimeError,
        ):
            pass
        finally:
            with anyio.CancelScope(shield=True):
                authorization.invalidate()
                sender.cancel()
                checking.cancel()
                await asyncio.gather(sender, checking, return_exceptions=True)
                if self.channels.get(session) is channel and channel.producer is ws:
                    await self.close(session)
                with contextlib.suppress(RuntimeError, fastapi.WebSocketDisconnect):
                    await ws.close()

    async def viewer(self, ws: fastapi.WebSocket, session: str):
        authorization = await self.authenticate_viewer(ws, session)
        if authorization is None:
            return
        try:
            identity = await database_work(
                session_lifecycle.view, self.db, session, timeout=DEMAND_SECONDS
            )
        except (asyncio.CancelledError, ValueError, psycopg.Error, TimeoutError):
            self.viewer_authorizations.pop(ws, None)
            authorization.invalidate()
            with anyio.CancelScope(shield=True):
                await self.disconnect(ws, code=1008)
            return

        try:
            # Sign-out or session closure can race admission. Check once after it,
            # then use the login expiry and explicit socket-close events.
            if not authorization.allowed() or not await database_work(
                self.viewer_principal, ws, session
            ):
                return
            authorization.identity = identity
            await self.waiting_viewer(ws, session, authorization)
        except (fastapi.WebSocketDisconnect, asyncio.CancelledError, psycopg.Error, TimeoutError):
            pass
        finally:
            self.viewer_authorizations.pop(ws, None)
            authorization.invalidate()
            with anyio.CancelScope(shield=True):
                await self.disconnect(ws, code=1008)
                try:
                    await database_work(
                        session_lifecycle.leave, self.db, identity, timeout=DEMAND_SECONDS
                    )
                except (psycopg.Error, TimeoutError):
                    # The durable viewer deadline still releases abandoned demand.
                    LOGGER.warning("Preview disconnect cleanup unavailable")

    def connected_viewers(self):
        return [
            (permission.identity, session)
            for session, permission in list(self.viewer_authorizations.values())
            if permission.identity and permission.allowed()
        ]

    def preview_status(self, session):
        with self.db.read() as connection:
            return connection.execute(
                "SELECT state,error FROM preview_requests WHERE session=%s", (session,)
            ).fetchone()

    async def waiting_viewer(self, ws, session, authorization):
        while True:
            channel = self.channels.get(session)
            if channel and channel.producer:
                break
            if not authorization.allowed():
                await ws.close(code=1008)
                return
            request = await database_work(self.preview_status, session)
            if not authorization.allowed():
                return
            if request and request["state"] == "error":
                await ws.send_json(
                    {"preview_status": request["error"], "preview_unavailable": True}
                )
                await ws.close(code=1008)
                return
            state = request["state"] if request else "reconnecting"
            statuses = {
                "queued": "Queued for the owning Mac",
                "starting": "Starting simulator",
            }
            await ws.send_json(
                {
                    "preview_state": state if state in statuses else "reconnecting",
                    "preview_status": statuses.get(state, "Reconnecting to simulator"),
                }
            )
            try:
                message = await asyncio.wait_for(ws.receive(), 1)
                if message["type"] == "websocket.disconnect":
                    return
            except TimeoutError:
                pass
        queue = asyncio.Queue(maxsize=16)
        channel.viewers[ws] = queue
        channel.permissions[ws] = authorization
        if channel.controller is None and authorization.allowed(write=True):
            channel.controller = ws
        if channel.description:
            queue.put_nowait(channel.description)

        async def frames():
            try:
                while authorization.allowed():
                    if channel.controller is ws and not authorization.allowed(write=True):
                        return
                    if channel.controller is None and authorization.allowed(write=True):
                        channel.controller = ws
                        await asyncio.wait_for(ws.send_json({"controller": True}), 2)
                    try:
                        message = await asyncio.wait_for(queue.get(), 1)
                    except TimeoutError:
                        if authorization.allowed():
                            await asyncio.wait_for(ws.send_json({"heartbeat": True}), 2)
                        continue
                    if not authorization.allowed():
                        return
                    if isinstance(message, bytes):
                        await asyncio.wait_for(ws.send_bytes(message), 2)
                    else:
                        await asyncio.wait_for(ws.send_text(message), 2)
            finally:
                with contextlib.suppress(RuntimeError, fastapi.WebSocketDisconnect):
                    await ws.close()

        sender = None
        try:
            await ws.send_json({"controller": channel.controller is ws})
            sender = asyncio.create_task(frames())
            # A fresh subscription creates an encoder whose first frame is an IDR.
            # Natural keyframes can be a minute apart on an idle framebuffer.
            channel.inputs.put_nowait('{"kind":"keyframe","id":0}')
            while True:
                raw = await ws.receive_text()
                if len(raw) > 2048 or ws not in channel.viewers or not authorization.allowed():
                    break
                if channel.controller is not ws or not authorization.allowed(write=True):
                    continue
                body = Input.model_validate_json(raw)
                if body.kind in ("text", "restart"):
                    await database_work(
                        self.db.enqueue_action,
                        session,
                        {"kind": body.kind, **({"text": body.text} if body.kind == "text" else {})},
                    )
                    queue.put_nowait(json.dumps({"id": body.id, "ok": True, "queued": True}))
                else:
                    channel.inputs.put_nowait((body.model_dump_json(), authorization))
        except (
            fastapi.WebSocketDisconnect,
            pydantic.ValidationError,
            asyncio.QueueFull,
            RuntimeError,
            store.Conflict,
            psycopg.Error,
            TimeoutError,
        ):
            pass
        finally:
            with anyio.CancelScope(shield=True):
                authorization.invalidate()
                channel.viewers.pop(ws, None)
                channel.permissions.pop(ws, None)
                if sender:
                    sender.cancel()
                if channel.controller is ws:
                    channel.controller = None
                    # Release a held finger on disconnect. Overflow forces a fresh native bridge.
                    try:
                        channel.inputs.put_nowait('{"kind":"release","id":0}')
                    except asyncio.QueueFull:
                        await self.close(session)
                    else:
                        next_viewer = next(
                            (
                                viewer
                                for viewer in channel.viewers
                                if viewer in channel.permissions
                                and channel.permissions[viewer].allowed(write=True)
                            ),
                            None,
                        )
                        if next_viewer:
                            channel.controller = next_viewer
                            try:
                                channel.viewers[next_viewer].put_nowait('{"controller":true}')
                            except asyncio.QueueFull:
                                await self.close(session)
                if sender:
                    await asyncio.gather(sender, return_exceptions=True)
                with contextlib.suppress(RuntimeError, fastapi.WebSocketDisconnect):
                    await ws.close()
