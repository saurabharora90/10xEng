"""Exercise real authenticated WebSocket relay routing and lifecycle."""

import asyncio
import json

import pytest
from app_support import FENCE, create_app, seed_instance
from app_support import start_job as claim_job
from fastapi.testclient import TestClient
from job_support import start_job
from starlette.websockets import WebSocketDisconnect
from test_preview_protocol import audio

from mobile_dev import live, store, worker_auth

UI = "u" * 30
WORKER = "w" * 30
ORIGIN = {"origin": "http://testserver"}


def setup_client(tmp_path):
    client = TestClient(create_app(UI))
    client.post("/login", json={"token": UI})
    body = dict(title="Test", owner="A", source="a", prompt="check", request_key="a")
    session = client.post("/api/requests", json=body).json()["session"]
    headers = {"Authorization": f"Bearer {WORKER}", **FENCE}
    claim_job(client, json={"worker": "mac"}, headers=headers)
    return client, session, headers


@pytest.mark.parametrize(
    ("state", "expected"),
    [
        ("queued", "queued"),
        ("starting", "starting"),
        ("active", "reconnecting"),
        ("stopping", "reconnecting"),
        ("idle", "reconnecting"),
    ],
)
def test_waiting_preview_distinguishes_startup_from_transport_reconnection(
    tmp_path, state, expected
):
    client, session, _ = setup_client(tmp_path)
    db = client.app.state.store
    with (
        client,
        client.websocket_connect(f"/api/sessions/{session}/live", headers=ORIGIN) as viewer,
    ):
        assert viewer.receive_json()["preview_state"] == "queued"
        with db.connect() as connection:
            connection.execute(
                "UPDATE preview_requests SET state=%s WHERE session=%s", (state, session)
            )
        # Wake the waiting loop without waiting for its heartbeat deadline.
        viewer.send_json({})
        for _ in range(3):
            status = viewer.receive_json()
            if status["preview_state"] == expected:
                break
        assert status["preview_state"] == expected
        assert ("Queued" in status["preview_status"]) == (state == "queued")


def test_live_authentication_and_session_ownership(tmp_path):
    client, sid, headers = setup_client(tmp_path)
    with client:
        for path, custom in [
            (f"/api/sessions/{sid}/live", {"origin": "https://evil.test"}),
            (f"/worker/live/{sid}?worker=mac", {}),
            (f"/worker/live/{sid}?worker=other", headers),
        ]:
            with pytest.raises(WebSocketDisconnect):
                with client.websocket_connect(path, headers=custom):
                    pass


def test_two_sessions_on_one_worker_route_video_input_and_close_independently(tmp_path):
    client, a, headers = setup_client(tmp_path)
    db = client.app.state.store
    first = db.snapshot()["jobs"][0]
    db.finish(first["id"], "mac", first["lease"], "succeeded", "done")
    b = client.post(
        "/api/requests",
        json={"owner": "B", "source": "b", "prompt": "second session", "request_key": "b"},
    ).json()["session"]
    assert (
        claim_job(client, json={"worker": "mac", "max_active_sessions": 2}, headers=headers).json()[
            "assignment"
        ]["session"]
        == b
    )
    with (
        client,
        client.websocket_connect(f"/worker/live/{a}?worker=mac", headers=headers) as pa,
        client.websocket_connect(f"/worker/live/{b}?worker=mac", headers=headers) as pb,
        client.websocket_connect(f"/api/sessions/{a}/live", headers=ORIGIN) as va,
        client.websocket_connect(f"/api/sessions/{b}/live", headers=ORIGIN) as vb,
    ):
        assert va.receive_json() == vb.receive_json() == {"controller": True}
        assert pa.receive_json()["kind"] == pb.receive_json()["kind"] == "keyframe"
        frame_a, frame_b = b"\x02" + b"\0" * 8 + b"session-a", b"\x02" + b"\0" * 8 + b"session-b"
        pb.send_bytes(frame_b)
        pa.send_bytes(frame_a)
        assert va.receive_bytes() == frame_a and vb.receive_bytes() == frame_b
        audio_a, audio_b = audio(timestamp=1), audio(timestamp=2)
        pa.send_bytes(audio_a)
        pb.send_bytes(audio_b)
        assert va.receive_bytes() == audio_a and vb.receive_bytes() == audio_b
        va.send_json({"kind": "home", "id": 101})
        vb.send_json({"kind": "home", "id": 202})
        assert pa.receive_json()["id"] == 101 and pb.receive_json()["id"] == 202
        client.post(f"/api/sessions/{a}", json={"state": "closed"}).raise_for_status()
        pb.send_bytes(audio_b)
        assert vb.receive_bytes() == audio_b


