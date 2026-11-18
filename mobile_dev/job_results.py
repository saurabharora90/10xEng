"""Job-scoped artifact publication, independent of coding state."""

import asyncio
import collections.abc
import hashlib
import json
import re
import sys
from pathlib import Path

import httpx

from mobile_dev import github_repository, private_files


def checksum(path):
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


class Results:
    def __init__(
        self,
        *,
        root,
        worker,
        completion_file,
        client,
        post,
        command,
        check_invariant,
        invariant_failed,
        proof_locks,
        log,
    ):
        self.root, self.worker = root, worker
        self.completion_file, self.client = completion_file, client
        self.post, self.command = post, command
        self.check_invariant, self.invariant_failed = check_invariant, invariant_failed
        self.proof_locks, self.log = proof_locks, log

    async def publish_session_proofs(self, job, preferred, *, eligible=None):
        """Retry this session's retained recordings using their original job identities."""
        parent = self.root / job["session"] / "proofs"
        previous = (
            sorted(
                path.name
                for path in parent.iterdir()
                if re.fullmatch(r"[a-f0-9]{32}", path.name)
                and path.name != preferred
                and (eligible is None or path.name in eligible)
                and (
                    eligible is None
                    or not (self.root / "enrichment" / (path.name + ".json")).exists()
                )
                and not path.is_symlink()
                and any(path.glob("*.mp4"))
            )
            if parent.exists()
            else []
        )
        reports = []
        for proof_job in [preferred, *previous]:
            try:
                result = await self.publish_proofs(job, proof_job)
            except (httpx.HTTPError, github_repository.GitHubUnavailable):
                raise
            except (
                RuntimeError,
                OSError,
                ValueError,
                github_repository.GitHubAppError,
            ):
                if eligible is not None:
                    raise
                result = "PR video attachment pending; local recording preserved."
            reports.append(f"Recording job {proof_job}: {result}")
        return "\n".join(reports)

    async def prepare_proof(self, path: Path, source_sha: str) -> Path:
        prepared = path.parent / ".prepared" / ("v2-2x-" + source_sha) / path.name
        await self.command(
            [
                sys.executable,
                "-m",
                "mobile_dev.proof_video",
                "--source",
                str(path),
                "--output",
                str(prepared),
            ],
            timeout=660,
        )
        return prepared

    async def publish_proofs(self, job, proof_job):
        # This registry belongs to the worker's event loop. Choose the lock
        # without yielding; only callers using the same recording directory wait.
        lock = self.proof_locks.setdefault((job["session"], proof_job), asyncio.Lock())
        async with lock:
            return await self._publish_proofs(job, proof_job)

    async def _publish_proofs(self, job, proof_job):
        if not re.fullmatch(r"[a-f0-9]{32}", proof_job):
            raise RuntimeError("Coordinator returned an invalid proof job")
        directory = self.root / job["session"] / "proofs" / proof_job
        recordings = sorted(
            path
            for path in directory.glob("*.mp4")
            if path.name in ("before.mp4", "after.mp4", "demo.mp4")
        )
        if not recordings:
            if proof_job == job["id"] and job.get("recording_uploaded"):
                return "Recording upload already confirmed."
            return "No local simulator recording available to attach."
        if directory.resolve() != directory.absolute():
            raise RuntimeError("Proof directory must not be a symbolic link")

        async def chunks(filename: Path) -> collections.abc.AsyncIterator[bytes]:
            with filename.open("rb") as source:
                while block := await asyncio.to_thread(source.read, 1024 * 1024):
                    yield block

        attached = 0
        for path in recordings:
            if path.is_symlink():
                raise RuntimeError("Unexpected proof path; preserved")
            source_sha = await asyncio.to_thread(checksum, path)
            prepared = await self.prepare_proof(path, source_sha)
            sha = await asyncio.to_thread(checksum, prepared)
            size = prepared.stat().st_size
            proof = await self.post(
                f"/worker/jobs/{job['id']}/proofs",
                {
                    "worker": self.worker,
                    "lease": job["lease"],
                    "proof_job": proof_job,
                    "name": path.name,
                    "sha256": sha,
                    "size": size,
                },
            )

            if proof["state"] != "attached":
                response = await self.client.put(
                    f"/worker/jobs/{job['id']}/proofs/{proof['id']}",
                    content=b"" if proof["url"] else chunks(prepared),
                    headers={
                        "x-mobile-dev-worker": self.worker,
                        "x-mobile-dev-lease": job["lease"],
                    },
                    timeout=180,
                )
                self.check_invariant(response)
                if response.headers.get("X-Mobile-Dev-GitHub-Error") == "permanent":
                    raise github_repository.GitHubAppError(
                        "GitHub proof attachment permanently rejected"
                    )
                response.raise_for_status()
                proof = response.json()
            if proof["state"] != "attached" or proof["sha256"] != sha or proof["size"] != size:
                raise RuntimeError("Proof attachment was not confirmed; local recording preserved")
            # Recheck the file after the network request. Never remove a changed recording.
            if await asyncio.to_thread(checksum, prepared) != sha:
                raise RuntimeError("Recording changed during upload; local file preserved")
            if await asyncio.to_thread(checksum, path) != source_sha:
                raise RuntimeError("Source recording changed during upload; local file preserved")
            if proof_job == job["id"]:
                job["recording_uploaded"] = True
                pending_path = self.completion_file
                if pending_path.exists():
                    pending = json.loads(private_files.read_private(pending_path))
                    if pending["job"]["id"] == job["id"]:
                        pending["job"] = job
                        private_files.save_private(pending_path, json.dumps(pending), replace=True)
            path.unlink()
            if prepared != path:
                prepared.unlink()
            attached += 1
        return f"Confirmed {attached} GitHub proof attachments; uploaded local recordings removed."

    async def collect_results(self, job):
        """Discover the normal gh-created draft and attach native simulator recordings."""
        publication = await self.post(
            f"/worker/jobs/{job['id']}/publish-check",
            {"worker": self.worker, "lease": job["lease"]},
        )
        pr = publication["pr"]
        if not pr or pr.get("state") != "open":
            return "No open draft PR found for the session branch; recordings retained."
        # Only confirmed earlier terminal jobs are eligible; a newer coding turn
        # may already be recording. Pending enrichment owns its own proof files.
        proof = await self.publish_session_proofs(
            job,
            job["id"],
            eligible=publication.get("proof_jobs", []),
        )
        return f"Draft PR: {pr['html_url']}\n{proof}"
