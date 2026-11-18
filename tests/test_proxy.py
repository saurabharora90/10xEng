"""HTTPS origin and cookie boundaries survive the opt-in trusted tunnel proxy."""

import pytest
from app_support import FENCE, create_app
from app_support import start_job as claim_job
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

WORKER = ""


def test_https_proxy_cookie_csrf_and_websocket_origins():
    ui, worker = "u" * 30, WORKER
    app = ProxyHeadersMiddleware(create_app(ui), trusted_hosts="*")
    origin = "https://mobile-dev.trycloudflare.com"
    forwarded = {"X-Forwarded-Proto": "https"}
    with TestClient(app, base_url=origin, headers=forwarded) as client:
        response = client.post("/login", json={"token": ui})
        assert response.status_code == 200
        assert "Secure" in response.headers["set-cookie"]
        body = {
            "title": "Proxy",
            "owner": "A",
            "source": "proxy",
            "prompt": "check",
            "request_key": "proxy",
        }
        assert (
            client.post(
                "/api/requests", json=body, headers={"Origin": "https://evil.test"}
            ).status_code
            == 403
        )
        created = client.post("/api/requests", json=body, headers={"Origin": origin})
        assert created.status_code == 200
        session = created.json()["session"]
        claim_job(
            client,
            json={"worker": "mac"},
            headers={"Authorization": f"Bearer {worker}", **FENCE},
        )
        cookies = f"mobile_dev={ui}"
        upstream = f"ws://mobile-dev.trycloudflare.com/api/sessions/{session}/live"
        with client.websocket_connect(
            f"ws://mobile-dev.trycloudflare.com/worker/live/{session}?worker=mac",
            headers={**forwarded, "Authorization": f"Bearer {worker}", **FENCE},
        ) as producer:
            with client.websocket_connect(
                upstream,
                headers={**forwarded, "Origin": origin, "Cookie": cookies},
            ) as viewer:
                assert viewer.receive_json() == {"controller": True}
                assert producer.receive_json()["kind"] == "keyframe"
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect(
                upstream,
                headers={**forwarded, "Origin": "https://evil.test", "Cookie": cookies},
            ):
                pass
