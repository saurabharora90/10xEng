"""Agent publishing preserves unrelated work and fences credentials and proof by lease."""

import asyncio
import concurrent.futures
import hashlib
import json
import shutil
import subprocess
import threading
from pathlib import Path

import device_test_support
import github_sdk_support
import httpx
import pytest
from app_support import FENCE, create_app
from fastapi.testclient import TestClient
from job_support import start_job
from test_worker import make_worker

from mobile_dev import (
    failures,
    github_app,
    github_repository,
    github_sessions,
    job_results,
    recordings,
    store,
)

WORKER = ""


def test_slow_recording_upload_rejects_busy_admission_without_queueing_other_macs(monkeypatch):
    entered, release = threading.Event(), threading.Event()

    class Provider:
        public_url = "https://mobile.example"

        def upload(self, filename, proof):
            entered.set()
            assert release.wait(5)
            return self.public_url + "/recordings/" + proof["id"]

        def attach_proof(self, session, asset, **assignment):
            return 42, "https://github.com/example/mobile-app/pull/42"

    monkeypatch.setattr(github_app.GitHubApp, "from_env", lambda db, sdk: Provider())
    monkeypatch.setattr(recordings, "from_env", lambda: Provider())
    app = create_app("a" * 30, workers=("mac-a", "mac-b"))
    db = app.state.store
    video = b"\x00\x00\x00\x20ftypisom" + b"video" * 20
    uploads = []
    with TestClient(app) as client, concurrent.futures.ThreadPoolExecutor() as pool:
        for name in ("mac-a", "mac-b"):
            job = db.submit("Task", "owner", name, "test", "agent", name)
            claimed = start_job(db, name, "test")
            with db.connect() as connection:
                github_sessions.associate(
                    connection,
                    job["session"],
                    db.repository_config.repository,
                    db.repository_config.branch(job["session"]),
                    42 if name == "mac-a" else 43,
                )
            headers = {
                **FENCE,
                "Authorization": "Bearer " + device_test_support.token(name),
                "x-mobile-dev-worker": name,
                "x-mobile-dev-lease": claimed["lease"],
            }
            endpoint = f"/worker/jobs/{job['id']}/proofs"
            proof = client.post(
                endpoint,
                headers=headers,
                json={
                    "worker": name,
                    "lease": claimed["lease"],
                    "proof_job": job["id"],
                    "name": "after.mp4",
                    "sha256": hashlib.sha256(video).hexdigest(),
                    "size": len(video),
                },
            )
            proof.raise_for_status()
            uploads.append((endpoint + "/" + proof.json()["id"], headers))
        first = pool.submit(client.put, uploads[0][0], headers=uploads[0][1], content=video)
        try:
            assert entered.wait(3)
            busy = pool.submit(client.put, uploads[1][0], headers=uploads[1][1], content=video)
            response = busy.result(timeout=2)
            assert response.status_code == 503 and response.headers["Retry-After"] == "3"
            assert not first.done()
        finally:
            release.set()
        first.result(timeout=3).raise_for_status()


def test_worker_reencodes_instead_of_reusing_old_speed_cache(tmp_path):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg and ffprobe required")

    async def run():
        instance = make_worker(tmp_path)
        source = tmp_path / "capture.mp4"
        subprocess.run(
            [
                "ffmpeg",
                "-nostdin",
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                "color=size=64x64:duration=2",
                "-c:v",
                "libx264",
                str(source),
            ],
            check=True,
        )
        sha = hashlib.sha256(source.read_bytes()).hexdigest()
        old = source.parent / ".prepared" / ("v1-" + sha) / source.name
        old.parent.mkdir(parents=True)
        old.write_bytes(b"previous 1.5x encoding")
        try:
            result = await instance.results(instance.job).prepare_proof(source, sha)
            assert result != old and old.read_bytes() == b"previous 1.5x encoding"
            duration = float(
                subprocess.check_output(
                    [
                        "ffprobe",
                        "-v",
                        "error",
                        "-show_entries",
                        "format=duration",
                        "-of",
                        "csv=p=0",
                        str(result),
                    ]
                )
            )
            assert 0.9 <= duration <= 1.2
        finally:
            await instance.client.aclose()
            instance.lock.close()

    asyncio.run(run())


