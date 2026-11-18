"""Official Slack SDK client with configured identity and external credential rotation."""

import hashlib
import http.client
import json
import logging
import re

from slack_sdk import WebClient, errors

from mobile_dev import failures

# These describe malformed payloads controlled by the harness. Other remote denials
# remain visible and retryable: Slack can add errors or change installation access.
INVALID_REQUEST_ERRORS = frozenset(
    (
        "invalid_arguments",
        "invalid_arg_name",
        "invalid_array_arg",
        "invalid_blocks",
        "invalid_blocks_format",
        "invalid_post_type",
        "invalid_form_data",
        "invalid_status",
        "missing_argument",
        "thread_ts_required",
        "thread_ts_not_allowed",
        "no_text",
    )
)

LOGGER = logging.getLogger("mobile_dev.slack_sdk")
LOGGER.addHandler(logging.NullHandler())
LOGGER.propagate = False


class Unavailable(Exception):
    """A safe explanation of an expected Slack or credential failure."""


class RateLimited(Unavailable):
    def __init__(self, delay):
        self.delay = delay
        super().__init__("Slack rate limited")


class MessageMissing(Unavailable):
    """Slack no longer exposes a previously confirmed message."""


class ContentRejected(Unavailable):
    """Slack explicitly rejected an oversized message; a short response may fit."""


class IdentityConflict(failures.InvariantViolation):
    """Slack confirmed credentials for a different configured actor or workspace."""


class Client:
    """A synchronous client owned by one caller; concurrent consumers use separate clients."""

    def __init__(self, config, *, web=None):
        self.config = config
        self.web = web if web is not None else WebClient(logger=LOGGER)
        self.verified = None
        self.actor: dict | None = None

    def _request(self, method, parameters) -> dict:
        try:
            data = getattr(self.web, method.replace(".", "_"))(**parameters).data
            if not isinstance(data, dict):
                raise Unavailable("Slack returned an unreadable API response")
            return data
        except errors.SlackApiError as error:
            response = error.response
            if not isinstance(response.data, dict):
                raise Unavailable("Slack returned an unreadable API response") from None
            code = response.get("error")
            if code in ("msg_too_long", "msg_blocks_too_long"):
                raise ContentRejected("Slack rejected an oversized message") from None
            if code == "message_not_found":
                raise MessageMissing("Previous Slack message unavailable; retry pending") from None
            if response.status_code == 429 or code in ("ratelimited", "rate_limited"):
                headers = {key.lower(): value for key, value in response.headers.items()}
                try:
                    delay = max(1, int(headers.get("retry-after", "1")))
                except (ValueError, TypeError):
                    delay = 1
                raise RateLimited(delay) from None
            if response.status_code in (401, 403):
                self.verified, self.actor = None, None
                raise Unavailable("Slack rejected credentials or permissions") from None
            if response.status_code >= 500 or response.status_code == 408:
                raise Unavailable("Slack API temporarily unavailable") from None
            if not isinstance(code, str):
                raise Unavailable("Slack returned an API error without a code") from None
            label = code if re.fullmatch(r"[a-z_]{1,100}", code) else "unknown"
            if code in INVALID_REQUEST_ERRORS:
                raise failures.InvariantViolation(
                    "Slack rejected a harness payload: " + label
                ) from None
            self.verified, self.actor = None, None
            raise Unavailable("Slack API rejected the request: " + label) from None
        except (OSError, http.client.HTTPException, json.JSONDecodeError):
            raise Unavailable("Slack transport temporarily unavailable") from None

    def _authorize(self):
        try:
            token = self.config.token_path.read_text().strip()
        except (OSError, UnicodeError):
            raise Unavailable("Slack credential unavailable; check the token file") from None
        if not 1 <= len(token) <= 4096 or not re.fullmatch(r"[A-Za-z0-9._~+/-]+={0,2}", token):
            raise Unavailable("Slack credential is invalid")
        digest = hashlib.sha256(token.encode()).hexdigest()
        if self.verified == digest:
            return
        self.verified, self.actor = None, None
        self.web.token = token
        actor = self._request("auth.test", {})
        if not all(
            isinstance(actor.get(key), str) and actor[key] for key in ("team_id", "user_id")
        ):
            raise Unavailable("Slack did not confirm its bot identity")
        if actor["team_id"] != self.config.team or actor["user_id"] != self.config.bot:
            raise IdentityConflict("Slack bot identity does not match its configured installation")
        self.verified, self.actor = digest, actor

    def identity(self):
        self._authorize()
        assert self.actor is not None
        return dict(self.actor)

    def call(self, method, **parameters):
        self._authorize()
        return self._request(method, parameters)

    def download_headers(self):
        self._authorize()
        assert self.web.token is not None
        return {"Authorization": "Bearer " + self.web.token}
