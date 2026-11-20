"""Configured GitHub operations through Octokit, with durable quota scheduling."""

import asyncio
import dataclasses
import json
import os
import threading
import time
import weakref
from pathlib import Path

from mobile_dev import failures, github_repository, provider_sdk, repository_config

AGENT_PERMISSIONS = {
    "contents": "write",
    "pull_requests": "write",
    "actions": "read",
    "checks": "read",
}


@dataclasses.dataclass(frozen=True)
class Credentials:
    app_id: str
    installation_id: str
    key_path: Path


class GitHubApp:
    def __init__(self, credentials, db, sdk, *, config=None):
        self.app_id, self.installation_id = credentials.app_id, credentials.installation_id
        self.key_path = credentials.key_path
        self.db, self.sdk = db, sdk
        self.config = config or repository_config.load()
        self.pr_locks = weakref.WeakValueDictionary()
        self.pr_locks_guard = threading.Lock()
        self.retry_at = 0.0

    @classmethod
    def from_env(cls, db, sdk):
        values = [
            os.environ.get(name, "")
            for name in (
                "MOBILE_DEV_GITHUB_APP_ID",
                "MOBILE_DEV_GITHUB_INSTALLATION_ID",
                "MOBILE_DEV_GITHUB_KEY_PATH",
            )
        ]
        if not any(values):
            return None
        if (
            not all(values)
            or not values[0].isascii()
            or not values[0].isdecimal()
            or not values[1].isascii()
            or not values[1].isdecimal()
        ):
            raise github_repository.GitHubAppError("Configure the GitHub App IDs and private key")
        if sdk is None:
            raise RuntimeError("GitHub requires the provider SDK process")
        return cls(Credentials(values[0], values[1], Path(values[2])), db, sdk)

    def request(self, operation, *, not_after=None, **parameters):
        if not_after is not None:
            parameters["notAfter"] = not_after
        until = self.retry_at
        if self.db is not None:
            with self.db.read() as connection:
                row = connection.execute(
                    "SELECT next_at FROM github_delivery_limits WHERE installation=%s",
                    (self.installation_id,),
                ).fetchone()
            if row:
                until = max(until, row["next_at"])
        if until > time.time():
            raise github_repository.GitHubRateLimited(until)
        try:
            return self.sdk.call(
                "github." + operation,
                config={
                    "appId": self.app_id,
                    "installationId": int(self.installation_id),
                    "keyPath": str(self.key_path),
                    "owner": self.config.owner,
                    "repo": self.config.name,
                    "baseBranch": self.config.base_branch,
                },
                **parameters,
            )
        except provider_sdk.APIError as error:
            if error.kind == "superseded":
                raise github_repository.GitHubSuperseded(str(error)) from None
            if error.retry_at:
                self.retry_at = max(self.retry_at, error.retry_at)
                if self.db is not None:
                    with self.db.connect(resource="github-quota") as connection:
                        connection.execute(
                            "INSERT INTO github_delivery_limits(installation,next_at) VALUES(%s,%s) "
                            "ON CONFLICT(installation) DO UPDATE SET "
                            "next_at=GREATEST(github_delivery_limits.next_at,excluded.next_at)",
                            (self.installation_id, error.retry_at),
                        )
            if error.kind == "rate_limited":
                raise github_repository.GitHubRateLimited(error.retry_at) from None
            if error.kind == "not_found":
                raise github_repository.GitHubNotFound(str(error)) from None
            if error.kind == "content_rejected":
                raise github_repository.GitHubContentRejected(str(error)) from None
            if error.kind in (
                "unavailable",
                "uncertain",
                "credential_unavailable",
                "credential_rejected",
                "unauthorized",
                "invalid_response",
            ):
                raise github_repository.GitHubUnavailable(str(error)) from None
            raise github_repository.GitHubAppError(str(error)) from None

    def read_token(self):
        token = self.request("read_token")
        return github_repository.ReadToken(
            token["token"], token["expiresAt"], self.config.repository
        )

    def agent_token(self):
        token = self.request("agent_token")
        return github_repository.ReadToken(
            token["token"], token["expires_at"], self.config.repository
        )

    def pull_request(self, session, *, branch, number=None):
        repository_config.validate_branch(branch)
        if number is None:
            matches = self.request("branch_pull_requests", branch=branch)
            if len(matches) > 1:
                raise github_repository.GitHubAppError("Ambiguous session pull request")
            if not matches:
                return {}
            pr = matches[0]
        else:
            pr = self.request("pull_request", number=number)
            if not isinstance(pr, dict) or type(pr.get("number")) is not int or pr["number"] <= 0:
                raise github_repository.GitHubUnavailable("GitHub did not confirm the requested PR")
            if pr["number"] != number:
                raise failures.InvariantViolation(
                    "GitHub PR conflicts with its session association"
                )
        try:
            self.validate_pr(pr, branch)
        except github_repository.GitHubUnavailable:
            raise
        except github_repository.GitHubAppError:
            if number is not None:
                raise failures.InvariantViolation(
                    "Associated GitHub PR conflicts with its repository, bot or branch"
                ) from None
            raise
        return {key: pr[key] for key in ("number", "html_url", "state", "draft")}

    def validate_pr(self, pr, branch=None):
        github_repository.validate_pr(self.config, pr, branch)

    def attach_session(self, session, public_url, *, branch, number=None):
        return self.attach_proof(
            session,
            public_url.rstrip("/") + "/recordings/session/" + session,
            branch=branch,
            number=number,
            recording=False,
        )

    def attach_proof(self, session, url, *, branch, number=None, recording=True):
        section = github_repository.recording_section(session, url, recording=recording)
        pr = self.pull_request(session, branch=branch, number=number)
        if pr.get("state") != "open":
            raise github_repository.GitHubAppError("Cannot attach proof to a closed session draft")
        # The registry guard never spans I/O. Live callers keep their PR lock
        # alive; entries disappear after the last holder/waiter finishes.
        with self.pr_locks_guard:
            lock = self.pr_locks.setdefault(pr["number"], threading.Lock())
        with lock:
            current = self.request("pull_request", number=pr["number"])
            self.validate_pr(current, branch)
            body = current.get("body") or ""
            start, end = section.splitlines()[0], section.splitlines()[-1]
            if start in body or end in body:
                if (
                    body.count(start) != 1
                    or body.count(end) != 1
                    or body.index(start) >= body.index(end)
                ):
                    raise failures.InvariantViolation("Recording section markers are ambiguous")
                first, last = body.index(start), body.index(end) + len(end)
                # PR discovery also refreshes this section before later uploads.
                # Keep an already-published recording link during that refresh.
                if not recording and f"[View recording]({url})" in body[first:last]:
                    section = github_repository.recording_section(session, url)
                updated = body[:first] + section + body[last:]
            else:
                updated = body + ("\n\n" if body else "") + section
            if updated != body:
                result = self.request("update_description", number=pr["number"], body=updated)
                if result.get("body") != updated:
                    raise github_repository.GitHubUnavailable(
                        "GitHub did not confirm the session link"
                    )
        return pr["number"], pr["html_url"]

    def check(self):
        credential = self.agent_token()
        try:
            self.request("source", branch=self.config.base_branch)
        finally:
            self.request("revoke", token=credential.token)
        return {
            "ok": True,
            "app_id": self.app_id,
            "installation_id": self.installation_id,
            "repository": self.config.repository,
            "permissions": AGENT_PERMISSIONS,
        }


async def check_configuration():
    sdk = provider_sdk.Bridge()
    try:
        await sdk.start()
        app = GitHubApp.from_env(None, sdk)
        if app is None:
            raise github_repository.GitHubAppError("GitHub App is not configured")
        return await asyncio.to_thread(app.check)
    finally:
        await sdk.close()


def main():
    try:
        print(json.dumps(asyncio.run(check_configuration()), indent=2))
    except github_repository.GitHubAppError as error:
        raise SystemExit(str(error)) from None


if __name__ == "__main__":
    main()
