"""Synthetic native Slack/Linear events with stable identities for explicit retries."""

import datetime
import hashlib
import hmac
import json
import re
import time
import uuid
from pathlib import Path
from urllib.parse import quote

from mobile_dev import git_access, linear, private_files, slack


def load(path):
    value = json.loads(private_files.read_private(Path(path)))
    if not isinstance(value, dict) or set(value) != {"api_url", "browser_url", "providers"}:
        raise ValueError("Configure the coordinator URLs and synthetic providers")
    value["api_url"] = git_access.validate_server(value["api_url"])
    value["browser_url"] = git_access.validate_server(value["browser_url"])
    providers = value["providers"]
    if not isinstance(providers, dict) or not providers or set(providers) - {"slack", "linear"}:
        raise ValueError("Configure Slack or Linear test identities")
    for name, settings in providers.items():
        fields = (
            ("team", "app", "bot", "user", "channel")
            if name == "slack"
            else ("organization", "app", "bot", "webhook", "user", "team")
        )
        if not isinstance(settings, dict) or set(settings) != {*fields, "secret_file"}:
            raise ValueError("Invalid synthetic provider configuration")
        for field in fields:
            if not isinstance(settings[field], str):
                raise ValueError("Invalid synthetic provider identity")
            valid = (
                re.fullmatch(slack.ID, settings[field])
                if name == "slack"
                else (
                    linear.client_identifier(settings[field])
                    if field == "app"
                    else linear.identifier(settings[field])
                )
            )
            if not valid:
                raise ValueError("Invalid synthetic provider identity")
            if name == "linear":
                settings[field] = valid
        if settings["bot"] == settings["user"]:
            raise ValueError("The simulated person must differ from the bot")
        if not isinstance(settings["secret_file"], str):
            raise ValueError("Configure an absolute private signing-secret path")
        secret = Path(settings["secret_file"]).expanduser()
        if not secret.is_absolute():
            raise ValueError("Configure an absolute private signing-secret path")
        settings["secret_file"] = str(secret)
    return value


def session(provider, request_id, prompt, created_at):
    """Stable synthetic thread/issue identities, including after a lost HTTP reply."""
    native = uuid.uuid5(request_id, "native-session")
    # Synthetic Slack timestamps use the adapter's decimal wire format. They
    # identify test threads, not real Slack messages or a wall-clock time.
    digits = f"{native.int % 10**30:030d}"
    return {
        "id": str(native),
        "provider": provider,
        "created_at": created_at,
        "thread": digits[:20] + "." + digits[20:],
        "issue": str(uuid.uuid5(request_id, "issue")),
        "title": re.sub(r"\s+", " ", prompt).strip()[:120],
    }


def event(config, provider, request_id, prompt, created_at, previous=None):
    settings = config["providers"][provider]
    request_session = session(provider, request_id, prompt, created_at)
    current = previous or request_session
    if provider == "slack":
        body = {
            "type": "event_callback",
            "team_id": settings["team"],
            "api_app_id": settings["app"],
            "event_id": str(request_id),
            "event": {
                "type": "app_mention",
                "user": settings["user"],
                "channel": settings["channel"],
                "ts": request_session["thread"],
                "thread_ts": current["thread"],
                "text": f"<@{settings['bot']}> {prompt}",
            },
        }
        source = f"slack:{settings['team']}:{settings['channel']}:{current['thread']}"
    else:
        body = {
            "type": "AgentSessionEvent",
            "action": "prompted" if previous else "created",
            "organizationId": settings["organization"],
            "oauthClientId": settings["app"],
            "appUserId": settings["bot"],
            "webhookId": settings["webhook"],
            "webhookTimestamp": int(time.time() * 1000),
            "promptContext": prompt,
            "agentSession": {
                "id": current["id"],
                "organizationId": settings["organization"],
                "appUserId": settings["bot"],
                "creatorId": settings["user"],
                "createdAt": current["created_at"],
                "issueId": current["issue"],
                "issue": {
                    "id": current["issue"],
                    "teamId": settings["team"],
                    "title": current["title"],
                    "description": "Local webhook smoke test",
                },
            },
        }
        if previous:
            body["agentActivity"] = {
                "id": str(request_id),
                "agentSessionId": current["id"],
                "userId": settings["user"],
                "createdAt": created_at,
                "content": {"type": "prompt", "body": prompt},
            }
        source = f"linear:{settings['organization']}:{settings['app']}:{current['issue']}"
    encoded = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode()
    secret = private_files.read_private(Path(settings["secret_file"]))
    if not 16 <= len(secret) <= 256:
        raise ValueError("Invalid private signing secret")
    if provider == "slack":
        timestamp = str(int(time.time()))
        signature = hmac.new(
            secret.encode(), b"v0:" + timestamp.encode() + b":" + encoded, hashlib.sha256
        ).hexdigest()
        headers = {"X-Slack-Request-Timestamp": timestamp, "X-Slack-Signature": "v0=" + signature}
    else:
        headers = {
            "Linear-Signature": hmac.new(secret.encode(), encoded, hashlib.sha256).hexdigest(),
            "Linear-Delivery": str(request_id),
        }
    return (
        encoded,
        {"Content-Type": "application/json", **headers},
        {
            "session": current,
            "source": source,
            "dashboard_url": config["browser_url"] + "/#source=" + quote(source, safe=""),
        },
    )


def valid_time(value):
    try:
        parsed = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
        return (
            parsed.tzinfo is not None
            and parsed.timestamp() <= time.time() + 60
            and parsed.timestamp() > 0
        )
    except (ValueError, TypeError, AttributeError):
        return False