def test_agent_credentials_and_proof_use_current_job_and_live_lease(monkeypatch):
    uploaded, scopes = [], []
    url = "https://github.com/user-attachments/assets/1234-abcd"
    comment = "https://github.com/example/mobile-app/pull/42#issuecomment-1"

    class GitHub:
        public_url = "https://mobile.example"

        def attach_proof(self, session, asset, **assignment):
            assert asset == self.public_url + "/recordings/session/" + session
            return 42, comment

        def agent_token(self):
            scopes.append("agent")
            return github_repository.ReadToken("ghs_test", "expiry", "example/mobile-app")

        def upload(self, filename, proof):
            uploaded.append(proof["name"])
            return url

    monkeypatch.setattr(github_app.GitHubApp, "from_env", lambda db, sdk: GitHub())
    monkeypatch.setattr(recordings, "from_env", lambda: GitHub())
    app = create_app("a" * 30)
    db = app.state.store
    job = db.submit("Feature", "owner", "thread", "Fix export", "agent", "agent")
    with db.connect() as connection:
        github_sessions.associate(
            connection,
            job["session"],
            db.repository_config.repository,
            db.repository_config.branch(job["session"]),
            42,
        )
    claim = start_job(db, "mac", "test")
    endpoint = f"/worker/jobs/{job['id']}"
    auth = {"Authorization": "Bearer " + WORKER, **FENCE}
    lease = {"worker": "mac", "lease": claim["lease"]}
    video = b"\x00\x00\x00\x20ftypisom" + b"video" * 20
    body = lease | dict(
        proof_job=job["id"],
        name="after.mp4",
        sha256=hashlib.sha256(video).hexdigest(),
        size=len(video),
    )
    with TestClient(app) as client:
        assert client.post(endpoint + "/github-token", json=lease).status_code == 401
        assert (
            client.post(
                endpoint + "/github-token",
                json=lease | {"worker": "other"},
                headers=auth | {"Authorization": "Bearer " + device_test_support.token("other")},
            ).status_code
            == 409
        )
        result = client.post(endpoint + "/github-token", json=lease, headers=auth)
        assert result.status_code == 200
        assert scopes == ["agent"]
        assert client.post(endpoint + "/github-token", json=lease, headers=auth).status_code == 200
        assert (
            client.post(
                endpoint + "/proofs", json=body | {"proof_job": "c" * 32}, headers=auth
            ).status_code
            == 409
        )
        proof = client.post(endpoint + "/proofs", json=body, headers=auth).json()
        path = endpoint + "/proofs/" + proof["id"]
        headers = auth | {"x-mobile-dev-worker": "mac", "x-mobile-dev-lease": claim["lease"]}
        result = client.put(path, content=video, headers=headers)
        assert result.json()["state"] == "attached"
        assert uploaded == ["after.mp4"]
        # Retrying an uploaded asset must not upload the bytes again.
        assert client.put(path, content=b"", headers=headers).json()["state"] == "attached"
        assert len(uploaded) == 1
        state = client.get("/api/state", headers={"Authorization": "Bearer " + "a" * 30}).json()
        assert "ghs_test" not in json.dumps(state)
        db.cancel(job["id"])
        assert client.post(endpoint + "/github-token", json=lease, headers=auth).status_code == 409
        db.finish(job["id"], "mac", claim["lease"], "cancelled", "Worker stopped")
        followup = db.submit("Feature", "owner", "thread", "Retry retained proof", "agent", "retry")
        next_claim = start_job(db, "mac", "test")
        next_lease = {"worker": "mac", "lease": next_claim["lease"]}
        next_endpoint = f"/worker/jobs/{followup['id']}/proofs"
        retry = client.post(next_endpoint, json=body | next_lease, headers=auth)
        assert retry.status_code == 200 and retry.json()["id"] == proof["id"]
        next_path = next_endpoint + "/" + proof["id"]
        next_headers = auth | {
            "x-mobile-dev-worker": "mac",
            "x-mobile-dev-lease": next_claim["lease"],
        }
        assert (
            client.put(next_path, content=b"", headers=next_headers).json()["state"] == "attached"
        )
        assert len(uploaded) == 1
        other = db.submit("Other", "owner", "other-thread", "Other task", "agent", "other")
        assert (
            client.post(
                next_endpoint, json=body | next_lease | {"proof_job": other["id"]}, headers=auth
            ).status_code
            == 409
        )

        with db.connect() as connection:
            connection.execute(
                "UPDATE github_sessions SET pr=43 WHERE session=%s", (job["session"],)
            )
        conflict = client.put(next_path, content=b"", headers=next_headers)
        assert conflict.status_code == 500
        assert conflict.headers["X-Mobile-Dev-Invariant"] == "failed"
        assert len(uploaded) == 1


