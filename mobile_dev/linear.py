"""Signed native Linear agent sessions enter the shared queue with issue affinity."""

import dataclasses
import datetime
import hashlib
import json
import os
import re
import time
import uuid
from pathlib import Path
from typing import ClassVar

from mobile_dev import provider, provider_sdk, session_access, store

MAX_BODY = 256 * 1024


def identifier(value):
    if not isinstance(value, str) or not re.fullmatch(
        r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", value
    ):
        return None
    return str(uuid.UUID(value))


def client_identifier(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", value):
        return None
    return identifier(value) or value


def configured_identifier(value, *, client=False):
    result = client_identifier(value) if client else identifier(value)
    if result is None:
        raise RuntimeError("Configure valid Linear organization, app, user and webhook identities")
    return result


def event_time(value):
    if not isinstance(value, str):
        raise ValueError("Missing Linear event time")
    parsed = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("Linear event time requires timezone")
    result = parsed.timestamp()
    if not 0 < result <= time.time() + 60:
        raise ValueError("Invalid Linear event time")
    return result


@dataclasses.dataclass(frozen=True)
class Linear:
    name: ClassVar[str] = "linear"
    label: ClassVar[str] = "Linear"
    max_body: ClassVar[int] = MAX_BODY

    secret_path: Path
    organization: str
    app: str
    bot: str
    webhook: str
    sdk: provider_sdk.Bridge

    @staticmethod
    def valid_actor(alias):
        return re.fullmatch(r"linear:[a-f0-9-]{36}:[a-f0-9-]{36}", alias) is not None

    def receive(self, body, headers, db):
        return self.ingest(body, headers.get("linear-signature", ""), db)

    @classmethod
    def from_env(cls, _db, sdk):
        path = os.environ.get("MOBILE_DEV_LINEAR_SIGNING_SECRET_PATH")
        if not path:
            return None
        if sdk is None:
            raise RuntimeError("Linear requires the provider SDK process")
        values = [
            configured_identifier(os.environ.get("MOBILE_DEV_LINEAR_" + k), client=k == "CLIENT_ID")
            for k in ("ORGANIZATION_ID", "CLIENT_ID", "APP_USER_ID", "WEBHOOK_ID")
        ]
        return cls(Path(path), values[0], values[1], values[2], values[3], sdk)

    def ingest(self, body, signature, db):
        if not self.sdk.verify("linear", self.secret_path, body, signature):
            raise provider.InvalidRequest("Invalid Linear signature")
        payload = json.loads(body)
        if not isinstance(payload, dict):
            raise ValueError("Invalid Linear event")
        if payload.get("type") != "AgentSessionEvent" or payload.get("action") not in (
            "created",
            "prompted",
        ):
            return
        if any(
            (
                client_identifier(payload.get(key))
                if key == "oauthClientId"
                else identifier(payload.get(key))
            )
            != value
            for key, value in (
                ("organizationId", self.organization),
                ("oauthClientId", self.app),
                ("appUserId", self.bot),
                ("webhookId", self.webhook),
            )
        ):
            return
        session = payload.get("agentSession")
        if not isinstance(session, dict):
            raise ValueError("Invalid Linear session")
        if (
            identifier(session.get("organizationId")) != self.organization
            or identifier(session.get("appUserId")) != self.bot
        ):
            return
        native = identifier(session.get("id"))
        issue = session.get("issue")
        if not isinstance(issue, dict) or not identifier(session.get("issueId")):
            return  # Only issue-backed native sessions are supported.
        issue_id = identifier(issue.get("id"))
        if not native or not issue_id or issue_id != identifier(session.get("issueId")):
            raise ValueError("Invalid Linear issue/session identity")
        action = payload["action"]
        if action == "created":
            actor = identifier(session.get("creatorId"))
            at = event_time(session.get("createdAt"))
            event_key = "created:" + native
            prompt = payload.get("promptContext")
            if not prompt:
                prompt = self.issue_context(issue)
                comment = session.get("comment")
                if isinstance(comment, dict) and isinstance(comment.get("body"), str):
                    prompt += "\n\nRequest:\n" + comment["body"]
                for key in ("previousComments", "guidance"):
                    if payload.get(key):
                        prompt += (
                            "\n\n" + key + ":\n" + json.dumps(payload[key], ensure_ascii=False)
                        )
        else:
            activity = payload.get("agentActivity")
            if (
                not isinstance(activity, dict)
                or identifier(activity.get("agentSessionId")) != native
            ):
                raise ValueError("Invalid Linear activity assignment")
            content = activity.get("content")
            if not isinstance(content, dict) or content.get("type") != "prompt":
                return
            actor = identifier(activity.get("userId"))
            activity_id = identifier(activity.get("id"))
            if not activity_id:
                raise ValueError("Invalid Linear activity identity")
            at = event_time(activity.get("createdAt"))
            event_key = "activity:" + activity_id
            if activity.get("signal") == "stop":
                action = "stop"
                prompt = ""
            else:
                body = content.get("body")
                if not isinstance(body, str) or not body.strip():
                    raise ValueError("Describe the Linear follow-up")
                prompt = self.issue_context(issue) + "\n\nUser follow-up:\n" + body
        if actor is None or actor == self.bot:
            return
        if (
            not isinstance(prompt, str)
            or len(prompt) > 30000
            or (action != "stop" and not prompt.strip())
        ):
            raise ValueError("Linear request exceeds the task context limit")
        title = issue.get("title")
        if not isinstance(title, str) or not title.strip():
            raise ValueError("Linear issue requires a title")
        fingerprint = hashlib.sha256(
            json.dumps([native, issue_id, actor, action, at, prompt], ensure_ascii=False).encode()
        ).hexdigest()
        self.persist(db, native, issue_id, event_key, action, at, prompt, title, actor, fingerprint)

    @staticmethod
    def issue_context(issue):
        title, description = issue.get("title"), issue.get("description") or ""
        if not isinstance(title, str) or not isinstance(description, str):
            raise ValueError("Invalid Linear issue text")
        return "Linear issue: " + title + "\n\n" + description

    def persist(self, db, native, issue, event_key, action, at, prompt, title, actor, fingerprint):
        with db.connect() as connection:
            previous = connection.execute(
                "SELECT input_hash FROM linear_events WHERE organization=%s AND app=%s AND event_key=%s",
                (self.organization, self.app, event_key),
            ).fetchone()
            if previous:
                if previous["input_hash"] != fingerprint:
                    raise store.Conflict("Linear event identity reused for different input")
                return
            binding = connection.execute(
                "SELECT * FROM linear_sessions WHERE organization=%s AND app=%s AND native_session=%s",
                (self.organization, self.app, native),
            ).fetchone()
            if binding and binding["issue"] != issue:
                raise store.Conflict("Linear session belongs to another issue")
            if binding is None:
                if action == "prompted":
                    raise store.Conflict("Wait for the Linear session creation event")
                source = f"linear:{self.organization}:{self.app}:{issue}"
                local = connection.execute(
                    "SELECT * FROM sessions WHERE source=%s", (source,)
                ).fetchone()
                if local is None:
                    local = db.create_session_in_transaction(
                        connection,
                        re.sub(r"\s+", " ", title).strip()[:120],
                        f"linear:{self.organization}:{actor}",
                        source,
                    )
                session_id = local["id"]
                connection.execute(
                    "INSERT INTO linear_sessions(organization,app,native_session,issue,session) VALUES(%s,%s,%s,%s,%s)",
                    (self.organization, self.app, native, issue, session_id),
                )
                binding = connection.execute(
                    "SELECT * FROM linear_sessions WHERE organization=%s AND app=%s AND native_session=%s",
                    (self.organization, self.app, native),
                ).fetchone()
            if action == "stop":
                session_access.require_actor_submission(
                    connection, binding["session"], f"linear:{self.organization}:{actor}"
                )
            db.add_participant(
                connection, binding["session"], f"linear:{self.organization}:{actor}"
            )
            job = None
            if action == "stop":
                stop_at = max(at, binding["stop_at"])
                connection.execute(
                    "UPDATE linear_sessions SET stop_at=%s WHERE organization=%s AND app=%s AND native_session=%s",
                    (stop_at, self.organization, self.app, native),
                )
                jobs = connection.execute(
                    "SELECT j.id FROM jobs j JOIN linear_events e ON e.job=j.id WHERE e.organization=%s AND e.app=%s AND e.native_session=%s AND e.event_at<=%s AND j.state IN ('queued','assigned','running','interrupted')",
                    (self.organization, self.app, native, stop_at),
                ).fetchall()
                for item in jobs:
                    db.cancel_in_transaction(connection, item["id"])
            elif at > binding["stop_at"]:
                job = db.submit_in_transaction(
                    connection,
                    title,
                    f"linear:{self.organization}:{actor}",
                    f"linear:{self.organization}:{self.app}:{issue}",
                    prompt,
                    "agent",
                    f"linear:{self.organization}:{self.app}:{event_key}",
                    session_id=binding["session"],
                    requirements=["platform:darwin", "agent:claude", "simulator:ios"],
                )
            connection.execute(
                "INSERT INTO linear_events(organization,app,event_key,native_session,input_hash,action,event_at,job) VALUES(%s,%s,%s,%s,%s,%s,%s,%s)",
                (
                    self.organization,
                    self.app,
                    event_key,
                    native,
                    fingerprint,
                    action,
                    at,
                    job["id"] if job else None,
                ),
            )
