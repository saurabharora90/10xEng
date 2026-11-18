"""Browser identity and shared session authorization; worker authentication is independent."""

import contextlib
import dataclasses
import hmac
import os
import re
import time

from mobile_dev import google_signin, integrations, session_access, store

EMAIL = re.compile(r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]{1,64}@[A-Za-z0-9.-]{1,189}")
AuthError = google_signin.Rejected


def email(value):
    if not isinstance(value, str) or len(value) > 254 or not EMAIL.fullmatch(value):
        raise ValueError("A valid account email is required")
    return value.casefold()


@dataclasses.dataclass(frozen=True)
class Principal:
    email: str | None
    admin: bool
    expires: float
    session_hash: str = ""


class Access:
    def __init__(self, db, token, *, mode="token", admins=(), client_id="", origin="", domain=""):
        self.db, self.token, self.mode = db, token, mode
        self.admins = frozenset(email(value) for value in admins)
        self.google = None
        if mode == "google":
            self.google = google_signin.Browser(
                db, client_id=client_id, origin=origin, domain=domain
            )
            if not self.admins or any(not value.endswith("@" + domain) for value in self.admins):
                raise RuntimeError("Configure work-domain administrators")
        elif mode != "token" or not token.isascii() or len(token) < 24:
            raise RuntimeError("Configure Google sign-in or a local dashboard token")
        elif client_id or domain or self.admins:
            raise RuntimeError("Google settings require Google browser authentication")

    @classmethod
    def from_env(cls, db, token):
        def accounts(name):
            return [value.strip() for value in os.environ.get(name, "").split(",") if value.strip()]

        return cls(
            db,
            token,
            mode=os.environ.get("MOBILE_DEV_UI_AUTH", "token"),
            admins=accounts("MOBILE_DEV_GOOGLE_ADMINS"),
            client_id=os.environ.get("MOBILE_DEV_GOOGLE_CLIENT_ID", ""),
            origin=os.environ.get("MOBILE_DEV_PUBLIC_URL", ""),
            domain=os.environ.get("MOBILE_DEV_GOOGLE_DOMAIN", ""),
        )

    def allowed(self, account):
        return bool(self.google and account.endswith("@" + self.google.domain))

    def authenticate(self, headers, cookies, *, websocket=False, connection=None):
        if self.google is not None:
            row = self.google.session(
                cookies.get(self.google.cookie_name, ""), connection=connection
            )
            if not self.allowed(row["email"]):
                raise AuthError(403)
            return Principal(
                row["email"], row["email"] in self.admins, row["expires"], row["token_hash"]
            )
        credential = cookies.get("mobile_dev", "")
        if not websocket and headers.get("authorization"):
            credential = headers["authorization"].removeprefix("Bearer ")
        if not credential.isascii() or not hmac.compare_digest(credential, self.token):
            raise AuthError()
        return Principal(None, True, float("inf"))

    def permissions(self, principal, *, connection=None):
        if principal.expires <= time.time() or (
            principal.session_hash
            and self.google is not None
            and not self.google.active(principal.session_hash, connection=connection)
        ):
            return {}
        transaction = (
            contextlib.nullcontext(connection) if connection is not None else self.db.read()
        )
        with transaction as connection:
            assert connection is not None
            return session_access.permissions(connection, principal.email, admin=principal.admin)

    def session(self, principal, session, *, write=False, connection=None):
        permission = self.permissions(principal, connection=connection).get(session)
        return permission is not None and (not write or permission)

    def bind(self, alias, account):
        if not integrations.valid_actor(alias):
            raise ValueError("Use a configured provider actor identity")
        account = email(account) if account is not None else None
        if account is not None and self.mode == "google" and not self.allowed(account):
            raise ValueError("Account must be allowed by the browser configuration")
        with self.db.connect() as connection:
            if account is None:
                connection.execute("DELETE FROM identity_bindings WHERE alias=%s", (alias,))
                return
            connection.execute(
                "INSERT INTO identity_bindings VALUES(%s,%s) ON CONFLICT(alias) DO UPDATE SET email=excluded.email",
                (alias, account),
            )

    def grant(self, session, account, access):
        account = email(account)
        if self.mode == "google" and not self.allowed(account):
            raise ValueError("Account must be allowed by the browser configuration")
        if access not in ("read", "write", "deny", "remove"):
            raise ValueError("Choose read, write, deny or remove")
        with self.db.connect() as connection:
            if not connection.execute("SELECT 1 FROM sessions WHERE id=%s", (session,)).fetchone():
                raise store.Conflict("Session missing")
            if access == "remove":
                connection.execute(
                    "DELETE FROM session_grants WHERE session=%s AND email=%s", (session, account)
                )
            else:
                connection.execute(
                    "INSERT INTO session_grants VALUES(%s,%s,%s) ON CONFLICT(session,email) DO UPDATE SET access=excluded.access",
                    (session, account, access),
                )