def test_description_append_preserves_body_and_reconciles_lost_response():
    session = "a" * 32
    asset = "https://mobile.example/recordings/session/" + session
    reference = "https://github.com/example/mobile-app/pull/42"
    original = "## Fix\nExisting user-written description\n\n## Testing\nVerified."
    body, patches = original, []

    def respond(request):
        nonlocal body
        assert request.url.path == "/repos/example/mobile-app/pulls/42"
        if request.method == "PATCH":
            body = json.loads(request.content)["body"]
            patches.append(body)
            raise httpx.ReadTimeout("Lost reply after the update", request=request)
        return httpx.Response(
            200, json=github_sdk_support.pull_request("codex/mobile-dev/" + session, body=body)
        )

    repository = github_sdk_support.app(respond)
    repository.pull_request = lambda *_args, **_kwargs: dict(
        number=42, state="open", html_url=reference
    )
    with pytest.raises(github_repository.GitHubUnavailable):
        repository.attach_proof(session, asset, branch="codex/mobile-dev/" + session)
    assert repository.attach_proof(session, asset, branch="codex/mobile-dev/" + session) == (
        42,
        reference,
    )
    assert len(patches) == 1 and body.startswith(original + "\n\n")
    assert body.count("[View session](https://mobile.example/#session=" + session + ")") == 1
    assert f"[View recording]({asset})" in body
    with pytest.raises(github_repository.GitHubAppError, match="Invalid session recording URL"):
        repository.attach_proof(session, asset + "-different", branch="codex/mobile-dev/" + session)


def test_recording_link_is_idempotent_and_preserves_user_edits():
    session = "a" * 32
    url = "https://mobile.example/recordings/session/" + session
    original = "## Fix\nHandwritten PR description."
    body = original + "\n\n## Additional notes\nKeep these notes."
    patches = []

    def respond(request):
        nonlocal body
        if request.method == "PATCH":
            body = json.loads(request.content)["body"]
            patches.append(body)
        return httpx.Response(
            200, json=github_sdk_support.pull_request("codex/mobile-dev/" + session, body=body)
        )

    repository = github_sdk_support.app(respond)
    repository.pull_request = lambda *_, **_kwargs: dict(
        number=42, state="open", html_url="https://github.com/example/mobile-app/pull/42"
    )
    repository.attach_proof(session, url, branch="codex/mobile-dev/" + session)
    assert body.startswith(original)
    assert "## Additional notes\nKeep these notes." in body
    assert body.count("[View session](https://mobile.example/#session=" + session + ")") == 1
    assert body.count(f"[View recording]({url})") == 1
    repository.attach_proof(session, url, branch="codex/mobile-dev/" + session)
    assert len(patches) == 1  # A follow-up keeps the same stable link, with no duplicate section.
    body += "\n\nReviewer note after the link."
    repository.attach_proof(session, url, branch="codex/mobile-dev/" + session)
    assert body.endswith("Reviewer note after the link.") and len(patches) == 1
    body = body.replace(
        "[View session]",
        "[Old label]",
    )
    repository.attach_proof(session, url, branch="codex/mobile-dev/" + session)
    assert len(patches) == 2 and body.count("[View session](") == 1
    body += "\n<!-- mobile-dev-recording:" + session + ":start -->"
    with pytest.raises(failures.InvariantViolation, match="ambiguous"):
        repository.attach_proof(session, url, branch="codex/mobile-dev/" + session)


@pytest.mark.parametrize("legacy_recording", [False, True])
def test_session_link_without_video_and_recording_upgrade_preserve_description(legacy_recording):
    session = "a" * 32
    base = "https://mobile.example"
    recording = base + "/recordings/session/" + session
    original = "## User-authored description\nKeep this."
    body = original
    if legacy_recording:
        body += (
            f"\n\n<!-- mobile-dev-recording:{session}:start -->\n"
            f"[Watch recording]({recording})\n<!-- mobile-dev-recording:{session}:end -->"
        )
    patches = []

    def respond(request):
        nonlocal body
        if request.method == "PATCH":
            body = json.loads(request.content)["body"]
            patches.append(body)
        return httpx.Response(
            200, json=github_sdk_support.pull_request("codex/mobile-dev/" + session, body=body)
        )

    repository = github_sdk_support.app(respond)
    repository.pull_request = lambda *_, **_kwargs: dict(
        number=42, state="open", html_url="https://github.com/example/mobile-app/pull/42"
    )
    repository.attach_session(session, base, branch="codex/mobile-dev/" + session)
    assert body.startswith(original)
    assert "## Test this change" not in body
    assert "Follow task progress" not in body
    assert "Sign in with" not in body
    assert f"[View session]({base}/#session={session})" in body
    assert "[View recording]" not in body
    repository.attach_session(session, base, branch="codex/mobile-dev/" + session)
    assert len(patches) == 1
    repository.attach_proof(session, recording, branch="codex/mobile-dev/" + session)
    repository.attach_session(session, base, branch="codex/mobile-dev/" + session)
    assert body.count("[View session]") == 1
    assert body.count(f"[View recording]({recording})") == 1
    assert len(patches) == 2


