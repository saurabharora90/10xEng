"""Signed Slack mentions and direct messages become ordinary durable agent requests."""

import dataclasses
import json
import os
import re
from decimal import Decimal
from pathlib import Path
from typing import ClassVar
from urllib.parse import parse_qs

from slack_sdk import signature as slack_signature

from mobile_dev import provider, session_access

ID = r"[A-Z][A-Z0-9]{1,39}"
TIMESTAMP = r"[0-9]{1,20}\.[0-9]{1,10}"
MAX_BODY = 256 * 1024


@dataclasses.dataclass(frozen=True)
class Slack:
    name: ClassVar[str] = "slack"
    label: ClassVar[str] = "Slack"
    max_body: ClassVar[int] = MAX_BODY

    secret_path: Path
    team: str
    app: str
    bot: str

    @staticmethod
    def valid_actor(alias):
        return re.fullmatch(r"slack:[A-Z0-9]+:[A-Z0-9]+", alias) is not None

    def receive(self, body, headers, db):
        if headers.get("content-type", "").split(";", 1)[0].strip().lower() == (
            "application/x-www-form-urlencoded"
        ):
            self.verify(
                body,
                headers.get("x-slack-request-timestamp", ""),
                headers.get("x-slack-signature", ""),
            )
            self._interact(body, db)
            return ""
        return self.ingest(
            body,
            headers.get("x-slack-request-timestamp", ""),
            headers.get("x-slack-signature", ""),
            db,
        )

    def _interact(self, body, db):
        fields = parse_qs(
            body.decode("utf-8"), strict_parsing=True, max_num_fields=1, errors="strict"
        )
        if set(fields) != {"payload"} or len(fields["payload"]) != 1:
            raise ValueError("Invalid Slack interaction form")
        payload = json.loads(fields["payload"][0])
        if not isinstance(payload, dict) or payload.get("type") != "block_actions":
            raise ValueError("Invalid Slack interaction")
        for key in ("team", "user", "container", "message"):
            if not isinstance(payload.get(key), dict):
                raise ValueError("Invalid Slack interaction context")
        if payload["team"].get("id") != self.team or payload.get("api_app_id") != self.app:
            raise provider.InvalidRequest("Invalid Slack app identity")
        actor = payload["user"].get("id")
        container, message = payload["container"], payload["message"]
        channel, timestamp = container.get("channel_id"), container.get("message_ts")
        if (
            not isinstance(actor, str)
            or not re.fullmatch(ID, actor)
            or actor == self.bot
            or payload["user"].get("team_id", self.team) != self.team
            or not isinstance(channel, str)
            or not re.fullmatch(ID, channel)
            or container.get("type") not in ("message", "message_attachment")
            or container.get("is_ephemeral", False) is not False
            or message.get("user") != self.bot
            or message.get("ts") != timestamp
        ):
            raise provider.ForbiddenRequest("Slack interaction is not allowed")
        if not isinstance(timestamp, str) or not re.fullmatch(TIMESTAMP, timestamp):
            raise ValueError("Invalid Slack reply timestamp")
        actions = payload.get("actions")
        if not isinstance(actions, list) or len(actions) != 1 or not isinstance(actions[0], dict):
            raise ValueError("Invalid Slack action")
        action = actions[0]
        if action.get("type") == "button" and action.get("action_id") in (
            "mobile_dev_open_pr",
            "mobile_dev_open_recording",
        ):
            # URL buttons still require an acknowledgement; opening them has no
            # coordinator side effects. Browser authentication gates simulator access.
            return
        raise ValueError("Unsupported Slack action")

    @classmethod
    def from_env(cls, _db, _sdk):
        path = os.environ.get("MOBILE_DEV_SLACK_SIGNING_SECRET_PATH")
        if not path:
            return None
        values = [
            os.environ.get("MOBILE_DEV_SLACK_" + key, "")
            for key in ("TEAM_ID", "APP_ID", "BOT_USER_ID")
        ]
        if any(not re.fullmatch(ID, value) for value in values):
            raise RuntimeError("Configure Slack app/workspace/bot IDs")
        return cls(Path(path), values[0], values[1], values[2])

    def verify(self, body, timestamp, signature):
        # Re-read the external secret so rotation does not require an image rebuild.
        secret = self.secret_path.read_text().strip()
        if not 16 <= len(secret) <= 256:
            raise RuntimeError("Slack signing secret is unavailable")
        try:
            valid = slack_signature.SignatureVerifier(secret).is_valid(
                body=body, timestamp=timestamp, signature=signature
            )
        except ValueError:
            valid = False
        if not valid:
            raise provider.InvalidRequest("Invalid Slack signature or timestamp")

    def ingest(self, body, timestamp, signature, store):
        self.verify(body, timestamp, signature)
        try:
            payload = json.loads(body)
        except (ValueError, UnicodeDecodeError):
            raise ValueError("Invalid Slack JSON") from None
        if not isinstance(payload, dict):
            raise ValueError("Invalid Slack event")
        if payload.get("type") == "url_verification":
            challenge = payload.get("challenge")
            if not isinstance(challenge, str) or not 1 <= len(challenge) <= 1000:
                raise ValueError("Invalid Slack challenge")
            return challenge
        if payload.get("team_id") != self.team or payload.get("api_app_id") != self.app:
            return None
        event = payload.get("event")
        if payload.get("type") != "event_callback" or not isinstance(event, dict):
            return None
        if event.get("type") == "agent_session_stopped":
            self._stop_session(event, store)
            return None
        direct = event.get("type") == "message" and event.get("channel_type") == "im"
        if (
            not (event.get("type") == "app_mention" or direct)
            or event.get("subtype") not in (None, "", "file_share")
            or event.get("bot_id")
            or event.get("user") == self.bot
            or not isinstance(event.get("user"), str)
            or not isinstance(event.get("channel"), str)
            or not re.fullmatch(ID, event["user"])
            or not re.fullmatch(ID, event["channel"])
        ):
            return None
        thread = event.get("thread_ts", event.get("ts"))
        timestamp = event.get("ts")
        event_id = payload.get("event_id")
        text = event.get("text")
        if (
            not isinstance(thread, str)
            or not re.fullmatch(TIMESTAMP, thread)
            or not isinstance(timestamp, str)
            or not re.fullmatch(TIMESTAMP, timestamp)
            or not isinstance(event_id, str)
            or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", event_id)
            or not isinstance(text, str)
            or len(text) > 30000
        ):
            raise ValueError("Invalid Slack mention")
        mention = f"<@{self.bot}>"
        if not direct and mention not in text:
            return None
        prompt = text.replace(mention, "").strip()
        if not prompt:
            return None
        title = re.sub(r"<https?://[^<>\s|]+\|([^<>]+)>", r"\1", prompt)
        actor = f"slack:{self.team}:{event['user']}"
        with store.connect() as connection:
            job = store.submit_in_transaction(
                connection,
                title=re.sub(r"\s+", " ", title)[:120],
                owner=actor,
                source=f"slack:{self.team}:{event['channel']}:{thread}",
                prompt=prompt,
                kind="agent",
                request_key=f"slack:{self.team}:{self.app}:{event_id}",
                requirements=["platform:darwin", "simulator:ios", "agent:claude"],
            )
            store.add_participant(connection, job["session"], actor)
            connection.execute(
                "INSERT INTO slack_inputs(job,message_ts) VALUES(%s,%s) ON CONFLICT(job) DO NOTHING",
                (job["id"], timestamp),
            )
            connection.execute(
                "INSERT INTO slack_agent_sessions(session) VALUES(%s) ON CONFLICT DO NOTHING",
                (job["session"],),
            )
            stopped = connection.execute(
                "SELECT last_stop_ts FROM slack_agent_sessions WHERE session=%s",
                (job["session"],),
            ).fetchone()
            if Decimal(timestamp) <= stopped["last_stop_ts"]:
                store.cancel_in_transaction(connection, job["id"])
        return None

    def _stop_session(self, event, store):
        channel, thread = event.get("channel"), event.get("thread_ts")
        actor, timestamp = event.get("user"), event.get("event_ts")
        if (
            not isinstance(channel, str)
            or not re.fullmatch(ID, channel)
            or not isinstance(thread, str)
            or not re.fullmatch(TIMESTAMP, thread)
            or not isinstance(actor, str)
            or not re.fullmatch(ID, actor)
            or actor == self.bot
            or not isinstance(timestamp, str)
            or not re.fullmatch(TIMESTAMP, timestamp)
        ):
            raise ValueError("Invalid Slack stop event")
        with store.connect() as db:
            session = db.execute(
                "SELECT s.id,a.last_stop_ts FROM sessions s JOIN slack_agent_sessions a "
                "ON a.session=s.id WHERE s.source=%s",
                (f"slack:{self.team}:{channel}:{thread}",),
            ).fetchone()
            if not session:
                return
            if not session_access.actor_can_write(db, session["id"], f"slack:{self.team}:{actor}"):
                raise provider.ForbiddenRequest("Slack actor cannot control this session")
            if Decimal(timestamp) <= session["last_stop_ts"]:
                return
            db.execute(
                "UPDATE slack_agent_sessions SET last_stop_ts=%s WHERE session=%s",
                (timestamp, session["id"]),
            )
            for job in db.execute(
                "SELECT j.id FROM jobs j LEFT JOIN slack_inputs i ON i.job=j.id "
                "WHERE j.session=%s AND COALESCE(NULLIF(i.message_ts,'')::numeric,"
                "j.created::numeric)<=%s AND j.state IN ('queued','assigned','running','interrupted')",
                (session["id"], Decimal(timestamp)),
            ).fetchall():
                store.cancel_in_transaction(db, job["id"])
