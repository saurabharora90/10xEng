"""Per-Mac bearer authentication shared by worker HTTP and preview connections."""

import re

from mobile_dev import device_credentials


class AuthenticationError(Exception):
    """Credential-safe rejection suitable for HTTP or WebSocket authorization."""


class WorkerAuth:
    def __init__(self, db):
        self.db = db

    def authenticate(self, authorization, *, connection=None):
        if not isinstance(authorization, str) or not authorization.startswith("Bearer "):
            raise AuthenticationError("Device authentication required")
        try:
            return device_credentials.authenticate(
                self.db, authorization.removeprefix("Bearer "), connection=connection
            )
        except device_credentials.Rejected:
            raise AuthenticationError("Device authentication required") from None

    def bind(self, principal, claimed):
        if (
            not isinstance(claimed, str)
            or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", claimed)
            or claimed != principal["worker"]
        ):
            raise AuthenticationError("Device identity does not match the worker")

    def authorize(self, authorization, claimed, *, connection=None):
        principal = self.authenticate(authorization, connection=connection)
        self.bind(principal, claimed)
