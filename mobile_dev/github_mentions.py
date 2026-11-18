"""Signed GitHub PR mentions resume the existing session on its assigned branch."""

import dataclasses
import json
import os
import re
from pathlib import Path
from typing import ClassVar

from mobile_dev import (
    failures,
    github_app,
    github_repository,
    github_sessions,
    provider,
    provider_sdk,
)


@dataclasses.dataclass(frozen=True)
class GitHub:
    name: ClassVar[str] = "github"
    label: ClassVar[str] = "GitHub"
    max_body: ClassVar[int] = 1024 * 1024

    secret_path: Path
    app: github_app.GitHubApp
    sdk: provider_sdk.Bridge

    @classmethod
    def from_env(cls, db, sdk):
        path = os.environ.get("MOBILE_DEV_GITHUB_WEBHOOK_SECRET_PATH")
        if not path:
            return None
        if sdk is None:
            raise RuntimeError("GitHub requires the provider SDK process")
        app = github_app.GitHubApp.from_env(db, sdk)
        if app is None:
            raise RuntimeError("Configure GitHub App credentials")
        return cls(Path(path), app, sdk)

    @staticmethod
    def valid_actor(alias):
        return re.fullmatch(r"github:[1-9][0-9]*", alias) is not None

    def receive(self, body, headers, db):
        signature = headers.get("x-hub-signature-256", "")
        if not self.sdk.verify("github", self.secret_path, body, signature):
            raise provider.InvalidRequest("Invalid GitHub signature")
        payload = json.loads(body)
        if not isinstance(payload, dict):
            raise ValueError("Invalid GitHub event")
        event = headers.get("x-github-event")
        if event not in ("issue_comment", "pull_request_review_comment"):
            return None
        if payload.get("action") != "created":
            return None
        for key in ("repository", "installation", "comment", "sender"):
            if not isinstance(payload.get(key), dict):
                raise ValueError("Invalid GitHub event context")
        if (
            payload.get("repository", {}).get("full_name") != self.app.config.repository
            or str(payload.get("installation", {}).get("id")) != self.app.installation_id
        ):
            raise provider.InvalidRequest("Unexpected GitHub installation or repository")
        comment, sender = payload.get("comment", {}), payload.get("sender", {})
        if not isinstance(comment.get("user"), dict):
            raise ValueError("Invalid GitHub comment author")
        text = comment.get("body", "")
        if sender.get("type") != "User" or comment.get("user", {}).get("id") != sender.get("id"):
            return None
        if not isinstance(text, str) or len(text) > 60000:
            raise ValueError("Invalid GitHub comment")
        pattern = r"(?<![\w@])@10xEng(?![\w-])"
        if not re.search(pattern, text, re.IGNORECASE):
            return None
        prompt = re.sub(pattern, "", text, flags=re.IGNORECASE).strip()
        if not prompt:
            return None
        inline = event == "pull_request_review_comment"
        target = payload.get("pull_request" if inline else "issue", {})
        if not isinstance(target, dict):
            raise ValueError("Invalid GitHub comment context")
        if not inline and not target.get("pull_request"):
            return None
        number, comment_id = target.get("number"), comment.get("id")
        actor_id, login = sender.get("id"), sender.get("login")
        if (
            type(number) is not int
            or number <= 0
            or type(comment_id) is not int
            or comment_id <= 0
            or type(actor_id) is not int
            or actor_id <= 0
            or not isinstance(login, str)
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,99}", login)
        ):
            raise ValueError("Invalid GitHub comment identity")
        root = (comment.get("in_reply_to_id") or comment_id) if inline else 0
        if type(root) is not int or root < 0:
            raise ValueError("Invalid GitHub review thread")
        parent_body = ""
        permission = self.app.request("permission", username=login)
        if permission.get("permission") not in ("write", "maintain", "admin"):
            raise provider.ForbiddenRequest("Repository write access required")
        pr = self.app.request("pull_request", number=number)
        if inline and root != comment_id:
            parent = self.app.request("review_comment", id=root)
            if parent.get("pull_request_url") != (
                f"https://api.github.com/repos/{self.app.config.repository}/pulls/{number}"
            ):
                raise ValueError("Review thread belongs to another pull request")
            parent_body = parent.get("body") or ""
        if not isinstance(pr, dict) or type(pr.get("number")) is not int or pr["number"] <= 0:
            raise github_repository.GitHubUnavailable("GitHub did not confirm the PR identity")
        if pr["number"] != number:
            raise failures.InvariantViolation(
                "GitHub PR response conflicts with the requested association"
            )
        if pr.get("state") != "open":
            return None
        with db.read() as connection:
            association = github_sessions.find(connection, self.app.config.repository, number)
        try:
            self.app.validate_pr(pr)
        except github_repository.GitHubUnavailable:
            raise
        except github_repository.GitHubAppError:
            if association is not None:
                raise failures.InvariantViolation(
                    "Associated GitHub PR conflicts with its configured repository, bot or base"
                ) from None
            return None
        if association is None:
            raise failures.InvariantViolation("GitHub PR has no explicit session association")
        if pr["head"]["ref"] != association["branch"]:
            raise failures.InvariantViolation(
                "GitHub PR branch conflicts with its session assignment"
            )
        session = association["session"]
        context = f"GitHub PR #{number}: {pr['html_url']}\nRequested by @{login}."
        if inline:
            context += (
                f"\nReview comment on {comment.get('path', '')}, "
                f"line {comment.get('line') or comment.get('original_line')}:\n"
                f"{comment.get('diff_hunk', '')}"
            )
            if parent_body:
                context += "\nOriginal review comment:\n" + parent_body
        # The original request remains intact; source context is clearly separate.
        prompt += "\n\n--- GitHub comment context ---\n" + context
        with db.connect() as connection:
            current = github_sessions.resolve(connection, self.app.config.repository, number)
            if current != association:
                raise failures.InvariantViolation(
                    "GitHub session association changed during routing"
                )
            existing = connection.execute(
                "SELECT title,source FROM sessions WHERE id=%s AND state='open'", (session,)
            ).fetchone()
            if not existing:
                return None
            actor = f"github:{actor_id}"
            job = db.submit_in_transaction(
                connection,
                title=existing["title"],
                owner=actor,
                source=existing["source"],
                prompt=prompt,
                kind="agent",
                session_id=session,
                request_key=f"github:{self.app.config.repository}:{event}:{comment_id}",
                requirements=["platform:darwin", "simulator:ios", "agent:claude"],
            )
            db.add_participant(connection, session, actor)
            connection.execute(
                "INSERT INTO github_requests(job,pr,thread) VALUES(%s,%s,%s) "
                "ON CONFLICT(job) DO NOTHING",
                (job["id"], number, root),
            )
        return None