@pytest.mark.parametrize("kind", ["text", "restart"])
def test_queued_text_requires_current_controller(tmp_path, kind):
    client, sid, headers = setup_client(tmp_path)
    with (
        client,
        client.websocket_connect(f"/worker/live/{sid}?worker=mac", headers=headers) as producer,
    ):
        with client.websocket_connect(f"/api/sessions/{sid}/live", headers=ORIGIN) as controller:
            assert controller.receive_json() == {"controller": True}
            producer.receive_json()
            with client.websocket_connect(f"/api/sessions/{sid}/live", headers=ORIGIN) as viewer:
                assert viewer.receive_json() == {"controller": False}
                producer.receive_json()
                viewer.send_json({"kind": kind, "text": "not allowed", "id": 70})
                controller.send_json({"kind": kind, "text": "allowed", "id": 71})
                assert controller.receive_json() == {"id": 71, "ok": True, "queued": True}
                assert (
                    client.post(
                        f"/api/sessions/{sid}/input", json={"kind": "text", "text": "bypass"}
                    ).status_code
                    == 404
                )
                actions = client.app.state.store.preview_poll("mac")["actions"]
                assert [json.loads(item["payload"]) for item in actions] == [
                    {"kind": kind, **({"text": "allowed"} if kind == "text" else {})}
                ]


def test_video_input_late_join_and_disconnect_release(tmp_path):
    client, sid, headers = setup_client(tmp_path)
    with (
        client,
        client.websocket_connect(f"/worker/live/{sid}?worker=mac", headers=headers) as producer,
    ):
        with client.websocket_connect(f"/api/sessions/{sid}/live", headers=ORIGIN) as viewer:
            assert viewer.receive_json() == {"controller": True}
            assert producer.receive_json() == {"kind": "keyframe", "id": 0}
            description = b"\x01" + b"\0" * 8 + b"avcC"
            keyframe = b"\x02" + b"\0" * 8 + b"keyframe"
            producer.send_bytes(description)
            assert viewer.receive_bytes() == description
            producer.send_bytes(keyframe)
            assert viewer.receive_bytes() == keyframe
            with client.websocket_connect(f"/api/sessions/{sid}/live", headers=ORIGIN) as second:
                assert second.receive_json() == {"controller": False}
                assert producer.receive_json() == {"kind": "keyframe", "id": 0}
                assert second.receive_bytes() == description
                second.send_json({"kind": "home", "id": 44})
                viewer.send_json({"kind": "touch", "phase": "begin", "x": 0.2, "y": 0.5, "id": 1})
                action = producer.receive_json()
                assert action["kind"] == "touch" and action["id"] == 1
                producer.send_json({"id": 1, "ok": True})
                assert viewer.receive_json() == {"id": 1, "ok": True}
                assert second.receive_json() == {"id": 1, "ok": True}
        assert producer.receive_json() == {"kind": "release", "id": 0}


def test_closed_session_disconnects_stream_and_invalid_input_is_rejected(tmp_path):
    client, sid, headers = setup_client(tmp_path)
    with (
        client,
        client.websocket_connect(f"/worker/live/{sid}?worker=mac", headers=headers) as producer,
    ):
        with client.websocket_connect(f"/api/sessions/{sid}/live", headers=ORIGIN) as viewer:
            assert viewer.receive_json()["controller"]
            assert producer.receive_json() == {"kind": "keyframe", "id": 0}
            viewer.send_text(json.dumps({"kind": "touch", "x": 2}))
            with pytest.raises(WebSocketDisconnect):
                viewer.receive_json()
            assert producer.receive_json() == {"kind": "release", "id": 0}
        client.post(f"/api/sessions/{sid}", json={"state": "closed"})
        assert producer.receive()["type"] == "websocket.close"