@pytest.mark.parametrize("has_pr", [False, True])
def test_coordinator_collects_agent_pr_and_adds_session_link_without_recording(monkeypatch, has_pr):
    attached = []

    class GitHub:
        def pull_request(self, session, **assignment):
            return (
                dict(
                    number=42,
                    state="open",
                    html_url="https://github.com/example/mobile-app/pull/42",
                )
                if has_pr
                else {}
            )

        def attach_session(self, session, public_url, **assignment):
            attached.append((session, public_url))

    monkeypatch.setattr(github_app.GitHubApp, "from_env", lambda db, sdk: GitHub())
    monkeypatch.setenv("MOBILE_DEV_PUBLIC_URL", "https://mobile.example")
    app = create_app("a" * 30)
    db = app.state.store
    job = db.submit("Task", "owner", "thread", "Fix this", "agent", "first")
    claim = start_job(db, "mac", "test")
    path = f"/worker/jobs/{job['id']}/publish-check"
    auth = {"Authorization": "Bearer " + WORKER, **FENCE}
    lease = dict(worker="mac", lease=claim["lease"])
    with TestClient(app) as client:
        assert client.post(path, json=lease | {"lease": "wrong"}, headers=auth).status_code == 409
        assert not attached
        result = client.post(path, json=lease, headers=auth)
        assert result.status_code == 200
        assert bool(result.json()["pr"]) == has_pr
        assignment = github_sessions.assignment(db, job["session"], db.repository_config.repository)
        assert assignment["pr"] == (42 if has_pr else None)
        assert result.json()["proof_job"] == job["id"]
        assert attached == ([(job["session"], "https://mobile.example")] if has_pr else [])
        with db.connect() as connection:
            pr_url = connection.execute(
                "SELECT pr_url FROM session_lifecycle WHERE session=%s", (job["session"],)
            ).fetchone()["pr_url"]
        assert bool(pr_url) == has_pr


def test_agent_worker_waits_for_independent_confirmation_before_cleanup(tmp_path, monkeypatch):
    async def run():
        worker = make_worker(tmp_path)
        worker.args.worker = "mac"
        job = dict(id="b" * 32, session="a" * 32, lease="lease", kind="agent")
        worker.job = job
        path = worker.root / job["session"] / "proofs" / job["id"] / "after.mp4"
        path.parent.mkdir(parents=True)
        video = b"\x00\x00\x00\x20ftypisom" + b"video" * 20
        path.write_bytes(video)
        extra = path.with_name("T10_fonts_plate_scaffold.mp4")
        extra.write_bytes(b"individual clip; preserve locally")
        prepared = path.parent / ".prepared/after.mp4"
        prepared.parent.mkdir()
        encoded = b"compressed video" * 8
        prepared.write_bytes(encoded)
        proof = dict(
            id="proof",
            state="uploaded",
            url="https://github.com/user-attachments/assets/abcd",
            sha256=hashlib.sha256(encoded).hexdigest(),
            size=len(encoded),
        )
        confirm = False

        async def post(endpoint, body):
            assert endpoint.endswith("/proofs")
            return proof

        async def respond(request):
            assert await request.aread() == b""  # The existing uploaded URL is reused.
            return httpx.Response(
                200, json=proof | {"state": "attached" if confirm else "uploaded"}
            )

        async def prepare(path, _sha):
            assert path.read_bytes() == video
            return prepared

        monkeypatch.setattr(job_results.Results, "prepare_proof", staticmethod(prepare))
        worker.post = post
        await worker.client.aclose()
        worker.client = httpx.AsyncClient(
            base_url="http://test", transport=httpx.MockTransport(respond)
        )
        try:
            with pytest.raises(RuntimeError, match="not confirmed"):
                await worker.results(job).publish_proofs(job, job["id"])
            assert path.read_bytes() == video and prepared.read_bytes() == encoded
            confirm = True
            assert "Confirmed 1" in await worker.results(job).publish_proofs(job, job["id"])
            assert not path.exists() and not prepared.exists()
            assert extra.read_bytes() == b"individual clip; preserve locally"
        finally:
            await worker.client.aclose()
            worker.lock.close()

    asyncio.run(run())


