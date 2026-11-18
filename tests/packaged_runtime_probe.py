"""Run packaged-image HTTP checks inside its isolated container network namespace."""

import hashlib
import hmac
import http.client
import json
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from slack_sdk import WebClient

from mobile_dev import slack_api, slack_replies, store


def main():
    assert os.getuid() == 10001
    secret = "packaged-runtime-synthetic-signing-secret"
    ui = "packaged-runtime-synthetic-dashboard-token"

    def request(path, body=None, headers=None):
        connection = http.client.HTTPConnection("127.0.0.1", 8765, timeout=2)
        try:
            connection.request("GET" if body is None else "POST", path, body, headers or {})
            response = connection.getresponse()
            return response.status, response.read()
        finally:
            connection.close()

    def signed(body, content_type="application/json"):
        now = str(int(time.time()))
        signature = hmac.new(
            secret.encode(), b"v0:" + now.encode() + b":" + body, hashlib.sha256
        ).hexdigest()
        return {
            "Content-Type": content_type,
            "X-Slack-Request-Timestamp": now,
            "X-Slack-Signature": "v0=" + signature,
        }

    deadline = time.monotonic() + 25
    while True:
        try:
            if request("/health")[0] == 200:
                break
        except OSError:
            pass
        if time.monotonic() > deadline:
            raise RuntimeError("Packaged API did not start")
        time.sleep(0.1)
    db = store.Store()
    if sys.argv[1] == "first":
        assert request("/api/state")[0] == 401
        headers = {"Authorization": "Bearer " + ui, "Content-Type": "application/json"}
        submission = json.dumps(
            {
                "source": "image-check",
                "prompt": "Synthetic dashboard submission",
                "request_key": "image-check",
            }
        ).encode()
        assert request("/api/requests", submission, headers)[0] == 403
        for name, value in (
            ("slack-signing-secret", secret),
            ("bot-token", "xoxb-synthetic-token"),
        ):
            path = Path("/data") / name
            path.write_text(value)
            path.chmod(0o600)
        payload = {
            "type": "event_callback",
            "team_id": "T123",
            "api_app_id": "A123",
            "event_id": "EvPackage",
            "event": {
                "type": "app_mention",
                "user": "U123",
                "channel": "C123",
                "ts": "1793521000.000001",
                "text": "<@U999> Synthetic packaged runtime task",
            },
        }
        body = json.dumps(payload).encode()
        assert request("/integrations/slack/events", body, signed(body))[0] == 200
        assert request("/integrations/slack/events", body, signed(body))[0] == 200
        assert len(db.snapshot()["jobs"]) == 1
        calls = []

        class SlackStub(BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                payload = {} if self.path.endswith("auth.test") else json.loads(body)
                assert self.headers["Authorization"] == "Bearer xoxb-synthetic-token"
                calls.append((self.path, payload))
                result = (
                    {"ok": True, "team_id": "T123", "user_id": "U999"}
                    if self.path.endswith("auth.test")
                    else {"ok": True, "channel": "C123", "ts": "1793521000.000099"}
                )
                body = json.dumps(result).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_args):
                pass

        config = slack_replies.Config(
            Path("/data/bot-token"),
            "T123",
            "A123",
            "U999",
            "https://browser.example",
        )
        slack_server = ThreadingHTTPServer(("127.0.0.1", 0), SlackStub)
        thread = threading.Thread(target=slack_server.serve_forever, daemon=True)
        thread.start()
        try:
            web = WebClient(base_url=f"http://127.0.0.1:{slack_server.server_port}/", timeout=3)
            sdk = slack_api.Client(config, web=web)
            assert slack_replies.Delivery(db, config, sdk).step(db.snapshot()["jobs"][0]["session"])
        finally:
            slack_server.shutdown()
            slack_server.server_close()
            thread.join()
        assert calls, slack_replies.status(db)
        assert any(b["type"] == "context" for b in calls[-1][1]["blocks"])
        interaction = {
            "type": "event_callback",
            "team_id": "T123",
            "api_app_id": "A123",
            "event_id": "EvNativeStop",
            "event": {
                "type": "agent_session_stopped",
                "channel": "C123",
                "thread_ts": "1793521000.000001",
                "user": "U123",
                "event_ts": "1793521001.000001",
            },
        }
        Path("/data/interaction.json").write_text(json.dumps(interaction))
    body = Path("/data/interaction.json").read_bytes()
    result = request("/integrations/slack/events", body, signed(body))
    assert result[0] == 200 and json.loads(result[1]) == {"ok": True}, result
    snapshot = db.snapshot()
    assert len(snapshot["jobs"]) == 1 and snapshot["jobs"][0]["state"] == "cancelled"
    assert sum(e["message"] == "Cancellation requested" for e in snapshot["events"]) == 1
    print(
        json.dumps(
            {
                "uid": os.getuid(),
                "stage": sys.argv[1],
                "state": "cancelled",
            }
        )
    )


if __name__ == "__main__":
    main()
