"""Exercise the harness with the real Slack SDK against a local provider boundary."""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

from slack_sdk import WebClient

from mobile_dev import slack_api


def test_sdk_reads_and_writes_use_the_provider_protocol(tmp_path):
    calls = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def reply(self, result):
            body = json.dumps(result).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            path = urlsplit(self.path).path
            content = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            calls.append((self.command, path, content, self.headers["Authorization"]))
            if path == "/api/auth.test":
                self.reply({"ok": True, "team_id": "T123", "user_id": "U999"})
            elif path == "/api/agents.sessions.setStatus":
                self.reply({"ok": True, "agent_status": json.loads(content)["status"]})
            elif path == "/api/conversations.replies":
                assert self.headers["Content-Type"].startswith("application/x-www-form-urlencoded")
                args = parse_qs(content.decode())
                self.reply({"ok": True, "messages": [{"ts": args["ts"][0], "text": "Task"}]})
            elif path == "/api/files.info":
                assert self.headers["Content-Type"].startswith("application/x-www-form-urlencoded")
                args = parse_qs(content.decode())
                self.reply({"ok": True, "file": {"id": args["file"][0]}})
            else:
                self.send_error(405)

    token = tmp_path / "token"
    token.write_text("xoxb-local-provider-boundary")
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            web = WebClient(base_url=f"http://127.0.0.1:{server.server_port}/api/")
            client = slack_api.Client(
                SimpleNamespace(token_path=token, team="T123", bot="U999"), web=web
            )
            assert client.call("conversations.replies", channel="C123", ts="1.000001")[
                "messages"
            ] == [{"ts": "1.000001", "text": "Task"}]
            assert client.call("files.info", file="F123")["file"] == {"id": "F123"}
            assert (
                client.call(
                    "agents.sessions.setStatus",
                    channel_id="C123",
                    thread_ts="1.000001",
                    status="processing",
                )["agent_status"]
                == "processing"
            )
        finally:
            server.shutdown()
            thread.join()
    assert [(verb, path) for verb, path, _, _ in calls] == [
        ("POST", "/api/auth.test"),
        ("POST", "/api/conversations.replies"),
        ("POST", "/api/files.info"),
        ("POST", "/api/agents.sessions.setStatus"),
    ]
    assert all(auth == "Bearer xoxb-local-provider-boundary" for _, _, _, auth in calls)
    assert parse_qs(calls[1][2].decode()) == {"channel": ["C123"], "ts": ["1.000001"]}
    assert parse_qs(calls[2][2].decode()) == {"file": ["F123"]}