def test_control_handoff_and_producer_failure_disconnect_viewers(tmp_path):
    client, sid, headers = setup_client(tmp_path)
    with (
        client,
        client.websocket_connect(f"/worker/live/{sid}?worker=mac", headers=headers) as producer,
    ):
        with client.websocket_connect(f"/api/sessions/{sid}/live", headers=ORIGIN) as first:
            assert first.receive_json()["controller"]
            assert producer.receive_json() == {"kind": "keyframe", "id": 0}
            with client.websocket_connect(f"/api/sessions/{sid}/live", headers=ORIGIN) as second:
                assert not second.receive_json()["controller"]
                assert producer.receive_json() == {"kind": "keyframe", "id": 0}
                first.close()
                assert producer.receive_json() == {"kind": "release", "id": 0}
                assert second.receive_json() == {"controller": True}
                second.send_json({"kind": "home", "id": 8})
                assert producer.receive_json()["id"] == 8
                producer.send_bytes(b"invalid")
                with pytest.raises(WebSocketDisconnect):
                    second.receive_json()


def test_stalled_viewer_does_not_stop_healthy_video():
    # Fake only the WebSocket transport. Exercise real relay/queues and PostgreSQL ownership.
    class Socket:
        def __init__(self, stalled=False):
            self.headers = {
                "authorization": f"Bearer {WORKER}",
                **{key.lower(): value for key, value in FENCE.items()},
            }
            self.incoming = asyncio.Queue()
            self.accepted = asyncio.Event()
            self.closed = False
            self.stalled = stalled

        async def accept(self):
            self.accepted.set()

        async def receive(self):
            return await self.incoming.get()

        async def close(self, code=1000):
            if self.stalled:
                raise TimeoutError("Close handshake stalled")
            self.closed = True

        async def send_text(self, _text):
            pass

    async def run():
        db = store.Store()
        job = db.submit(
            title="A", owner="A", source="a", prompt="a", kind="diagnostic", request_key="a"
        )
        db.register_worker("mac")
        seed_instance(db, "mac")
        db.set_worker_drain("mac", False)
        start_job(db, "mac", "")
        relay = live.Relay(db, UI, worker_auth=worker_auth.WorkerAuth(db))
        producer, slow, healthy = Socket(), Socket(True), Socket()
        task = asyncio.create_task(relay.worker(producer, job["session"], "mac"))
        await producer.accepted.wait()
        # accept() and channel registration complete in the same event-loop turn.
        await asyncio.sleep(0)
        channel = relay.channels[job["session"]]
        blocked = asyncio.Queue(maxsize=1)
        blocked.put_nowait(b"queued")
        output = asyncio.Queue(maxsize=4)
        channel.viewers[slow] = blocked
        channel.viewers[healthy] = output
        packet = b"\x02" + b"\0" * 8 + b"frame"
        try:
            for _ in range(2):
                await producer.incoming.put({"type": "websocket.receive", "bytes": packet})
                assert await asyncio.wait_for(output.get(), 1) == packet
            await asyncio.gather(*relay.retiring)
            assert not producer.closed
            assert slow not in channel.viewers

            async def consume_burst():
                for _ in range(40):
                    assert await output.get() == packet
                    await asyncio.sleep(0)

            consumer = asyncio.create_task(consume_burst())
            # Buffered receives can all complete without yielding to the sender.
            for _ in range(40):
                producer.incoming.put_nowait({"type": "websocket.receive", "bytes": packet})
            await asyncio.wait_for(consumer, 2)
            assert healthy in channel.viewers
        finally:
            await producer.incoming.put({"type": "websocket.disconnect"})
            await asyncio.wait_for(task, 1)

    asyncio.run(run())


@pytest.mark.parametrize(
    "packet", [audio(channels=3), audio(timestamp=float("nan"))], ids=["channels", "timestamp"]
)
def test_invalid_audio_disconnects_producer_and_viewer(tmp_path, packet):
    client, sid, headers = setup_client(tmp_path)
    with (
        client,
        client.websocket_connect(f"/worker/live/{sid}?worker=mac", headers=headers) as producer,
        client.websocket_connect(f"/api/sessions/{sid}/live", headers=ORIGIN) as viewer,
    ):
        assert viewer.receive_json() == {"controller": True}
        producer.receive_json()
        producer.send_bytes(packet)
        for _ in range(3):
            message = viewer.receive()
            if message["type"] == "websocket.close":
                break
            assert "bytes" not in message
            assert "controller" in json.loads(message["text"])
        else:
            raise AssertionError("Malformed audio did not close the preview")
