"""Private-app Linear OAuth client: verified app identity, memory-only access tokens."""

import argparse
import asyncio
import dataclasses
import hashlib
import json
import math
import os
import re
import time
from pathlib import Path

import httpx

from mobile_dev import linear, provider_sdk

SCOPES = ("read", "write", "app:mentionable", "app:assignable")


class APIError(Exception):
    """Sanitized provider failure, preserving SDK retry hints for durable scheduling."""

    def __init__(self, kind, *, retry_after=0):
        self.kind, self.retry_after = kind, retry_after
        super().__init__("Linear API " + kind)

    @property
    def retryable(self):
        return self.kind in (
            "unavailable",
            "rate_limited",
            "uncertain",
            "credential_unavailable",
            "credential_rejected",
            "unauthorized",
            "invalid_response",
            "rejected",
            "content_rejected",
            "not_found",
            "superseded",
        )


def retry_delay(response):
    value = response.headers.get("Retry-After", "60")
    return max(1, int(value)) if re.fullmatch(r"[0-9]{1,8}", value) else 60


@dataclasses.dataclass(frozen=True)
class Config:
    secret_path: Path
    client_id: str
    organization: str
    app_user: str | None

    @classmethod
    def from_env(cls, *, discover=False):
        path = os.environ.get("MOBILE_DEV_LINEAR_CLIENT_SECRET_PATH")
        if not path:
            return None
        return cls(
            Path(path),
            linear.configured_identifier(
                os.environ.get("MOBILE_DEV_LINEAR_CLIENT_ID"), client=True
            ),
            linear.configured_identifier(os.environ.get("MOBILE_DEV_LINEAR_ORGANIZATION_ID")),
            (
                None
                if discover and not os.environ.get("MOBILE_DEV_LINEAR_APP_USER_ID")
                else linear.configured_identifier(os.environ.get("MOBILE_DEV_LINEAR_APP_USER_ID"))
            ),
        )


class Client:
    """A synchronous client owned by one caller; concurrent consumers use separate clients."""

    def __init__(self, config, http, sdk):
        if sdk is None:
            raise RuntimeError("Linear requires the provider SDK process")
        self.config, self.http, self.sdk = config, http, sdk
        self._token = None
        self._expires = 0
        self._secret_hash = None
        self._identity = None

    def _invalidate(self):
        self._token = None
        self._expires = 0
        self._secret_hash = None
        self._identity = None

    def _authorize(self):
        try:
            secret = self.config.secret_path.read_text().strip()
        except (OSError, UnicodeError):
            self._invalidate()
            raise APIError("credential_unavailable") from None
        if not 16 <= len(secret) <= 4096 or re.search(r"[\s\x00-\x1f\x7f]", secret):
            self._invalidate()
            raise APIError("credential_unavailable")
        digest = hashlib.sha256(secret.encode()).hexdigest()
        if self._token and self._secret_hash == digest and time.monotonic() < self._expires:
            return self._token
        self._invalidate()
        try:
            response = self.http.post(
                "https://api.linear.app/oauth/token",
                data={
                    "grant_type": "client_credentials",
                    "client_id": self.config.client_id,
                    "client_secret": secret,
                    "scope": ",".join(SCOPES),
                },
                follow_redirects=False,
            )
        except httpx.HTTPError:
            raise APIError("unavailable") from None
        if response.status_code == 429:
            raise APIError("rate_limited", retry_after=retry_delay(response))
        if response.status_code in (400, 401, 403):
            raise APIError("credential_rejected")
        if response.status_code >= 500 or response.status_code == 408:
            raise APIError("unavailable")
        if response.status_code != 200:
            raise APIError("credential_rejected")
        try:
            payload = response.json()
        except ValueError:
            raise APIError("invalid_response") from None
        if not isinstance(payload, dict):
            raise APIError("invalid_response")
        token = payload.get("access_token")
        expires = payload.get("expires_in")
        scope = payload.get("scope")
        granted = scope.split() if isinstance(scope, str) else scope
        if (
            not isinstance(token, str)
            or not 20 <= len(token) <= 4096
            or not re.fullmatch(r"[A-Za-z0-9._~+/-]+=*", token)
            or not isinstance(payload.get("token_type"), str)
            or payload["token_type"].lower() != "bearer"
            or type(expires) is not int
            or not 120 <= expires <= 31 * 86400
            or not isinstance(granted, list)
            or any(not isinstance(x, str) for x in granted)
            or not set(SCOPES) <= set(granted)
        ):
            raise APIError("invalid_response")
        viewer = self._sdk("identity", token)
        if (
            not isinstance(viewer, dict)
            or type(viewer.get("app")) is not bool
            or type(viewer.get("active")) is not bool
            or not linear.identifier(viewer.get("id"))
            or not isinstance(viewer.get("organization"), dict)
            or not linear.identifier(viewer["organization"].get("id"))
        ):
            raise APIError("invalid_response")
        if (
            not viewer["app"]
            or self.config.app_user is not None
            and linear.identifier(viewer["id"]) != self.config.app_user
            or linear.identifier(viewer["organization"]["id"]) != self.config.organization
        ):
            raise APIError("identity_mismatch")
        if not viewer["active"]:
            raise APIError("credential_rejected")
        self._token, self._expires, self._secret_hash = (
            token,
            time.monotonic() + expires - 60,
            digest,
        )
        self._identity = {
            "organization": self.config.organization,
            "app_user": linear.identifier(viewer["id"]),
            "app": True,
            "active": True,
        }
        return token

    def identity(self):
        self._authorize()
        assert self._identity is not None
        return dict(self._identity)

    def _sdk(self, operation, token, **parameters):
        try:
            return self.sdk.call("linear." + operation, accessToken=token, **parameters)
        except provider_sdk.APIError as error:
            raise APIError(
                error.kind, retry_after=max(0, math.ceil(error.retry_at - time.time()))
            ) from None

    def _call(self, operation, **parameters):
        if self.config.app_user is None:
            raise APIError("identity_unconfigured")
        for attempt in range(2):
            token = self._authorize()
            try:
                return self._sdk(operation, token, **parameters)
            except APIError as error:
                if error.kind != "unauthorized" or attempt:
                    raise
                self._invalidate()
        raise APIError("unauthorized")

    def issue(self, identity):
        return self._call("issue", id=identity)

    def user(self, identity):
        return self._call("user", id=identity)

    def create_activity(self, session, content, *, not_after):
        return self._call(
            "create_activity",
            input={"agentSessionId": session, "content": content},
            notAfter=not_after,
        )

    def update_session(self, session, urls, *, not_after):
        return self._call(
            "update_session", id=session, input={"externalUrls": urls}, notAfter=not_after
        )


async def check_configuration(config):
    sdk = provider_sdk.Bridge()
    try:
        await sdk.start()
        with httpx.Client(follow_redirects=False) as http:
            return await asyncio.to_thread(Client(config, http, sdk).identity)
    finally:
        await sdk.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("check", "discover"))
    args = parser.parse_args()
    config = Config.from_env(discover=args.action == "discover")
    if config is None:
        raise SystemExit("Configure the external Linear client-secret file and app identities")
    try:
        print(json.dumps(asyncio.run(check_configuration(config))))
    except APIError as error:
        raise SystemExit(str(error)) from None


if __name__ == "__main__":
    main()
