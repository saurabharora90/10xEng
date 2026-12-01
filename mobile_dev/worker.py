"""Mac-local executor using outbound HTTPS job delivery, control and preview."""

import argparse
import asyncio
import collections.abc
import contextlib
import datetime
import fcntl
import functools
import hashlib
import json
import logging
import math
import os
import re
import shutil
import signal
import socket
import sys
import tempfile
import time
import uuid
import weakref
from pathlib import Path

import httpx

from mobile_dev import (
    activity,
    agent_instructions,
    agent_response,
    build_info,
    capabilities,
    dependency_cache,
    execution_journal,
    failures,
    github_repository,
    http_status,
    job_google,
    job_logs,
    job_results,
    operations,
    preview_build,
    private_files,
    render_admission,
    repository_config,
    repository_setup,
    skills,
    slack_context,
    stop_check,
    storage,
    worker_credentials,
    workflow,
)
from mobile_dev.execution import Aborted, CommandTimeout
from mobile_dev.git_access import validate_server

LOGGER = logging.getLogger(__name__)
POLL_SECONDS = 2
RETRY_SECONDS = 3


class Worker:
    def __init__(self, args):
        self.args = args
        self.repository_config = repository_config.load()
        self.root = Path(args.state).resolve()
        self.repository_environment = repository_setup.environment(
            json.loads(os.environ.get("MOBILE_DEV_REPOSITORY_ENVIRONMENT", "{}")), self.root
        )
        self.repository_inputs = repository_setup.files(
            json.loads(os.environ.get("MOBILE_DEV_REPOSITORY_SETUP", "[]"))
        )
        self.root.mkdir(parents=True, exist_ok=True)
        self.repo = Path(args.repo).resolve()
        self.credentials = worker_credentials.from_env()
        self.client = httpx.AsyncClient(
            base_url=validate_server(args.server),
            auth=self.credentials,
            headers={"X-Mobile-Dev-Worker": args.worker},
            timeout=20,
            trust_env=False,
        )
        self.lock = None
        self.job = None
        self.activity = None
        self.pending_finish = None
        self.executions = execution_journal.Journal(self.root)
        self.completion_file = self.root / "completion" / "pending.json"
        self.stop = asyncio.Event()
        self.shutdown = asyncio.Event()
        self.enrichment_wakeup = asyncio.Event()
        self.simulator_lock = asyncio.Lock()
        self.storage_lock = asyncio.Lock()
        self.proof_locks = weakref.WeakValueDictionary()
        self.admission_policy = None
        self.instance = None
        self.instance_deadline = 0.0
        self.run_id = uuid.uuid4().hex
        self.cloud_config = self.root / "gcloud"
        self.cloud_config.mkdir(mode=0o700, exist_ok=True)
        cloud_info = self.cloud_config.stat()
        if (
            self.cloud_config.is_symlink()
            or cloud_info.st_uid != os.getuid()
            or cloud_info.st_mode & 0o077
        ):
            raise RuntimeError("Worker Cloud SDK directory must be owned and private")
        self.npm_configs = []
        for name in ("npm-user-config", "npm-global-config"):
            path = self.root / name
            if path.is_symlink():
                raise RuntimeError("Worker npm config cannot be a symlink")
            path.touch(mode=0o600, exist_ok=True)
            info = path.stat()
            if info.st_uid != os.getuid() or info.st_mode & 0o077 or info.st_size:
                raise RuntimeError("Worker npm config must be owned, private, and empty")
            self.npm_configs.append(path)
        self.previews = {}
        self.next_session_cleanup = 0.0
        self.preview_ready = set()
        self.max_active_sessions = getattr(args, "max_active_sessions", 1)
        if type(self.max_active_sessions) is not int or not 1 <= self.max_active_sessions <= 8:
            raise ValueError("Active session capacity must be an integer from 1 to 8")
        self.storage_policy = storage.Policy(
            **{key: getattr(args, key, default) for key, default in storage.DEFAULTS.items()}
        )
        self.capability_labels = []
        self.storage_status = None
        self.storage_checked = 0.0
        self.stop_reason = ""
        self.fatal_error: BaseException | None = None
        self.operation_records = collections.deque(maxlen=256)

    def log(self, event, *, session=None, **fields):
        # Operational reporting must never change execution or cancellation.
        with contextlib.suppress(Exception):
            self.record_operation(event, session=session, **fields)

    def record_operation(self, event, *, session=None, job=None, **fields):
        if job is None:
            job = self.job if self.job and session in (None, self.job.get("session")) else {}
        record = operations.emit(
            "worker",
            event,
            worker=self.args.worker,
            session=session or job.get("session"),
            job=job.get("id"),
            **fields,
        )
        self.operation_records.append(
            {
                key: value
                for key, value in record.items()
                if key not in ("timestamp", "component", "worker")
            }
        )

    async def forward_operations(self):
        """Best-effort telemetry; never block claims or retry an ambiguous batch."""
        while True:
            await asyncio.sleep(POLL_SECONDS)
            records = [
                self.operation_records.popleft()
                for _ in range(min(32, len(self.operation_records)))
            ]
            if not records:
                continue
            try:
                response = await asyncio.wait_for(
                    self.client.put(
                        "/worker/operations",
                        params={"worker": self.args.worker},
                        json={"records": records},
                    ),
                    timeout=2,
                )
                self.check_invariant(response)
                response.raise_for_status()
            except (httpx.HTTPError, TimeoutError):
                # The original records remain in local stdout. Do not recursively
                # log delivery failures or retry a possibly accepted batch.
                pass

    async def post(self, path, body):
        return await self.request("POST", path, json=body)

    def invariant_failed(self):
        self.stop_reason = "Coordinator invariant failed; inspect its diagnostics before retrying"
        self.fatal_error = failures.InvariantViolation(self.stop_reason)
        self.log("coordinator_invariant_failed", severity="ERROR")
        self.stop.set()
        self.shutdown.set()
        return self.fatal_error

    def check_invariant(self, response):
        if response.headers.get("X-Mobile-Dev-Invariant") == "failed":
            raise self.invariant_failed()

    async def request(self, method, path, *, client=None, **options):
        self.check_instance_deadline()
        response = await (client or self.client).request(method, path, **options)
        self.check_invariant(response)
        self.check_instance_deadline()
        if self.instance is not None and response.headers.get("X-Mobile-Dev-Fence-Lost") == "1":
            self.lose_instance()
        if response.headers.get("X-Mobile-Dev-GitHub-Error") == "permanent":
            raise github_repository.GitHubAppError("GitHub operation permanently rejected")
        response.raise_for_status()
        try:
            return response.json()
        except ValueError:
            raise self.invariant_failed() from None

    def check_instance_deadline(self):
        if self.instance is not None and time.monotonic() >= self.instance_deadline:
            raise httpx.ConnectError("Worker ownership renewal pending")

    def lose_instance(self):
        # Fence coordinator writes and new work, but let the current agent finish.
        # Only an explicit cancellation sets the active job's stop event.
        if not self.shutdown.is_set():
            self.log("worker_instance_lost", severity="WARNING")
        if self.job is None:
            self.stop.set()
        self.shutdown.set()

    async def acquire_instance(self, installation):
        deadline = time.monotonic() + 65
        while True:
            started = time.monotonic()
            response = await self.client.post(
                "/worker/instance/acquire",
                json={"worker": self.args.worker, "installation": installation, "run": self.run_id},
            )
            self.check_invariant(response)
            if (
                response.status_code == 409
                and response.json().get("detail") == "worker_instance_busy"
                and time.monotonic() < deadline
            ):
                await asyncio.sleep(0.5)
                continue
            if response.status_code == 409:
                self.log(
                    "worker_instance_rejected",
                    severity="WARNING",
                    outcome=response.json().get("detail", "rejected"),
                )
            response.raise_for_status()
            lease = response.json()
            if (
                lease.get("run") != self.run_id
                or type(lease.get("epoch")) is not int
                or not 1 <= lease["epoch"] < 10**18
                or type(lease.get("ttl")) is not int
                or not 5 <= lease["ttl"] <= 60
            ):
                raise RuntimeError("Invalid worker instance lease")
            self.instance = lease
            self.instance_deadline = started + lease["ttl"] - 2
            self.client.headers.update(self.instance_headers())
            return

    def instance_headers(self):
        return (
            {"X-Mobile-Dev-Run": self.run_id, "X-Mobile-Dev-Epoch": str(self.instance["epoch"])}
            if self.instance is not None
            else {}
        )

    async def renew_instance(self):
        lease = self.instance
        assert lease is not None
        while not self.shutdown.is_set():
            started = time.monotonic()
            try:
                # Renewal can restore an expired lease only if this exact run/epoch
                # still owns it. A different owner or explicit release is terminal.
                response = await self.client.post(
                    "/worker/instance/renew",
                    json={"worker": self.args.worker},
                    timeout=15,
                )
                self.check_invariant(response)
                if response.status_code in (401, 403, 409):
                    self.lose_instance()
                    return
                if 300 <= response.status_code < 500 and not http_status.retryable(
                    response.status_code
                ):
                    raise failures.InvariantViolation("Coordinator rejected worker renewal")
                response.raise_for_status()
                if response.json() != {"ttl": lease["ttl"]}:
                    raise failures.InvariantViolation("Invalid worker renewal response")
                self.instance_deadline = started + lease["ttl"] - 2
            except ValueError:
                raise failures.InvariantViolation("Invalid worker renewal response") from None
            except (httpx.HTTPError, TimeoutError):
                pass
            await asyncio.sleep(RETRY_SECONDS)

    async def stop_instance(self, renewal):
        if renewal is not None:
            renewal.cancel()
            await asyncio.gather(renewal, return_exceptions=True)
        if self.instance is not None:
            with contextlib.suppress(httpx.HTTPError, TimeoutError):
                await asyncio.wait_for(
                    self.client.post("/worker/instance/release", json={"worker": self.args.worker}),
                    3,
                )
            self.instance = None

    def metadata(self, session):
        return self.root / session / "session.json"

    def read_metadata(self, session):
        path = self.metadata(session)
        return json.loads(path.read_text()) if path.exists() else {}

    def save_metadata(self, session, data):
        path = self.metadata(session)
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_suffix(".tmp")
        temp.write_text(json.dumps(data, indent=2))
        temp.replace(path)

    async def command(
        self,
        argv,
        cwd=None,
        timeout: float | None = 120,
        stdin=None,
        on_line=None,
        env=None,
        redact=(),
        job_bound=True,
        extra_fds=(),
        shutdown_cleanup=False,
        job=None,
    ) -> str:
        """Run under a watchdog holding the worker lock until descendants stop."""
        stop_event = (
            asyncio.Event() if shutdown_cleanup else (self.stop if job_bound else self.shutdown)
        )
        if not shutdown_cleanup:
            self.check_instance_deadline()
            if stop_event.is_set() or self.shutdown.is_set():
                raise Aborted("Execution stopped")
        assert self.lock is not None
        job = self.job if job is None else job
        activity = self.activity if job_bound else None
        # Sanitize once, before logs, progress, callbacks and exception output.
        # Callers need explicit redaction only for secrets outside the child env.
        secrets: set[str] = set(redact)
        secrets.update(
            value
            for key, value in (env or {}).items()
            if key.endswith(("_TOKEN", "_API_KEY", "_PASSWORD", "_SECRET", "_JOB_LEASE"))
        )
        if job:
            secrets.add(job.get("lease", ""))
        # stdout is consumed by line, so protect literal multiline values too.
        secrets.update(line for value in tuple(secrets) if value for line in value.splitlines())
        redactions = sorted(filter(None, secrets), key=len, reverse=True)
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "mobile_dev.supervisor",
            str(os.getpid()),
            json.dumps([str(v) for v in argv]),
            cwd=cwd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            pass_fds=(self.lock.fileno(), *extra_fds),
            env={
                **{
                    key: value
                    for key, value in os.environ.items()
                    if key
                    in (
                        "PATH",
                        "HOME",
                        "USER",
                        "LOGNAME",
                        "SHELL",
                        "TMPDIR",
                        "TMP",
                        "TEMP",
                        "LANG",
                        "LC_ALL",
                        "LC_CTYPE",
                        "TERM",
                        "DEVELOPER_DIR",
                        "SDKROOT",
                        "UV_CACHE_DIR",
                        "UV_PYTHON_INSTALL_DIR",
                        "CLOUDSDK_PYTHON",
                        "XCODEBUILDMCP_AXE_PATH",
                    )
                },
                **self.repository_environment,
                **(env or {}),
                "PYTHONPATH": str(Path(__file__).parent.parent),
                "CLOUDSDK_CONFIG": (env or {}).get("CLOUDSDK_CONFIG", str(self.cloud_config)),
                "CLOUDSDK_CORE_DISABLE_USAGE_REPORTING": "true",
                "npm_config_userconfig": str(self.npm_configs[0]),
                "npm_config_globalconfig": str(self.npm_configs[1]),
                "npm_config_cache": os.environ.get(
                    "npm_config_cache", str(self.root / "npm-cache")
                ),
            },
            # A structured result can include JSON-escaped Unicode in the full answer.
            limit=16 * 1024 * 1024,
        )
        assert process.stdin is not None and process.stdout is not None
        output = []

        async def feed():
            assert process.stdin is not None
            try:
                process.stdin.write((stdin or "").encode())
                await process.stdin.drain()
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                process.stdin.close()

        async def read():
            assert process.stdout is not None
            async for line in process.stdout:
                text = line.decode(errors="replace")
                for secret in sorted(set(redactions) | set(redact), key=len, reverse=True):
                    if not secret:
                        continue
                    text = text.replace(secret, "[REDACTED]")
                output.append(text)
                if job:
                    log_path = self.root / job["session"] / f"{job['id']}.log"
                    try:
                        job_logs.append(log_path, text)
                    except (OSError, RuntimeError, ValueError):
                        self.log("job_log_write_failed", job=job, severity="WARNING")
                if len(output) > 2000:
                    del output[:1000]
                if activity is not None:
                    activity.feed(text)
                if on_line:
                    on_line(text)
            return await process.wait()

        async def communicate():
            feeder = asyncio.create_task(feed())
            try:
                result = await read()
                await feeder
                return result
            finally:
                feeder.cancel()
                await asyncio.gather(feeder, return_exceptions=True)

        reader = asyncio.create_task(communicate())
        stopper = asyncio.create_task(stop_event.wait())
        try:
            done, _ = await asyncio.wait(
                [reader, stopper], timeout=timeout, return_when=asyncio.FIRST_COMPLETED
            )
            if reader not in done:
                if stop_event.is_set():
                    raise Aborted("Cancelled")
                raise CommandTimeout("Command timed out")
            code = reader.result()
            result = "".join(output)
            if code:
                raise RuntimeError(f"Command failed ({code}): {result[-10000:]}")
            return result
        finally:
            if process.returncode is None:
                process.terminate()
            await process.wait()
            reader.cancel()
            stopper.cancel()
            await asyncio.gather(reader, stopper, return_exceptions=True)

    async def sync_source(self):
        await self.command(
            [
                sys.executable,
                "-m",
                "mobile_dev.git_access",
                "--repo",
                self.repo,
                "--server",
                self.args.server,
            ],
            timeout=960,
            env={
                **worker_credentials.environment(),
                "MOBILE_DEV_WORKER_NAME": self.args.worker,
            },
        )

    async def verify_repository(self, source=None, *, job_bound=True):
        try:
            origin = (
                await self.command(
                    ["git", "-C", self.repo, "config", "--local", "--get", "remote.origin.url"],
                    job_bound=job_bound,
                )
            ).strip()
            common = []
            if source is not None:
                for path in (self.repo, source):
                    value = await self.command(
                        [
                            "git",
                            "-C",
                            path,
                            "rev-parse",
                            "--path-format=absolute",
                            "--git-common-dir",
                        ],
                        job_bound=job_bound,
                    )
                    common.append(Path(value.strip()).resolve())
        except (Aborted, CommandTimeout):
            raise
        except RuntimeError:
            raise failures.InvariantViolation(
                "Git repository identity cannot be verified"
            ) from None
        if origin != self.repository_config.remote or common and common[0] != common[1]:
            raise failures.InvariantViolation(
                "Git repository conflicts with its assigned repository"
            )

    async def prepare(self, session):
        directory = self.root / session
        directory.mkdir(mode=0o700, exist_ok=True)
        worktree = directory / "source"
        assigned = self.job if self.job and self.job["session"] == session else None
        expected_branch = None
        if assigned is not None:
            if assigned.get("repository") != self.repository_config.repository:
                raise failures.InvariantViolation(
                    "Job repository conflicts with worker configuration"
                )
            try:
                expected_branch = repository_config.validate_branch(assigned.get("branch"))
            except ValueError:
                raise failures.InvariantViolation("Job has no valid branch assignment") from None
        await self.verify_repository(worktree if worktree.exists() else None)
        if not worktree.exists():
            if getattr(self.args, "bootstrap", False):
                await self.sync_source()
            await self.command(
                [
                    "git",
                    "-C",
                    self.repo,
                    "worktree",
                    "add",
                    "-b",
                    expected_branch or self.repository_config.branch(session),
                    worktree,
                    self.args.ref,
                ],
                timeout=180,
            )
            metadata = self.read_metadata(session)
            metadata["base_commit"] = (
                await self.command(["git", "rev-parse", "HEAD"], cwd=worktree)
            ).strip()
            self.save_metadata(session, metadata)
        else:
            actual = await self.command(["git", "-C", worktree, "rev-parse", "--show-toplevel"])
            if Path(actual.strip()).resolve() != worktree:
                raise RuntimeError("Session source is not the expected worktree")
            metadata = self.read_metadata(session)
            if not metadata.get("base_commit"):
                # Preparation can stop after worktree creation but before metadata is saved.
                reference = (
                    await self.command(["git", "-C", self.repo, "rev-parse", self.args.ref])
                ).strip()
                metadata["base_commit"] = (
                    await self.command(["git", "merge-base", "HEAD", reference], cwd=worktree)
                ).strip()
                self.save_metadata(session, metadata)
        branch = (
            await self.command(["git", "symbolic-ref", "--short", "HEAD"], cwd=worktree)
        ).strip()
        repository_config.validate_branch(branch)
        metadata = self.read_metadata(session)
        if (expected_branch is not None and expected_branch != branch) or (
            metadata.get("branch") and metadata["branch"] != branch
        ):
            raise failures.InvariantViolation("Worktree branch conflicts with its saved assignment")
        metadata["branch"] = branch
        self.save_metadata(session, metadata)
        return worktree

    async def prepare_repository(self, source):
        if not self.repository_inputs:
            return
        for name in self.repository_inputs:
            path = source / name
            if not path.is_file() or any(
                (source / Path(*Path(name).parts[:index])).is_symlink()
                for index in range(1, len(Path(name).parts) + 1)
            ):
                raise RuntimeError(f"Invalid repository preparation input: {name}")
        helper = source / self.repository_inputs[0]
        if not os.access(helper, os.X_OK):
            raise RuntimeError("The first repository setup input must be executable")
        with repository_setup.artifact_environment(
            {
                **worker_credentials.environment(),
                "PATH": os.environ.get("PATH", os.defpath),
                "MOBILE_DEV_WORKER_NAME": self.args.worker,
                "MOBILE_DEV_COORDINATOR_URL": self.args.server,
            }
        ) as environment:
            await self.command([helper], cwd=source, env=environment, timeout=600)

    async def heartbeat(self, job):
        while True:
            try:
                body = {"worker": self.args.worker, "lease": job["lease"]}
                try:
                    reply = await self.post(f"/worker/jobs/{job['id']}/heartbeat", body)
                except (httpx.HTTPError, Aborted):
                    # Cancellation remains readable after a job/process lease expires.
                    # This endpoint grants no execution or publishing authority.
                    response = await self.client.post(
                        f"/worker/jobs/{job['id']}/stop-request", json=body
                    )
                    self.check_invariant(response)
                    response.raise_for_status()
                    reply = response.json()
                if not isinstance(reply, dict) or type(reply.get("cancel")) is not bool:
                    raise ValueError("Invalid heartbeat response")
                if reply["cancel"]:
                    self.stop_reason = "Cancellation requested"
                    self.stop.set()
                    self.log("job_stop_requested", severity="WARNING")
                    return
            except failures.InvariantViolation:
                self.log("coordinator_invariant_failed", severity="ERROR")
                self.stop_reason = "Coordinator invariant failed; recovery required"
                self.stop.set()
                self.shutdown.set()
                raise
            except ValueError:
                raise self.invariant_failed() from None
            except (httpx.HTTPError, TimeoutError, Aborted) as error:
                # A broken control/telemetry path must not kill local work or
                # permanently stop polling for an explicit user cancellation.
                self.log(
                    "job_heartbeat_failed", severity="WARNING", error_type=type(error).__name__
                )
            await asyncio.sleep(RETRY_SECONDS)

    async def diagnostic(self, worktree, session):
        await asyncio.sleep(self.args.diagnostic_delay)
        if self.stop.is_set():
            raise Aborted("Cancelled")
        marker = worktree / "MOBILE_DEV_PROBE.txt"
        marker.write_text(marker.read_text() + "resumed\n" if marker.exists() else "created\n")
        status = await self.command(["git", "status", "--short"], cwd=worktree)
        return f"Worktree: {worktree}\nProbe: {marker.read_text()}\n{status}"

    async def agent(self, worktree, session, prompt) -> agent_response.AgentResponse:
        assert self.job is not None
        library = skills.discover(
            self.args.skills_directory,
            getattr(self.args, "build_and_audit_skill", None),
            required_skills=self.args.required_skill,
        )
        credential = await self.post(
            f"/worker/jobs/{self.job['id']}/agent-token",
            {"worker": self.args.worker, "lease": self.job["lease"]},
        )
        token = credential.get("token", "")
        if not re.fullmatch(r"sk-ant-oat01-[A-Za-z0-9_-]+", token):
            raise RuntimeError("Coordinator returned an invalid Claude OAuth credential")
        metadata = self.read_metadata(session)
        config = self.root / session / "claude"
        config.mkdir(mode=0o700, exist_ok=True)
        command = [
            "claude",
            "-p",
            "--verbose",
            "--output-format",
            "stream-json",
            "--json-schema",
            json.dumps(agent_response.AgentResponse.model_json_schema()),
            "--permission-mode",
            "auto",
            "--permission-prompts",
            "none",
            "--setting-sources",
            "user",
            "--strict-mcp-config",
            "--mcp-config",
            '{"mcpServers":{}}',
        ]
        device = metadata.get("simulator")
        if metadata.get("claude_session"):
            command += ["--resume", metadata["claude_session"]]
        if self.args.model:
            command += ["--model", self.args.model]
        result = None

        def event(line):
            nonlocal result
            try:
                data = json.loads(line)
            except ValueError:
                return
            if not isinstance(data, dict):
                return
            if data.get("type") == "system" and data.get("subtype") == "init":
                missing = sorted(set(library) - set(data.get("skills", [])))
                if missing:
                    raise RuntimeError(
                        "Claude did not discover configured skills: " + ", ".join(missing)
                    )
                metadata["claude_session"] = data["session_id"]
                self.save_metadata(session, metadata)
            result = agent_response.update_result(result, data)

        if not device:
            raise RuntimeError("Agent job needs an assigned simulator before execution")
        skills.expose_all(config, library)
        proofs = self.root / session / "proofs" / self.job["id"]
        proofs.mkdir(mode=0o700, parents=True, exist_ok=True)
        if self.job.get("request_key", "").startswith("slack:"):
            response = await self.client.post(
                f"/worker/jobs/{self.job['id']}/slack-inputs",
                json={"worker": self.args.worker, "lease": self.job["lease"]},
                timeout=300,
            )
            self.check_invariant(response)
            if response.status_code == 422:
                # This endpoint returns curated input errors, never raw provider responses.
                raise RuntimeError(response.json()["error"])
            response.raise_for_status()
            prompt += slack_context.materialize(
                response.json(), self.root / session / "inputs" / self.job["id"]
            )
        with tempfile.TemporaryDirectory(prefix="job-", dir=self.root / session) as context:
            redactions = []
            async with (
                self.github_auth(Path(context) / "gh", session, redactions=redactions),
                job_google.credentials(self, Path(context) / "gcloud", redactions) as google_env,
            ):
                async with self.dependency_downloads(worktree) as (directory, descriptor):
                    instruction = agent_instructions.assignment(
                        worktree,
                        device,
                        proofs / "after.mp4",
                        directory,
                    ) + workflow.prompt(self.job, prompt)
                    instruction += (
                        "\nGoogle Cloud reads: gcloud is authenticated with a short-lived token for "
                        "Cloud Logging and Cloud Storage reads. Use it on demand for relevant logs "
                        "and linked screenshots. For storage.cloud.google.com URLs, use the matching "
                        "gs://bucket/object with gcloud storage cp, then inspect the local image. "
                        "Supply the relevant project and a bounded time range for log queries. "
                        "Do not log in, change authentication, print tokens, or perform cloud writes.\n"
                        if google_env
                        else "\nGoogle Cloud read credentials are unavailable for this turn. "
                        "Report any required private logs or screenshots you could not access.\n"
                    )
                    instruction = stop_check.install(
                        config,
                        Path(context),
                        instruction,
                        credential.get("stop_check_instructions"),
                        token=token,
                    )
                    await self.command(
                        command,
                        cwd=worktree,
                        stdin=instruction,
                        timeout=getattr(self.args, "job_timeout", 0) or None,
                        on_line=event,
                        env={
                            **google_env,
                            **self.xcode_environment(self.job),
                            "DISABLE_AUTOUPDATER": "1",
                            "CLAUDE_CODE_OAUTH_TOKEN": token,
                            "CLAUDE_CONFIG_DIR": str(config),
                            "MOBILE_DEV_JOB_LEASE": "",
                            "ANTHROPIC_API_KEY": "",
                            "GH_REPO": self.repository_config.repository,
                            "GH_PROMPT_DISABLED": "1",
                            "GIT_TERMINAL_PROMPT": "0",
                            "GH_CONFIG_DIR": str(Path(context) / "gh"),
                            "GIT_CONFIG_COUNT": "2",
                            "GIT_CONFIG_KEY_0": "credential.helper",
                            "GIT_CONFIG_VALUE_0": "",
                            "GIT_CONFIG_KEY_1": "credential.https://github.com.helper",
                            "GIT_CONFIG_VALUE_1": "!gh auth git-credential",
                            "GIT_AUTHOR_NAME": self.repository_config.commit_name,
                            "GIT_AUTHOR_EMAIL": self.repository_config.commit_email,
                            "GIT_COMMITTER_NAME": self.repository_config.commit_name,
                            "GIT_COMMITTER_EMAIL": self.repository_config.commit_email,
                        },
                        extra_fds=(descriptor,),
                        redact=redactions,
                    )
        if result is None or result.get("is_error"):
            raise RuntimeError(
                "Claude did not return a successful result; inspect the Mac's local execution log"
            )
        return agent_response.parse(result)

    @contextlib.asynccontextmanager
    async def github_auth(self, directory, session, *, redactions=None):
        """Keep standard gh/Git authentication current for the duration of a job."""
        tokens = []
        job = self.job
        assert job is not None

        async def renew():
            github = await self.post(
                f"/worker/jobs/{job['id']}/github-token",
                {"worker": self.args.worker, "lease": job["lease"]},
            )
            if not isinstance(github, dict):
                raise self.invariant_failed()
            token = github.get("token", "")
            if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9._~+/-]+={0,2}", token):
                raise self.invariant_failed()
            tokens.append(token)
            if redactions is not None:
                redactions.append(token)
            if github.get("repository") != self.repository_config.repository or github.get(
                "branch"
            ) != self.read_metadata(session).get("branch"):
                raise self.invariant_failed()
            try:
                expires = datetime.datetime.fromisoformat(
                    github["expires_at"].replace("Z", "+00:00")
                )
                if expires.tzinfo is None or expires.timestamp() < time.time() + 60:
                    raise ValueError()
            except (KeyError, ValueError, TypeError, AttributeError):
                raise self.invariant_failed() from None
            private_files.save_private(
                directory / "hosts.yml",
                "github.com:\n    git_protocol: https\n    oauth_token: " + token,
                replace=True,
            )
            return expires.timestamp()

        async def refresh(expires):
            while True:
                await asyncio.sleep(max(1, expires - time.time() - 300))
                try:
                    expires = await renew()
                except failures.InvariantViolation:
                    raise
                except (httpx.HTTPError, TimeoutError, github_repository.GitHubAppError) as error:
                    if (
                        isinstance(error, httpx.HTTPStatusError)
                        and error.response.status_code < 500
                        and not http_status.retryable(error.response.status_code)
                        and error.response.headers.get("X-Mobile-Dev-Fence-Lost") != "1"
                    ):
                        raise self.invariant_failed() from None
                    self.log(
                        "github_credential_refresh_failed",
                        severity="WARNING",
                        error_type=type(error).__name__,
                    )
                    # Keep local work running; unavailable credentials may prevent
                    # GitHub operations but do not justify terminating the agent.
                    await asyncio.sleep(RETRY_SECONDS)

        refresher = None
        try:
            expires = await renew()
            refresher = asyncio.create_task(refresh(expires), name="github-credential-refresh")
            refresher.add_done_callback(self.job_control_finished)
            yield tokens
        finally:
            if refresher:
                refresher.cancel()
                await asyncio.gather(refresher, return_exceptions=True)
            for token in tokens:
                await self.revoke_github_token(token)

    async def revoke_github_token(self, token):
        try:
            await self.post(
                "/worker/github-token/revoke", {"worker": self.args.worker, "token": token}
            )
        except (httpx.HTTPError, github_repository.GitHubAppError):
            self.log("github_job_token_revocation_failed", severity="WARNING")

    async def ensure_simulator(self, session):
        while not self.stop.is_set():
            async with self.simulator_lock:
                if session in self.previews or len(self.previews) < self.max_active_sessions:
                    return await self._ensure_simulator(session)
            await asyncio.sleep(0.25)
        raise Aborted("Execution stopped")

    async def _ensure_simulator(self, session, *, job_bound=True):
        async def run(argv, **kwargs):
            return await self.command(argv, job_bound=job_bound, **kwargs)

        metadata = self.read_metadata(session)
        if not metadata.get("simulator"):
            device = await run(
                [
                    "xcrun",
                    "simctl",
                    "create",
                    f"MobileDev-{session[:8]}",
                    self.args.device_type,
                    self.args.runtime,
                ]
            )
            metadata["simulator"] = device.strip()
            self.save_metadata(session, metadata)
        device = metadata["simulator"]
        # A previous run may already have booted the session's device.
        devices = json.loads(await run(["xcrun", "simctl", "list", "devices", "--json"]))
        booted = any(
            d["udid"] == device and d["state"] == "Booted"
            for group in devices["devices"].values()
            for d in group
        )
        # Track ownership before any boot command can start the simulator. Closing
        # or cancelling during bootstatus must still let preview cleanup find it.
        self.previews[session] = device
        if not booted:
            self.preview_ready.discard(session)
            await run(["xcrun", "simctl", "boot", device])
        await run(["xcrun", "simctl", "bootstatus", device, "-b"], timeout=180)
        self.preview_ready.add(session)
        return device

    @contextlib.asynccontextmanager
    async def dependency_downloads(self, source):
        """Hold a shared download cache through the agent and its supervised children."""
        toolchain = await self.command(["xcodebuild", "-version"], cwd=source)
        sdk = await self.command(
            ["xcrun", "--sdk", "iphonesimulator", "--show-sdk-version"], cwd=source
        )
        if not toolchain.strip() or not sdk.strip():
            raise RuntimeError("Cannot identify the Xcode toolchain and simulator SDK for caching")
        key = await asyncio.to_thread(
            dependency_cache.cache_key, source, toolchain, sdk, self.repository_environment
        )
        async with dependency_cache.acquire(
            self.root / "dependency-cache", key, self.stop
        ) as cache:
            yield cache

    def results(self, job, *, completion_file=None, client=None, background=False):
        async def post(path, body):
            if client is None:
                return await self.post(path, body)
            return await self.request("POST", path, client=client, json=body)

        return job_results.Results(
            root=self.root,
            worker=self.args.worker,
            completion_file=completion_file or self.completion_file,
            client=client or self.client,
            post=post,
            command=functools.partial(self.command, job=job, job_bound=not background),
            check_invariant=self.check_invariant,
            invariant_failed=self.invariant_failed,
            proof_locks=self.proof_locks,
            log=functools.partial(self.log, job=job),
        )

    async def publish(self, source, job):
        """Retry retained proof, appending its reference to the agent-authored PR body."""
        publication = await self.post(
            f"/worker/jobs/{job['id']}/publish-check",
            {"worker": self.args.worker, "lease": job["lease"]},
        )
        pr = publication["pr"]
        proofs = await self.results(job).publish_session_proofs(job, publication["proof_job"])
        return f"Draft PR {pr['state']}: {pr['html_url']}\n{proofs}"

    def xcode_environment(self, job):
        # One short, private socket keeps native CLI state independent of the agent's cwd.
        directory = Path("/tmp") / f"mobile-dev-xcode-{os.getuid()}"
        private_files.private_directory(directory)
        identity = hashlib.sha256(f"{self.root}:{job['id']}".encode()).hexdigest()[:24]
        return {"XCODEBUILDMCP_SOCKET": str(directory / f"{identity}.sock")}

    async def finalize_recording(self, source, job):
        """Capture is optional; this job's daemon must stop before admission reopens."""
        environment = self.xcode_environment(job)
        if not Path(environment["XCODEBUILDMCP_SOCKET"]).exists():
            return
        try:
            destination = self.root / job["session"] / "proofs" / job["id"] / "after.mp4"
            device = self.read_metadata(job["session"]).get("simulator")
            try:
                if device and not destination.exists():
                    destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                    await self.command(
                        [
                            "xcodebuildmcp",
                            "simulator",
                            "record-video",
                            "--simulator-id",
                            device,
                            "--stop",
                            "--output-file",
                            destination,
                        ],
                        cwd=source,
                        timeout=30,
                        job_bound=False,
                        env=environment,
                    )
            except (RuntimeError, OSError, Aborted, httpx.HTTPError):
                self.log("native_recording_finalize_failed", severity="WARNING")
        finally:
            try:
                await self.command(
                    ["xcodebuildmcp", "daemon", "stop"],
                    cwd=source,
                    timeout=15,
                    job_bound=False,
                    shutdown_cleanup=True,
                    env=environment,
                )
            except (RuntimeError, OSError, ValueError, Aborted, httpx.HTTPError) as error:
                failure = failures.InvariantViolation(
                    "Native daemon shutdown unconfirmed; execution evidence retained"
                )
                if self.fatal_error is None:
                    self.stop_reason = str(failure)
                    self.fatal_error = failure
                self.stop.set()
                self.shutdown.set()
                self.log(
                    "native_shutdown_unconfirmed", severity="ERROR", error_type=type(error).__name__
                )
                raise failure from error

    async def execute(self, job):
        self.check_instance_deadline()
        if self.shutdown.is_set():
            return
        self.job = job
        self.activity = activity.Activity(self.request, job, self.args.worker)
        self.activity.emit("Preparing repository and assigned simulator")
        started = time.monotonic()
        self.log("job_execution_started", kind=job["kind"])
        self.stop.clear()
        self.stop_reason = ""
        (self.root / job["session"]).mkdir(mode=0o700, exist_ok=True)
        heartbeat = asyncio.create_task(self.heartbeat(job), name="heartbeat")
        heartbeat.add_done_callback(self.job_control_finished)
        state, result = "failed", "Unexpected execution failure; recovery required"
        source = None
        try:
            source = await self.prepare(job["session"])
            if job["kind"] == "diagnostic":
                result = await self.diagnostic(source, job["session"])
            elif job["kind"] == "agent":
                await self.prepare_repository(source)
                await self.ensure_simulator(job["session"])
                self.activity.emit("Agent started")
                response = await self.agent(source, job["session"], job["prompt"])
                result = response.response
                job["completion_summary"] = response.summary
                job["summary_outcome"] = response.outcome
            elif job["kind"] == "publish":
                result = await self.publish(source, job)
            else:
                raise RuntimeError("Unsupported job kind")
            if self.stop.is_set():
                raise Aborted("Execution stopped")
        except Aborted as error:
            state, result = "cancelled", self.stop_reason or str(error)
        except asyncio.CancelledError:
            state = "cancelled"
            self.log(
                "job_execution_interrupted",
                severity="WARNING",
                outcome="shutdown",
                elapsed_ms=int((time.monotonic() - started) * 1000),
            )
            raise
        except failures.InvariantViolation:
            state, result = "failed", "Coordinator invariant failed; recovery required"
            raise
        except httpx.HTTPError:
            state, result = "failed", "Coordinator publishing request failed; retry to reconcile"
        except (
            RuntimeError,
            OSError,
            TimeoutError,
            ValueError,
            github_repository.GitHubAppError,
        ) as error:
            state, result = "failed", str(error)
        else:
            state = "succeeded"
        finally:
            # Save the agent's complete answer before network-dependent artifact work.
            try:
                self.save_completion(job, state, result, finalized=False)
            finally:
                heartbeat.cancel()
                await asyncio.gather(heartbeat, return_exceptions=True)
                if self.activity is not None:
                    await self.activity.close()
                    self.activity = None
        try:
            reported = False
            try:
                await self.finish_pending()
                reported = True
            except (httpx.HTTPError, github_repository.GitHubUnavailable, Aborted):
                pass
            self.log(
                "job_execution_finished",
                state=state,
                outcome="reported" if reported else "unconfirmed",
                severity="WARNING" if state != "succeeded" or not reported else "INFO",
                elapsed_ms=int((time.monotonic() - started) * 1000),
            )
        finally:
            self.job = None
            self.stop.clear()

    def save_completion(self, job, state, result, *, finalized):
        private_files.save_private(
            self.completion_file,
            json.dumps(
                {
                    "job": job,
                    "state": state,
                    "result": result,
                    "finalized": finalized,
                }
            ),
            replace=True,
        )
        self.pending_finish = (job, state, result)

    async def finish_pending(self):
        path = self.completion_file
        if not path.exists():
            return
        pending = json.loads(private_files.read_private(path))
        job = self.pending_finish[0] if self.pending_finish is not None else pending["job"]
        self.pending_finish = (job, pending["state"], pending["result"])
        reply = await self.post(
            f"/worker/jobs/{job['id']}/reconcile",
            {"worker": self.args.worker, "lease": job["lease"]},
        )
        state = reply["state"]
        if state not in ("succeeded", "failed", "cancelled"):
            state = "cancelled" if state == "cancelling" else pending["state"]
            await self.post(
                f"/worker/jobs/{job['id']}/finish",
                {
                    "worker": self.args.worker,
                    "lease": job["lease"],
                    "state": state,
                    "message": pending["result"],
                    "simulator_active": job["session"] in self.previews,
                    "enrichment_pending": job["kind"] == "agent"
                    and state != "cancelled"
                    and not pending["finalized"],
                    "summary": job.get("completion_summary", ""),
                    "summary_outcome": job.get("summary_outcome", ""),
                },
            )
        # Terminal execution is durable before any optional enrichment. Native
        # capture/snapshot operations finish before another turn can use the device.
        previous_job = self.job
        self.job = job
        try:
            source = self.root / job["session"] / "source"
            if job["kind"] == "agent" and source.exists() and not pending["finalized"]:
                await self.finalize_recording(source, job)
                if state != "cancelled":
                    try:
                        await self.save_preview(job["session"], source)
                    except (RuntimeError, OSError, ValueError, Aborted, httpx.HTTPError):
                        self.log("preview_retention_failed", severity="WARNING")
            if job["kind"] == "agent" and state != "cancelled" and not pending["finalized"]:
                directory = self.root / "enrichment"
                directory.mkdir(mode=0o700, exist_ok=True)
                target = directory / (job["id"] + ".json")
                if not target.exists():
                    private_files.save_private(
                        target, json.dumps(dict(pending, job=job, state=state, retry_at=0))
                    )
                    self.enrichment_wakeup.set()
        finally:
            self.job = previous_job
        try:
            job_logs.completed(self.root, job["session"], job["id"], state)
        except (OSError, RuntimeError):
            self.log("log_retention_marker_failed", severity="WARNING")
        self.executions.transition(job, "confirmed")
        path.unlink()
        self.executions.remove_confirmed(job["id"])
        self.pending_finish = None

    async def enrich_pending(self):
        """One background consumer; each result has independent durable retry state.

        Each attempt owns a job-scoped result publisher and HTTP client. It never
        operates the simulator or edits the worktree. The worker retains process
        ownership and instance renewal.
        """
        while not self.shutdown.is_set():
            # Clear before inspecting durable work: a producer that writes during
            # this pass leaves the event set and prevents an idle lost wake-up.
            self.enrichment_wakeup.clear()
            next_attempts = []
            for path in sorted((self.root / "enrichment").glob("*.json")):
                if self.shutdown.is_set():
                    return
                pending = json.loads(private_files.read_private(path))
                due = pending["retry_at"]
                if type(due) not in (int, float) or not math.isfinite(due) or due < 0:
                    raise failures.InvariantViolation("Invalid enrichment retry time")
                if due > time.time():
                    next_attempts.append(due)
                    continue
                job = pending["job"]
                client = httpx.AsyncClient(
                    base_url=self.client.base_url,
                    auth=self.credentials,
                    headers=dict(self.client.headers),
                    timeout=20,
                    trust_env=False,
                )
                context = self.results(job, completion_file=path, client=client, background=True)
                again_at = None
                try:
                    if not job.get("artifacts_collected"):
                        await context.collect_results(job)
                        job["artifacts_collected"] = True
                        private_files.save_private(path, json.dumps(pending), replace=True)
                    await context.post(
                        f"/worker/jobs/{job['id']}/enrich",
                        {
                            "worker": self.args.worker,
                            "lease": job["lease"],
                            "message": pending["result"],
                            "summary": job.get("completion_summary", ""),
                            "summary_outcome": job.get("summary_outcome", ""),
                        },
                    )
                    path.unlink()
                except failures.InvariantViolation:
                    context.log("coordinator_invariant_failed", severity="ERROR")
                    raise
                except httpx.HTTPStatusError as error:
                    try:
                        detail = error.response.json().get("detail", "")
                    except (ValueError, AttributeError):
                        detail = ""
                    if (
                        error.response.status_code == 409
                        and detail
                        in (
                            "Publishing requires an active, uncancelled session job",
                            "Only finished, uncancelled agent work can be enriched",
                        )
                        and error.response.headers.get("X-Mobile-Dev-Fence-Lost") != "1"
                    ):
                        # Closed/cancelled sessions cannot publish. Preserve local
                        # proof files; stop retrying this enrichment request.
                        path.unlink(missing_ok=True)
                    elif (
                        300 <= error.response.status_code < 500
                        and not http_status.retryable(error.response.status_code)
                        and error.response.headers.get("X-Mobile-Dev-Fence-Lost") != "1"
                    ):
                        raise failures.InvariantViolation(
                            "Coordinator rejected background enrichment"
                        ) from None
                    else:
                        hint = error.response.headers.get("Retry-After", "")
                        again_at = time.time() + (
                            int(hint) if re.fullmatch(r"[0-9]{1,8}", hint) else RETRY_SECONDS
                        )
                        context.log(
                            "enrichment_pending",
                            severity="WARNING",
                            error_type=type(error).__name__,
                        )
                except (
                    httpx.HTTPError,
                    OSError,
                    Aborted,
                    github_repository.GitHubAppError,
                ) as error:
                    again_at = (
                        error.retry_at
                        if isinstance(error, github_repository.GitHubRateLimited)
                        else time.time() + RETRY_SECONDS
                    )
                    context.log(
                        "enrichment_pending", severity="WARNING", error_type=type(error).__name__
                    )
                finally:
                    await context.client.aclose()
                if again_at is not None:
                    pending["retry_at"] = again_at
                    private_files.save_private(path, json.dumps(pending), replace=True)
                    next_attempts.append(again_at)
            if self.shutdown.is_set():
                return
            if next_attempts:
                try:
                    await asyncio.wait_for(
                        self.enrichment_wakeup.wait(), max(0, min(next_attempts) - time.time())
                    )
                except TimeoutError:
                    pass
            else:
                await self.enrichment_wakeup.wait()

    async def stream(self, session, device):
        bridge = Path(__file__).parent.parent / "native/stream.cjs"
        url = httpx.URL(self.args.server)
        url = url.copy_with(scheme="wss" if url.scheme == "https" else "ws")
        url = url.copy_with(
            path=f"/worker/live/{session}", query=f"worker={self.args.worker}".encode()
        )
        credential_headers = await asyncio.to_thread(self.credentials.headers)
        headers = credential_headers | self.instance_headers()
        await self.command(
            ["node", bridge, device],
            timeout=86400,
            env={
                "MOBILE_DEV_STREAM_URL": str(url),
                "MOBILE_DEV_STREAM_HEADERS": json.dumps(headers),
            },
            redact=tuple(value.removeprefix("Bearer ") for value in credential_headers.values()),
            job_bound=False,
        )

    async def live_preview(self):
        tasks = {}
        try:
            while True:
                selected = {
                    session: device
                    for session, device in self.previews.items()
                    if session in self.preview_ready and not self.shutdown.is_set()
                }
                for session, (device, task) in list(tasks.items()):
                    if selected.get(session) != device or task.done():
                        task.cancel()
                        results = await asyncio.gather(task, return_exceptions=True)
                        if results and isinstance(
                            results[0], (RuntimeError, OSError, httpx.HTTPError, Aborted)
                        ):
                            self.log(
                                "live_stream_reconnecting",
                                session=session,
                                severity="WARNING",
                                error_type=type(results[0]).__name__,
                            )
                        elif results and isinstance(results[0], Exception):
                            raise results[0]
                        tasks.pop(session)
                for session, device in selected.items():
                    if session not in tasks:
                        tasks[session] = (device, asyncio.create_task(self.stream(session, device)))
                await asyncio.sleep(1)
        finally:
            for _, task in tasks.values():
                task.cancel()
            await asyncio.gather(*(task for _, task in tasks.values()), return_exceptions=True)

    async def save_preview(self, session, source):
        job = self.job
        if job is None or job["session"] != session:
            raise RuntimeError("Active session job required")
        metadata = self.read_metadata(session)
        device = metadata.get("simulator")
        if not device:
            raise RuntimeError("No assigned simulator is available")
        listing = await self.command(["xcrun", "simctl", "listapps", device])
        apps = json.loads(
            await self.command(["plutil", "-convert", "json", "-o", "-", "-"], stdin=listing)
        )
        bundles = [key for key, value in apps.items() if value.get("ApplicationType") == "User"]
        if len(bundles) != 1:
            raise RuntimeError(f"Expected one installed user app; found {len(bundles)}")
        bundle = bundles[0]
        app = (
            await self.command(["xcrun", "simctl", "get_app_container", device, bundle, "app"])
        ).strip()
        revision = (await self.command(["git", "rev-parse", "HEAD"], cwd=source)).strip()
        dirty = await self.command(["git", "status", "--porcelain"], cwd=source)
        build = await asyncio.to_thread(
            preview_build.save,
            self.root,
            session,
            app,
            revision=revision,
            runtime=self.args.runtime,
            device_type=self.args.device_type,
            source_dirty=bool(dirty.strip()),
        )
        self.check_instance_deadline()
        if self.stop.is_set() or self.shutdown.is_set():
            raise Aborted("Execution stopped during preview retention")
        await self.post(
            f"/worker/jobs/{job['id']}/preview-build",
            {
                "worker": self.args.worker,
                "lease": job["lease"],
                "build": {k: v for k, v in build.items() if k != "path"},
                "pr_url": metadata.get("pr_url", ""),
            },
        )
        self.check_instance_deadline()
        if self.stop.is_set() or self.shutdown.is_set():
            raise Aborted("Execution stopped during preview retention")
        metadata["preview_build"] = build
        metadata["preview_job"] = job["id"]
        self.save_metadata(session, metadata)
        try:
            await asyncio.to_thread(preview_build.prune, self.root, session, build)
        except (OSError, ValueError) as error:
            self.log(
                "preview_cleanup_failed",
                session=session,
                severity="WARNING",
                error_type=type(error).__name__,
            )
        return json.dumps(
            {**build, "preview_url": self.args.server.rstrip("/") + "/preview/" + session}
        )

    async def restore_preview(self, session):
        metadata = self.read_metadata(session)
        build = metadata.get("preview_build")
        if not build:
            raise RuntimeError("No saved preview is available")
        app = await asyncio.to_thread(
            preview_build.load,
            self.root,
            session,
            build,
            runtime=self.args.runtime,
            device_type=self.args.device_type,
        )
        if self.storage_status is not None and not self.storage_status["ready"]:
            return False
        if (
            self.admission_policy is not None
            and await asyncio.to_thread(render_admission.check, self.admission_policy) != "ready"
        ):
            return False
        async with self.simulator_lock:
            if self.job and self.job["session"] == session:
                return False
            if session not in self.previews and len(self.previews) >= self.max_active_sessions:
                return False
            device = await self._ensure_simulator(session, job_bound=False)
            self.preview_ready.discard(session)
            await self.command(["xcrun", "simctl", "install", device, app], job_bound=False)
            await self.command(
                ["xcrun", "simctl", "launch", device, build["bundle_id"]], job_bound=False
            )
            self.preview_ready.add(session)
        return True

    async def stop_preview(self, session, *, protect_job=True):
        async with self.simulator_lock:
            if protect_job and self.job and self.job.get("session") == session:
                return False
            device = self.previews.get(session) or self.read_metadata(session).get("simulator")
            if device:
                await self.shutdown_device(device)
            async with self.storage_lock:
                if session in self.previews and (self.root / session).is_dir():
                    # Refresh retention before releasing the preview's storage protection.
                    os.utime(self.root / session, None)
                self.previews.pop(session, None)
                self.preview_ready.discard(session)
            return True

    async def expire_local_session(self, session, *, assignment):
        if (
            not re.fullmatch(r"[a-f0-9]{32}", session)
            or self.job
            and self.job["session"] == session
        ):
            raise RuntimeError("Session is active or invalid")
        if session in self.executions.protected_sessions():
            return False
        directory = self.root / session
        if directory.is_symlink() or directory.resolve().parent != self.root.resolve():
            raise RuntimeError("Unsafe session cleanup path")
        if any((directory / "proofs").glob("*/*.mp4")):
            return False
        source = directory / "source"
        if directory.exists():
            if (
                not assignment
                or assignment.get("id") != session
                or assignment.get("repository") != self.repository_config.repository
            ):
                raise failures.InvariantViolation("Cleanup has no matching repository assignment")
            try:
                branch = repository_config.validate_branch(assignment.get("branch"))
            except ValueError:
                raise failures.InvariantViolation("Cleanup has no valid assigned branch") from None
            saved_branch = self.read_metadata(session).get("branch")
            if saved_branch is not None and saved_branch != branch:
                raise failures.InvariantViolation(
                    "Cleanup branch conflicts with its saved assignment"
                )
            await self.verify_repository(source if source.exists() else None, job_bound=False)
            if source.exists():
                actual = (
                    await self.command(
                        ["git", "symbolic-ref", "--short", "HEAD"], cwd=source, job_bound=False
                    )
                ).strip()
                if actual != branch:
                    raise failures.InvariantViolation(
                        "Cleanup worktree conflicts with its assigned branch"
                    )
        if not await self.stop_preview(session):
            return False
        device = self.read_metadata(session).get("simulator")
        if device:
            devices = json.loads(
                await self.command(
                    ["xcrun", "simctl", "list", "devices", "--json"], job_bound=False
                )
            )
            if any(d["udid"] == device for group in devices["devices"].values() for d in group):
                await self.command(["xcrun", "simctl", "delete", device], job_bound=False)
        # External Xcode build products outlive git worktree removal. Clean them before
        # removing the source, and retry on failure before acknowledging session cleanup.
        async with self.storage_lock:
            await asyncio.to_thread(storage.remove_session_build_caches, source)
        if directory.exists():
            if source.exists():
                await self.command(
                    ["git", "worktree", "remove", "--force", source], cwd=self.repo, job_bound=False
                )
            references = await self.command(
                ["git", "for-each-ref", "--format=%(refname)", f"refs/heads/{branch}"],
                cwd=self.repo,
                job_bound=False,
            )
            if f"refs/heads/{branch}" in references.splitlines():
                await self.command(
                    ["git", "branch", "-D", "--", branch], cwd=self.repo, job_bound=False
                )
            await asyncio.to_thread(shutil.rmtree, directory)
        cached = self.root / "preview-builds" / session
        if cached.is_symlink():
            raise RuntimeError("Unsafe preview cleanup path")
        if cached.exists():
            await asyncio.to_thread(shutil.rmtree, cached)
        await self.post(
            "/worker/preview-state",
            {"worker": self.args.worker, "session": session, "state": "cleaned"},
        )
        return True

    async def preview(self):
        while True:
            try:
                maintenance = time.monotonic() >= self.next_session_cleanup
                protected = (
                    sorted(
                        {
                            p.parts[-4]
                            for p in self.root.glob("*/proofs/*/*.mp4")
                            if re.fullmatch(r"[a-f0-9]{32}", p.parts[-4])
                        }
                    )
                    if maintenance
                    else []
                )
                if maintenance:
                    protected.extend(self.executions.protected_sessions())
                    protected.extend(
                        json.loads(private_files.read_private(path))["job"]["session"]
                        for path in (self.root / "enrichment").glob("*.json")
                    )
                reply = await self.post(
                    "/worker/preview",
                    {
                        "worker": self.args.worker,
                        "maintenance": maintenance,
                        "protected_sessions": protected,
                    },
                )
                desired = set(reply.get("desired", []))
                active = self.job["session"] if self.job else None
                for session in set(self.previews) | set(reply.get("stopping", [])):
                    if session not in desired and session != active:
                        if not await self.stop_preview(session):
                            continue
                        await self.post(
                            "/worker/preview-state",
                            {"worker": self.args.worker, "session": session, "state": "idle"},
                        )
                for session in desired:
                    if session == active:
                        continue
                    if session not in self.preview_ready:
                        try:
                            if not await self.restore_preview(session):
                                continue
                            await self.post(
                                "/worker/preview-state",
                                {"worker": self.args.worker, "session": session, "state": "active"},
                            )
                        except (RuntimeError, ValueError, OSError, Aborted):
                            await self.stop_preview(session)
                            await self.post(
                                "/worker/preview-state",
                                {
                                    "worker": self.args.worker,
                                    "session": session,
                                    "state": "error",
                                    "error": "Saved preview unavailable or incompatible",
                                },
                            )
                for action in reply["actions"]:
                    if action["session"] in self.preview_ready:
                        try:
                            await self.input(action["session"], json.loads(action["payload"]))
                        except (RuntimeError, OSError, Aborted) as error:
                            self.log(
                                "simulator_input_failed",
                                session=action["session"],
                                severity="WARNING",
                                error_type=type(error).__name__,
                            )
                if maintenance:
                    self.next_session_cleanup = time.monotonic() + 86400
                    for assignment in reply.get("expired", []):
                        await self.expire_local_session(assignment["id"], assignment=assignment)
            except (httpx.HTTPError, RuntimeError, OSError, Aborted, ValueError):
                LOGGER.debug("Preview unavailable", exc_info=True)
            await asyncio.sleep(POLL_SECONDS)

    async def shutdown_device(self, device):
        devices = json.loads(
            await self.command(["xcrun", "simctl", "list", "devices", "--json"], job_bound=False)
        )
        states = {
            entry["udid"]: entry["state"]
            for group in devices["devices"].values()
            for entry in group
        }
        if device in states and states[device] != "Shutdown":
            await self.command(["xcrun", "simctl", "shutdown", device], job_bound=False)

    async def input(self, session, action):
        if action["kind"] == "restart":
            async with self.simulator_lock:
                device = self.previews.get(session)
                if (
                    device is None
                    or session not in self.preview_ready
                    or (self.job and self.job["session"] == session)
                ):
                    raise RuntimeError("Preview session is not available for restart")
                bundle = self.read_metadata(session).get("preview_build", {}).get("bundle_id", "")
                if not re.fullmatch(r"[A-Za-z0-9.-]{1,255}", bundle):
                    raise RuntimeError("Saved preview app identity is unavailable")
                await self.command(
                    ["xcrun", "simctl", "launch", "--terminate-running-process", device, bundle],
                    timeout=30,
                    job_bound=False,
                )
            return
        # Normalized browser coordinates map to simulator points, not retina pixels.
        device = self.previews.get(session)
        if device is None:
            raise RuntimeError("Preview session is not active")
        # Browser input targets pixel locations, while the agent CLI targets element refs.
        # Use the already provisioned AXe boundary for the browser's raw input events.
        command = [os.environ.get("XCODEBUILDMCP_AXE_PATH", "axe")]
        if action["kind"] in ("tap", "swipe"):
            width, height = self.args.screen_width, self.args.screen_height
            x = str(min(round(action["x"] * width), round(width) - 1))
            y = str(min(round(action["y"] * height), round(height) - 1))
        if action["kind"] == "tap":
            command += ["tap", "-x", x, "-y", y]
        elif action["kind"] == "swipe":
            x2 = str(min(round(action["x2"] * width), round(width) - 1))
            y2 = str(min(round(action["y2"] * height), round(height) - 1))
            command += [
                "swipe",
                "--start-x",
                x,
                "--start-y",
                y,
                "--end-x",
                x2,
                "--end-y",
                y2,
            ]
        elif action["kind"] == "text":
            command += ["type"]
        else:
            command += ["button", "home"]
        command += ["--udid", device]
        if action["kind"] == "text":
            command += ["--", action["text"]]
        await self.command(command, timeout=30, job_bound=False)

    async def maintain_storage(self):
        if self.storage_status is None or time.monotonic() - self.storage_checked >= 60:
            previous = self.storage_status
            try:
                async with self.storage_lock:
                    self.storage_status = await asyncio.to_thread(
                        storage.maintain,
                        self.root,
                        self.storage_policy,
                        apply=True,
                        protected=self.executions.protected_sessions()
                        | set(self.previews)
                        | ({self.job["session"]} if self.job else set()),
                    )
                if (
                    previous is None
                    or previous["ready"] != self.storage_status["ready"]
                    or self.storage_status["deleted"]
                ):
                    self.log(
                        "storage_status",
                        ready=self.storage_status["ready"],
                        free_bytes=self.storage_status["free_bytes"],
                        state_bytes=self.storage_status["state_bytes"],
                        cache_bytes=self.storage_status["cache_bytes"],
                        outcome="reclaimed" if self.storage_status["deleted"] else "checked",
                    )
            except (OSError, RuntimeError) as error:
                self.log(
                    "storage_maintenance_failed",
                    severity="WARNING",
                    ready=False,
                    error_type=type(error).__name__,
                )
                self.storage_status = {"ready": False}
            self.storage_checked = time.monotonic()
        return self.storage_status["ready"]

    def job_control_finished(self, task):
        # execute() owns normal completion/cancellation of its per-job control task.
        if not task.cancelled() and task.exception() is not None:
            self.consumer_finished(task)

    def consumer_finished(self, task):
        if task.cancelled():
            if self.shutdown.is_set():
                return
            error = failures.InvariantViolation("Worker consumer cancelled unexpectedly")
        else:
            error = task.exception()
            if error is None:
                if self.shutdown.is_set():
                    return
                error = failures.InvariantViolation("Worker consumer stopped unexpectedly")
        if self.fatal_error is None:
            self.fatal_error = error
            self.stop_reason = f"Worker {task.get_name()} consumer failed; recovery required"
        self.stop.set()
        self.shutdown.set()
        self.log(
            "worker_consumer_failed",
            severity="ERROR",
            outcome=task.get_name(),
            error_type=type(error).__name__,
        )

    async def run(self):
        self.lock = (self.root / "worker.lock").open("w")
        for attempt in range(100):
            try:
                fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if attempt == 99:
                    raise RuntimeError("Worker state is still in use by another process") from None
                await asyncio.sleep(0.1)
        identity_path = self.root / "identity.json"
        identity = {"worker": self.args.worker, "repo": str(self.repo), "server": self.args.server}
        previous = json.loads(identity_path.read_text()) if identity_path.exists() else {}
        if previous and any(previous.get(key) != value for key, value in identity.items()):
            raise RuntimeError("Worker state belongs to a different worker/repository/server")
        installation = previous.get("installation", uuid.uuid4().hex)
        if not isinstance(installation, str) or not re.fullmatch(r"[a-f0-9]{32}", installation):
            raise RuntimeError("Invalid worker installation identity")
        identity["installation"] = installation
        identity["run"] = self.run_id
        with tempfile.NamedTemporaryFile("w", dir=self.root, delete=False) as temporary:
            try:
                temporary.write(json.dumps(identity))
                temporary.flush()
                os.fsync(temporary.fileno())
                Path(temporary.name).replace(identity_path)
            finally:
                Path(temporary.name).unlink(missing_ok=True)
        renewal = None
        try:
            skills.discover(
                self.args.skills_directory,
                getattr(self.args, "build_and_audit_skill", None),
                required_skills=self.args.required_skill,
            )
            await self.acquire_instance(installation)
            renewal = asyncio.create_task(self.renew_instance(), name="renewal")
            renewal.add_done_callback(self.consumer_finished)
            if getattr(self.args, "bootstrap", False):
                await self.sync_source()
            self.capability_labels = await capabilities.discover(self)
            admission_policy = render_admission.Policy.from_env()
            self.admission_policy = admission_policy
            self.log("worker_started")
            await self.finish_pending()
            await self.post("/worker/recover", {"worker": self.args.worker})
            for record in self.executions.records():
                job = record["job"]
                reply = await self.post(
                    f"/worker/jobs/{job['id']}/reconcile",
                    {"worker": self.args.worker, "lease": job["lease"]},
                )
                if reply["state"] in ("succeeded", "failed", "cancelled"):
                    previous_job = self.job
                    self.job = job
                    try:
                        await self.finalize_recording(self.root / job["session"] / "source", job)
                    finally:
                        self.job = previous_job
                    self.executions.transition(job, "confirmed")
                    self.executions.remove_confirmed(job["id"])
                elif reply["state"] != "assigned" or record["phase"] != "prepared":
                    raise failures.InvariantViolation(
                        "Local execution did not reach a recoverable state"
                    )
            # A crash may leave a now-closed session's simulator booted. Reclaim
            # only our coordinator-owned closed devices before admitting work.
            reply = await self.post(
                "/worker/preview", {"worker": self.args.worker, "consume_actions": False}
            )
            # No simulator is restored merely because a saved session exists.
            for session in reply["sessions"]:
                await self.stop_preview(session["id"])
                await self.post(
                    "/worker/preview-state",
                    {"worker": self.args.worker, "session": session["id"], "state": "idle"},
                )
        except BaseException:
            self.shutdown.set()
            self.stop.set()
            await self.stop_instance(renewal)
            await self.client.aclose()
            self.lock.close()
            if self.fatal_error is not None:
                raise self.fatal_error from None
            raise
        previous_admission = None
        preview = asyncio.create_task(self.preview(), name="preview")
        streaming = asyncio.create_task(self.live_preview(), name="streaming")
        telemetry = asyncio.create_task(self.forward_operations(), name="telemetry")
        enrichment = asyncio.create_task(self.enrich_pending(), name="enrichment")
        for consumer in (preview, streaming, telemetry, enrichment):
            consumer.add_done_callback(self.consumer_finished)
        try:
            while not self.shutdown.is_set():
                try:
                    if self.pending_finish is not None:
                        await self.finish_pending()
                    storage_ready = await self.maintain_storage()
                    admission = await asyncio.to_thread(render_admission.check, admission_policy)
                    ready = storage_ready and admission == "ready"
                    if admission != previous_admission:
                        self.log(
                            "shared_mac_admission", ready=admission == "ready", outcome=admission
                        )
                        previous_admission = admission
                    metadata = {
                        **build_info.current(),
                        "worker": self.args.worker,
                        "detail": socket.gethostname()
                        + ("" if storage_ready else ": storage pressure; claims paused")
                        + ("" if admission == "ready" else ": " + admission + "; claims paused"),
                        "accept_jobs": False,
                        "capabilities": self.capability_labels,
                        "max_active_sessions": self.max_active_sessions,
                        "kinds": [
                            "diagnostic",
                            "agent",
                            "publish",
                        ],
                    }
                    status = await self.post("/worker/presence", metadata | {"accept_jobs": ready})
                    if not ready or status["draining"]:
                        await asyncio.sleep(POLL_SECONDS)
                        continue
                    job = status["assignment"]
                    if job is None:
                        await asyncio.sleep(POLL_SECONDS)
                        continue
                    # The shared renderer may have become busy during the HTTP call.
                    if await asyncio.to_thread(render_admission.check, admission_policy) != "ready":
                        continue
                    await self.accept_assignment(job)
                    self.storage_checked = 0.0
                except (httpx.HTTPError, github_repository.GitHubUnavailable):
                    self.log("coordinator_unavailable", severity="WARNING")
                    await asyncio.sleep(RETRY_SECONDS)
        finally:
            self.shutdown.set()
            self.stop.set()
            preview.cancel()
            streaming.cancel()
            telemetry.cancel()
            enrichment.cancel()
            await asyncio.gather(preview, streaming, telemetry, enrichment, return_exceptions=True)
            await self.stop_instance(renewal)
            await self.client.aclose()
            self.lock.close()
        if self.fatal_error is not None:
            raise self.fatal_error

    async def accept_assignment(self, job):
        if (
            job.get("worker") != self.args.worker
            or job.get("repository") != self.repository_config.repository
            or job.get("state") not in ("assigned", "running", "cancelling", "interrupted")
        ):
            raise failures.InvariantViolation("Coordinator returned an invalid worker assignment")
        try:
            repository_config.validate_branch(job.get("branch"))
        except ValueError:
            raise failures.InvariantViolation("Assignment has no valid repository branch") from None
        self.executions.prepare(job, self.run_id)
        reply = await self.post(
            f"/worker/jobs/{job['id']}/start",
            {"worker": self.args.worker, "lease": job["lease"]},
        )
        if reply["state"] == "assigned":
            return
        if reply["state"] in ("cancelled", "cancelling"):
            if reply["state"] == "cancelling":
                await self.post(
                    f"/worker/jobs/{job['id']}/finish",
                    {"worker": self.args.worker, "lease": job["lease"], "state": "cancelled"},
                )
            self.executions.transition(job, "confirmed")
            self.executions.remove_confirmed(job["id"])
            return
        if reply["state"] != "running":
            raise failures.InvariantViolation("Coordinator returned an invalid start confirmation")
        # Persist before launching. A crash in this gap requires recovery, never replay.
        self.executions.transition(job, "executing")
        await self.execute(job)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--bootstrap", action="store_true", help="Clone/fetch source using the bot")
    parser.add_argument("--state", default=".state/worker")
    parser.add_argument("--server", default="http://127.0.0.1:8765")
    parser.add_argument("--worker", default=os.environ.get("MOBILE_DEV_WORKER_NAME", "local-mac"))
    parser.add_argument("--ref", default="HEAD")
    parser.add_argument("--model", default=os.environ.get("MOBILE_DEV_AGENT_MODEL"))
    parser.add_argument("--build-and-audit-skill", type=Path)
    parser.add_argument("--skills-directory", type=Path, default=Path.home() / ".agents/skills")
    parser.add_argument("--required-skill", action="append", default=[])
    parser.add_argument(
        "--job-timeout",
        type=int,
        default=0,
        help="Optional agent runtime budget in seconds; 0 means unlimited",
    )
    parser.add_argument("--diagnostic-delay", type=float, default=3)
    for key, default in storage.DEFAULTS.items():
        parser.add_argument("--" + key.replace("_", "-"), type=int, default=default)
    parser.add_argument("--max-active-sessions", type=int, choices=range(1, 9), default=1)
    parser.add_argument("--runtime", default="com.apple.CoreSimulator.SimRuntime.iOS-26-3")
    parser.add_argument(
        "--device-type", default="com.apple.CoreSimulator.SimDeviceType.iPhone-17-Pro"
    )
    parser.add_argument("--screen-width", type=float, default=402)
    parser.add_argument("--screen-height", type=float, default=874)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    worker = Worker(args)

    async def run():
        task = asyncio.create_task(worker.run())
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, task.cancel)
        try:
            await task
        except asyncio.CancelledError:
            pass

    asyncio.run(run())


if __name__ == "__main__":
    main()