def test_foreground_and_enrichment_serialize_recording_publication(tmp_path, monkeypatch):
    async def run():
        worker = make_worker(tmp_path)
        job = dict(id="b" * 32, session="a" * 32, lease="lease")
        background = worker.results(job, background=True)
        path = worker.root / job["session"] / "proofs" / job["id"] / "after.mp4"
        path.parent.mkdir(parents=True)
        path.write_bytes(b"recording")
        entered, release = asyncio.Event(), asyncio.Event()
        preparations = []

        async def prepare(source, _sha):
            preparations.append(source)
            entered.set()
            await release.wait()
            return source

        async def post(_endpoint, body):
            return dict(state="attached", sha256=body["sha256"], size=body["size"])

        monkeypatch.setattr(job_results.Results, "prepare_proof", staticmethod(prepare))
        worker.post = background.post = post
        try:
            first = asyncio.create_task(background.publish_proofs(dict(job), job["id"]))
            await entered.wait()
            second = asyncio.create_task(worker.results(job).publish_proofs(dict(job), job["id"]))
            await asyncio.sleep(0)
            assert not second.done() and preparations == [path]
            release.set()
            results = await asyncio.gather(first, second)
            assert "Confirmed 1" in results[0]
            assert "No local" in results[1]
            assert preparations == [path] and not path.exists()
        finally:
            await worker.client.aclose()
            worker.lock.close()

    asyncio.run(run())


def test_unrelated_recording_publication_does_not_wait_for_background_encoding(
    tmp_path, monkeypatch
):
    async def run():
        worker = make_worker(tmp_path)
        jobs = [dict(id=value * 32, session=value * 32, lease="lease") for value in ("a", "b")]
        paths = []
        for job in jobs:
            path = worker.root / job["session"] / "proofs" / job["id"] / "after.mp4"
            path.parent.mkdir(parents=True)
            path.write_bytes(b"recording")
            paths.append(path)
        entered, release = asyncio.Event(), asyncio.Event()

        async def prepare(source, _sha):
            if source == paths[0]:
                entered.set()
                await release.wait()
            return source

        async def post(_endpoint, body):
            return dict(state="attached", sha256=body["sha256"], size=body["size"])

        monkeypatch.setattr(job_results.Results, "prepare_proof", staticmethod(prepare))
        worker.post = post
        background = asyncio.create_task(
            worker.results(jobs[0], background=True).publish_proofs(jobs[0], jobs[0]["id"])
        )
        try:
            await asyncio.wait_for(entered.wait(), 2)
            result = await asyncio.wait_for(
                worker.results(jobs[1]).publish_proofs(jobs[1], jobs[1]["id"]), 2
            )
            assert "Confirmed 1" in result and not paths[1].exists()
            assert not background.done() and paths[0].exists()
            release.set()
            assert "Confirmed 1" in await asyncio.wait_for(background, 2)
        finally:
            release.set()
            if not background.done():
                background.cancel()
            await asyncio.gather(background, return_exceptions=True)
            await worker.client.aclose()
            worker.lock.close()

    asyncio.run(run())


def test_preview_retention_without_pr_preserves_a_previous_pr_link():
    app = create_app("a" * 30)
    db = app.state.store
    job = db.submit("Preview", "owner", "thread", "Investigate", "agent", "agent")
    with db.connect() as connection:
        github_sessions.associate(
            connection,
            job["session"],
            db.repository_config.repository,
            db.repository_config.branch(job["session"]),
            42,
        )
    claim = start_job(db, "mac", "test")
    path = f"/worker/jobs/{job['id']}/preview-build"
    auth = {"Authorization": "Bearer " + WORKER, **FENCE}
    lease = {"worker": "mac", "lease": claim["lease"]}
    build = dict(
        revision="a" * 40,
        bundle_id="example.app",
        runtime="ios",
        device_type="iphone",
        architecture="arm64",
        sha256="b" * 64,
        source_dirty=True,
        verification="not_verified",
    )
    with TestClient(app) as client:
        assert client.post(path, json=lease | {"build": build}, headers=auth).status_code == 200
        with db.connect() as connection:
            row = connection.execute(
                "SELECT * FROM session_lifecycle WHERE session=%s", (job["session"],)
            ).fetchone()
        assert json.loads(row["build"])["verification"] == "not_verified"
        assert json.loads(row["build"])["job_id"] == job["id"]
        assert row["pr_url"] == ""
        assert (
            client.post(
                path,
                json=lease | {"pr_url": "https://github.com/example/repo/pull/1"},
                headers=auth,
            ).status_code
            == 200
        )
        assert client.post(path, json=lease | {"build": build}, headers=auth).status_code == 200
        with db.connect() as connection:
            assert (
                connection.execute(
                    "SELECT pr_url FROM session_lifecycle WHERE session=%s", (job["session"],)
                )
                .fetchone()["pr_url"]
                .endswith("/1")
            )
        db.finish(job["id"], "mac", claim["lease"], "succeeded", "done")
        assert client.post(path, json=lease | {"build": build}, headers=auth).status_code == 200


