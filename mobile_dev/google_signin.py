"""Google Identity Services login and revocable, opaque browser sessions."""

import contextlib
import hashlib
import hmac
import os
import re
import secrets
import threading
import time
from urllib.parse import urlsplit

import cachecontrol
import requests
from google.auth import exceptions as google_errors
from google.auth.transport.requests import Request
from google.oauth2 import id_token

COOKIE = "__Host-mobile_dev_session"
CHALLENGE_COOKIE = "__Host-mobile_dev_login"
SESSION_SECONDS = 30 * 86400
OPAQUE = re.compile(r"[A-Za-z0-9_-]{43}")


class Rejected(Exception):
    def __init__(self, status=401):
        self.status = status
        super().__init__("Identity unavailable" if status == 503 else "Browser access denied")


def digest(value):
    return hashlib.sha256(value.encode("ascii")).hexdigest()


class Browser:
    def __init__(self, db, *, client_id, origin, domain):
        parsed = urlsplit(origin)
        local_http = (
            parsed.scheme == "http"
            and parsed.hostname in ("localhost", "127.0.0.1", "::1")
            and not os.environ.get("K_SERVICE")
        )
        if (
            not re.fullmatch(r"[A-Za-z0-9_-]+\.apps\.googleusercontent\.com", client_id)
            or (parsed.scheme != "https" and not local_http)
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.path
            or parsed.query
            or parsed.fragment
            or not re.fullmatch(r"[a-z0-9]+(?:[a-z0-9.-]*[a-z0-9])?", domain)
            or "." not in domain
        ):
            raise RuntimeError(
                "Configure Google web client ID, HTTPS public origin and work domain"
            )
        self.db, self.client_id, self.origin, self.domain = db, client_id, origin, domain
        self.secure = not local_http
        self.cookie_name = COOKIE if self.secure else "mobile_dev_session"
        self.challenge_cookie = CHALLENGE_COOKIE if self.secure else "mobile_dev_login"
        self.transport = Request(session=cachecontrol.CacheControl(requests.Session()))
        self.lock = threading.Lock()

    def google_request(self, url, method="GET", **kwargs):
        return self.transport(url, method=method, timeout=3, allow_redirects=False, **kwargs)

    def same_origin(self, headers):
        if headers.get("origin") != self.origin:
            raise Rejected(403)

    def begin(self, previous=""):
        nonce, now = secrets.token_urlsafe(32), time.time()
        with self.db.connect() as db:
            db.execute("DELETE FROM browser_challenges WHERE expires<=%s", (now,))
            db.execute("DELETE FROM browser_sessions WHERE expires<=%s", (now,))
            if OPAQUE.fullmatch(previous):
                db.execute(
                    "DELETE FROM browser_challenges WHERE token_hash=%s", (digest(previous),)
                )
            if (
                db.execute("SELECT COUNT(*) AS count FROM browser_challenges").fetchone()["count"]
                >= 5000
            ):
                raise Rejected(503)
            db.execute("INSERT INTO browser_challenges VALUES(%s,%s)", (digest(nonce), now + 300))
        return nonce

    def login(self, credential, nonce, cookie):
        if (
            not isinstance(credential, str)
            or not 1 <= len(credential) <= 8192
            or not isinstance(nonce, str)
            or not isinstance(cookie, str)
            or not OPAQUE.fullmatch(nonce)
            or not OPAQUE.fullmatch(cookie)
            or not hmac.compare_digest(nonce, cookie)
        ):
            raise Rejected()
        # Consume the browser-bound nonce once, including for failed verification.
        with self.db.connect() as db:
            row = db.execute(
                "DELETE FROM browser_challenges WHERE token_hash=%s RETURNING expires",
                (digest(nonce),),
            ).fetchone()
        if not row or row["expires"] <= time.time():
            raise Rejected()
        try:
            # Google's library verifies Google's signature, issuer, audience and expiry.
            with self.lock:
                claims = id_token.verify_oauth2_token(
                    credential, self.google_request, audience=self.client_id
                )
        except (google_errors.TransportError, requests.RequestException):
            raise Rejected(503) from None
        except (ValueError, TypeError, google_errors.GoogleAuthError):
            raise Rejected() from None
        if (
            claims.get("nonce") != nonce
            or claims.get("email_verified") is not True
            or claims.get("hd") != self.domain
            or not isinstance(claims.get("sub"), str)
            or not 1 <= len(claims["sub"]) <= 255
            or type(claims.get("exp")) is not int
            or type(claims.get("iat")) is not int
            or not 0 < claims["exp"] - claims["iat"] <= 3600
            or claims.get("aud") != self.client_id
            or not isinstance(claims.get("email"), str)
            or len(claims["email"]) > 254
            or not claims["email"].casefold().endswith("@" + self.domain)
        ):
            raise Rejected(403)
        return claims

    def issue(self, claims, previous=""):
        token, now = secrets.token_urlsafe(32), time.time()
        expires = now + SESSION_SECONDS
        account = claims["email"].casefold()
        revoked = []
        with self.db.connect() as db:
            db.execute("DELETE FROM browser_sessions WHERE expires<=%s", (now,))
            if OPAQUE.fullmatch(previous):
                revoked.append(digest(previous))
                db.execute("DELETE FROM browser_sessions WHERE token_hash=%s", (revoked[-1],))
            # Bound sessions retained for one identity without evicting another user.
            rows = db.execute(
                "SELECT token_hash FROM browser_sessions WHERE subject=%s ORDER BY expires DESC",
                (claims["sub"],),
            ).fetchall()
            for row in rows[19:]:
                revoked.append(row["token_hash"])
                db.execute("DELETE FROM browser_sessions WHERE token_hash=%s", (row["token_hash"],))
            db.execute(
                "INSERT INTO browser_sessions VALUES(%s,%s,%s,%s,%s)",
                (digest(token), claims["sub"], account, self.domain, expires),
            )
        return token, expires, revoked

    def session(self, token, *, connection=None):
        if not isinstance(token, str) or not OPAQUE.fullmatch(token):
            raise Rejected()
        transaction = (
            contextlib.nullcontext(connection) if connection is not None else self.db.read()
        )
        with transaction as db:
            assert db is not None
            row = db.execute(
                "SELECT * FROM browser_sessions WHERE token_hash=%s", (digest(token),)
            ).fetchone()
        if not row or row["expires"] <= time.time() or row["domain"] != self.domain:
            raise Rejected()
        return row

    def active(self, token_hash, *, connection=None):
        transaction = (
            contextlib.nullcontext(connection) if connection is not None else self.db.read()
        )
        with transaction as db:
            assert db is not None
            row = db.execute(
                "SELECT expires FROM browser_sessions WHERE token_hash=%s", (token_hash,)
            ).fetchone()
        return bool(row and row["expires"] > time.time())

    def logout(self, token):
        if isinstance(token, str) and OPAQUE.fullmatch(token):
            with self.db.connect() as db:
                db.execute("DELETE FROM browser_sessions WHERE token_hash=%s", (digest(token),))
