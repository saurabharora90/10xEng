"""Live activity stays bounded, lease-fenced, and excludes raw tool payloads."""

import asyncio
import json

import httpx
from app_support import FENCE, create_app
from fastapi.testclient import TestClient
from job_support import start_job

from mobile_dev import activity

WORKER = "w" * 30


def test_activity_streams_commentary_and_tool_progress_without_inputs_or_results():
    async def run():
        batches = []

        async def request(_method, _path, **options):
            batches.append(options["json"])
            raise httpx.ConnectError("offline")

        stream = activity.Activity(request, {"id": "a" * 32, "lease": "test-lease"}, "mac")
        stream.feed(
            json.dumps(
                {
                    "type": "assistant",
                    "message": {
                        "content": [
                            {"type": "text", "text": "Building sk-ant-secret"},
                            {
                                "type": "tool_use",
                                "name": "Bash",
                                "input": {"command": "private command"},
                            },
                            {
                                "type": "tool_use",
                                "name": "StructuredOutput",
                                "input": {"response": "Final answer", "summary": "Answer"},
                            },
                        ]
                    },
                }
            )
        )
        stream.feed(
            json.dumps(
                {
                    "type": "user",
                    "message": {
                        "content": [
                            {"type": "tool_result", "content": "private output"},
                        ]
                    },
                }
            )
        )
        for malformed in ("bad json", "[]", '{"type":"assistant","message":null}'):
            stream.feed(malformed)
        stream.feed(json.dumps({"type": "tool_progress", "elapsed_time_seconds": 60}))
        await stream.close()  # Delivery failure must not fail the job.
        assert batches[0]["messages"] == [
            "Building [REDACTED]",
            "Running Bash",
            "Tool still running (60 seconds)",
        ]
        assert stream.task.done()

    asyncio.run(run())


def test_activity_endpoint_fences_jobs_and_retains_only_recent_activity():
    with TestClient(create_app("t" * 30)) as client:
        db = client.app.state.store
        job = db.submit("Task", "owner", "thread", "Task", "agent", "activity")
        claim = start_job(db, "mac", "test")
        assert claim is not None
        body = {"worker": "mac", "lease": claim["lease"], "messages": ["Compiling app"]}
        headers = {"Authorization": "Bearer " + WORKER, **FENCE}
        path = f"/worker/jobs/{job['id']}/events"
        assert client.post(path, json=body).status_code == 401
        assert client.post(path, json=body | {"lease": "wrong"}, headers=headers).status_code == 409
        with db.connect() as connection:
            for index in range(510):
                db.add_event(connection, job["session"], f"[activity] step {index}", job["id"])
        assert client.post(path, json=body, headers=headers).status_code == 200
        with db.connect() as connection:
            events = connection.execute(
                "SELECT * FROM events WHERE job=%s ORDER BY id", (job["id"],)
            ).fetchall()
        activity_events = [e for e in events if e["message"].startswith("[activity] ")]
        assert len(activity_events) == 500
        assert activity_events[-1]["message"] == "[activity] Compiling app"
        assert any(e["message"] == "Request queued" for e in events)
        db.finish(job["id"], "mac", claim["lease"], "succeeded", "Done")
        assert client.post(path, json=body, headers=headers).status_code == 409