@pytest.mark.parametrize("draft", [False, True])
def test_discovers_normal_gh_pr_without_editing_title_or_body(draft):
    session = "a" * 32
    requests = []

    def respond(request):
        requests.append(request)
        assert request.method == "GET"
        assert request.url.params["head"] == "example:codex/mobile-dev/" + session
        return httpx.Response(
            200,
            json=[
                dict(
                    number=42,
                    html_url="https://github.com/example/mobile-app/pull/42",
                    state="open",
                    draft=draft,
                    merged_at=None,
                    title="Ordinary gh title",
                    body="Ordinary gh description",
                    head={
                        "ref": "codex/mobile-dev/" + session,
                        "repo": {"full_name": "example/mobile-app"},
                    },
                    base={"ref": "main", "repo": {"full_name": "example/mobile-app"}},
                    user={"login": "10xEng[bot]"},
                )
            ],
        )

    repository = github_sdk_support.app(respond)
    assert repository.pull_request(session, branch="codex/mobile-dev/" + session)["number"] == 42
    assert len(requests) == 1


@pytest.mark.parametrize("proof", ["attached", "pending", "no_pr", "no_video"])
def test_collects_gh_result_without_changing_source_and_reports_proof_status(
    tmp_path, monkeypatch, proof
):
    async def run():
        instance = make_worker(tmp_path)
        sid = "a" * 32
        job = {"id": "b" * 32, "session": sid, "lease": "lease", "kind": "agent"}
        instance.job = job
        instance.save_metadata(sid, {})
        reports = []

        class Repository:
            def pull_request(self, session, **kwargs):
                assert session == sid and kwargs == {}
                return (
                    {}
                    if proof == "no_pr"
                    else {
                        "state": "open",
                        "html_url": "https://github.com/example/mobile-app/pull/42",
                    }
                )

        upload = job_results.Results.publish_proofs

        async def attach(job, proof_job):
            assert proof_job == job["id"]
            if proof == "no_video":
                (instance.root / sid / "proofs" / job["id"]).mkdir(parents=True)
                return await upload(instance.results(job), job, proof_job)
            if proof == "pending":
                raise RuntimeError("Upload unavailable")
            return "Confirmed 1 GitHub proof attachments"

        async def post(path, body):
            reports.append((path, body))
            assert path.endswith("/publish-check")
            return {"ok": True, "pr": Repository().pull_request(sid)}

        monkeypatch.setattr(job_results.Results, "publish_proofs", staticmethod(attach))
        instance.post = post
        before = await instance.command(["git", "rev-parse", "HEAD"], cwd=instance.repo)
        try:
            if proof == "pending":
                with pytest.raises(RuntimeError, match="Upload unavailable"):
                    await instance.results(job).collect_results(job)
                return
            result = await instance.results(job).collect_results(job)
            assert await instance.command(["git", "rev-parse", "HEAD"], cwd=instance.repo) == before
            if proof == "no_pr":
                assert len(reports) == 1 and "No open draft PR" in result
            else:
                assert "/pull/42" in result
                assert "pr_url" not in instance.read_metadata(sid)
                assert reports[0][0].endswith("/publish-check")
                assert ("attachment pending" in result) == (proof == "pending")
                if proof == "no_video":
                    assert "No local simulator recording available to attach" in result
        finally:
            await instance.client.aclose()
            instance.lock.close()

    asyncio.run(run())


