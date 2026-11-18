"""Coordinator-issued, short-lived read-only Google credentials for active agent jobs."""

import datetime
import os
import re
import threading
import time

import google.auth
import google.auth.exceptions
import google.auth.transport.requests
import httpx

SCOPES = (
    "https://www.googleapis.com/auth/logging.read",
    "https://www.googleapis.com/auth/devstorage.read_only",
)
LIFETIME = 900


class Unavailable(RuntimeError):
    """Safe operational error without upstream bodies or credentials."""


def from_env():
    account = os.environ.get("MOBILE_DEV_GOOGLE_AGENT_SERVICE_ACCOUNT", "")
    if not account:
        return None
    if not re.fullmatch(
        r"[a-z][a-z0-9-]{4,28}[a-z0-9]@[a-z0-9-]+\.iam\.gserviceaccount\.com", account
    ):
        raise RuntimeError("Invalid Google agent service account")
    return Broker(account)


class Broker:
    def __init__(self, account, *, credentials=None, transport=None):
        self.account, self.credentials, self.transport = account, credentials, transport
        self.lock = threading.Lock()

    def mint(self):
        url = (
            "https://iamcredentials.googleapis.com/v1/projects/-/serviceAccounts/"
            + self.account
            + ":generateAccessToken"
        )
        try:
            with self.lock:
                if self.credentials is None:
                    self.credentials, _ = google.auth.default(
                        scopes=["https://www.googleapis.com/auth/cloud-platform"]
                    )
                headers = {}
                self.credentials.before_request(
                    google.auth.transport.requests.Request(), "POST", url, headers
                )
            with httpx.Client(
                transport=self.transport, trust_env=False, timeout=20, follow_redirects=False
            ) as client:
                response = client.post(
                    url, headers=headers, json={"scope": list(SCOPES), "lifetime": f"{LIFETIME}s"}
                )
            if response.status_code != 200:
                raise Unavailable(
                    "Google job token request was rejected; check impersonation access"
                )
            body = response.json()
            return validate(
                {
                    "token": body.get("accessToken"),
                    "expires_at": body.get("expireTime"),
                    "service_account": self.account,
                }
            )
        except (google.auth.exceptions.GoogleAuthError, httpx.HTTPError):
            raise Unavailable("Google job authentication is temporarily unavailable") from None
        except (ValueError, TypeError, AttributeError):
            raise Unavailable("Google returned an invalid job credential") from None


def validate(value):
    """Validate both the coordinator's Google response and the worker's credential response."""
    try:
        token = value["token"]
        expiry = datetime.datetime.fromisoformat(value["expires_at"].replace("Z", "+00:00"))
        if (
            not isinstance(token, str)
            or not re.fullmatch(r"[A-Za-z0-9._~+/-]{1,4096}={0,2}", token)
            or expiry.tzinfo is None
            or not time.time() + 60 < expiry.timestamp() <= time.time() + LIFETIME + 60
        ):
            raise ValueError()
    except (KeyError, ValueError, TypeError, AttributeError):
        raise Unavailable("Invalid Google job credential") from None
    return value