def test_later_gh_draft_collects_earlier_retained_recording_with_original_identity(
    tmp_path, monkeypatch
):
    async def run():
        instance = make_worker(tmp_path)
        sid, first, later = "a" * 32, "b" * 32, "c" * 32
        instance.save_metadata(sid, {})
        video = instance.root / sid / "proofs" / first / "after.mp4"
        video.parent.mkdir(parents=True)
        video.write_bytes(b"earlier actual recording")
        sha = hashlib.sha256(video.read_bytes()).hexdigest()
        identity = "d" * 32
        asset = "https://github.com/user-attachments/assets/old-recording"
        pr = {}
        attached, registered = [], []

        async def post(path, body):
            if path.endswith("/publish-check"):
                return {"pr": pr.copy(), "proof_jobs": [first]}
            if path.endswith("/proofs"):
                registered.append(body)
                assert body["proof_job"] == first
                return dict(
                    id=identity, state="uploaded", sha256=sha, size=video.stat().st_size, url=asset
                )
            return {"ok": True}

        def respond(request):
            attached.append(request.url.path)
            return httpx.Response(
                200,
                json=dict(
                    id=identity, state="attached", sha256=sha, size=video.stat().st_size, url=asset
                ),
            )

        await instance.client.aclose()
        instance.client = httpx.AsyncClient(
            base_url="http://test",
            transport=httpx.MockTransport(respond),
        )

        async def prepare(path, _sha):
            return path

        monkeypatch.setattr(job_results.Results, "prepare_proof", staticmethod(prepare))
        instance.post = post
        try:
            instance.job = dict(id=first, session=sid, lease="lease", kind="agent")
            result = await instance.results(instance.job).collect_results(instance.job)
            assert "No open draft PR" in result and video.exists() and not registered
            pr.update(state="open", html_url="https://github.com/example/mobile-app/pull/42")
            instance.job = dict(id=later, session=sid, lease="lease", kind="agent")
            result = await instance.results(instance.job).collect_results(instance.job)
            assert first in result and "Confirmed 1" in result
            assert registered[0]["proof_job"] == first
            assert len(attached) == 1
            assert not video.exists()
        finally:
            await instance.client.aclose()
            instance.lock.close()

    asyncio.run(run())


def test_proof_retry_allows_earlier_terminal_agent_but_rejects_foreign_or_future_jobs():
    app = create_app("a" * 30)
    db = app.state.store
    first = db.submit("task", "owner", "thread", "first", "agent", "first")
    a = start_job(db, "mac", "test")
    db.finish(a["id"], "mac", a["lease"], "failed", "PR creation unavailable")
    later = db.submit("task", "owner", "thread", "create draft", "agent", "later", first["session"])
    b = start_job(db, "mac", "test")
    assert b["id"] == later["id"]
    db.finish(b["id"], "mac", b["lease"], "succeeded", "Draft open")
    retry = db.submit(
        "task", "owner", "thread", "attach videos", "publish", "retry", first["session"]
    )
    p = start_job(db, "mac", "test", ["publish"])
    assert p["id"] == retry["id"]
    proof = db.register_proof(p["id"], "mac", p["lease"], first["id"], "after.mp4", "f" * 64, 100)
    assert proof["job"] == first["id"]
    assert db.proof_for_publish(p["id"], "mac", p["lease"], proof["id"])["job"] == first["id"]
    future = db.submit("task", "owner", "thread", "future", "agent", "future", first["session"])
    foreign = db.submit("task", "owner", "other", "foreign", "agent", "foreign")
    for job in (future, foreign):
        with pytest.raises(store.Conflict, match="Proof must belong"):
            db.register_proof(p["id"], "mac", p["lease"], job["id"], "after.mp4", "e" * 64, 100)


@pytest.mark.parametrize("error_kind", ["permanent", "transient"])
def test_upload_retry_reuses_asset_and_confirms_attachment(monkeypatch, error_kind):
    uploaded = []
    attempts = []
    url = "https://github.com/user-attachments/assets/1234-abcd"

    class GitHub:
        public_url = "https://mobile.example"

        def upload(self, filename, proof):
            uploaded.append((filename, Path(filename).read_bytes()))
            return url

        def attach_proof(self, session, asset, **assignment):
            attempts.append(session)
            assert asset == self.public_url + "/recordings/session/" + session
            if len(attempts) == 1:
                raise (
                    github_repository.GitHubUnavailable
                    if error_kind == "transient"
                    else github_repository.GitHubAppError
                )("Attachment rejected")
            return 42, "https://github.com/example/mobile-app/pull/42#issuecomment-1"

    monkeypatch.setattr(github_app.GitHubApp, "from_env", lambda db, sdk: GitHub())
    monkeypatch.setattr(recordings, "from_env", lambda: GitHub())
    app = create_app("a" * 30)
    db = app.state.store
    agent = db.submit("Feature", "owner", "thread", "Fix export", "agent", "agent")
    active = start_job(db, "mac", "test")
    db.finish(active["id"], "mac", active["lease"], "succeeded", "Validated")
    publishing = db.submit("Feature", "owner", "thread", "Draft PR", "publish", "publish")
    with db.connect() as connection:
        github_sessions.associate(
            connection,
            agent["session"],
            db.repository_config.repository,
            db.repository_config.branch(agent["session"]),
            42,
        )
    claim = start_job(db, "mac", "test", ["publish"])
    # A later queued follow-up must not change which proof this publication owns.
    db.submit("Feature", "owner", "thread", "Next iteration", "agent", "later")
    video = b"\x00\x00\x00\x20ftypisom" + b"video" * 20
    body = {
        "worker": "mac",
        "lease": claim["lease"],
        "proof_job": agent["id"],
        "name": "after.mp4",
        "sha256": hashlib.sha256(video).hexdigest(),
        "size": len(video),
    }
    auth = {"Authorization": "Bearer " + WORKER, **FENCE}
    with TestClient(app) as client:
        endpoint = f"/worker/jobs/{publishing['id']}/proofs"
        assert client.post(endpoint, json=body).status_code == 401
        proof = client.post(endpoint, json=body, headers=auth).json()
        path = endpoint + "/" + proof["id"]
        headers = auth | {"x-mobile-dev-worker": "mac", "x-mobile-dev-lease": claim["lease"]}
        assert (
            client.put(
                path, content=video, headers=headers | {"x-mobile-dev-lease": "wrong"}
            ).status_code
            == 409
        )
        assert client.put(path, content=b"invalid", headers=headers).status_code == 400
        assert uploaded == []
        rejected = client.put(path, content=video, headers=headers)
        assert rejected.status_code == 502
        assert rejected.headers["X-Mobile-Dev-GitHub-Error"] == error_kind
        assert uploaded[0][1] == video
        assert not Path(uploaded[0][0]).exists()
        result = client.put(path, content=b"", headers=headers)
        assert result.status_code == 200
        assert result.json()["state"] == "attached"
        assert len(uploaded) == 1 and len(attempts) == 2
        assert client.put(path, content=b"", headers=headers).status_code == 200
        assert len(attempts) == 2
        db.cancel(publishing["id"])
        assert client.put(path, content=b"", headers=headers).status_code == 409


def test_agent_can_retry_terminal_session_proof_after_database_reconnect(database_url):
    db = store.Store(database_url=database_url)
    original = db.submit("Feature", "owner", "thread", "Fix export", "agent", "first")
    leased = start_job(db, "mac", "test")
    proof = db.register_proof(
        leased["id"], "mac", leased["lease"], original["id"], "after.mp4", "a" * 64, 100
    )
    db.proof_uploaded(proof["id"], "https://github.com/user-attachments/assets/abcd")
    db.finish(leased["id"], "mac", leased["lease"], "failed", "Attachment unavailable")
    db = store.Store(database_url=database_url)
    followup = db.submit("Feature", "owner", "thread", "Retry upload", "agent", "second")
    leased = start_job(db, "mac", "test")
    retried = db.register_proof(
        followup["id"], "mac", leased["lease"], original["id"], "after.mp4", "a" * 64, 100
    )
    assert retried["id"] == proof["id"] and retried["state"] == "uploaded"
    assert (
        db.proof_for_publish(followup["id"], "mac", leased["lease"], proof["id"])["url"]
        == "https://github.com/user-attachments/assets/abcd"
    )
    foreign = db.submit("Other", "owner", "different", "Other", "agent", "foreign")
    with pytest.raises(store.Conflict):
        db.register_proof(
            followup["id"], "mac", leased["lease"], foreign["id"], "after.mp4", "a" * 64, 100
        )


@pytest.mark.parametrize("failure", ["connection", "server", "permanent"])
def test_proof_attachment_preserves_github_retry_classification(failure):
    session = "a" * 32
    reference = "https://github.com/example/mobile-app/pull/42"

    def transport(request):
        if failure == "connection":
            raise httpx.ConnectError("Disconnected", request=request)
        return httpx.Response({"server": 503, "rate_limit": 429, "permanent": 403}[failure])

    repository = github_sdk_support.app(transport)
    repository.pull_request = lambda *_args, **_kwargs: {
        "number": 42,
        "state": "open",
        "html_url": reference,
    }
    with pytest.raises(github_repository.GitHubAppError) as caught:
        repository.attach_proof(
            session,
            "https://mobile.example/recordings/session/" + session,
            branch="codex/mobile-dev/" + session,
        )
    assert isinstance(caught.value, github_repository.GitHubUnavailable) == (failure != "permanent")
