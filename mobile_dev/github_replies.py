"""Durable GitHub replies; SDK retries may produce an occasional duplicate comment."""

import hashlib
import logging
import time
import uuid

from mobile_dev import (
    failures,
    github_repository,
    github_sessions,
    provider_work,
    task_results,
)

LOGGER = logging.getLogger(__name__)


class Delivery:
    def __init__(self, db, app, public_url):
        self.db, self.app, self.public_url = db, app, public_url

    @staticmethod
    def render(result, *, compact=False):
        text = result.text(completion=True, compact=compact)
        text += "\n\n" + " · ".join(f"[{label}]({url})" for label, url in result.links())
        if result.footer():
            text += "\n\n" + result.footer()
        return text, hashlib.sha256(text.encode()).hexdigest()

    def claim(self, session):
        now, waiting = time.time(), []
        with self.db.connect(resource="github-replies") as connection:
            connection.execute(
                "UPDATE github_requests SET state='ready',lease='' "
                "WHERE state='sending' AND deadline<=%s "
                "AND job IN (SELECT id FROM jobs WHERE session=%s)",
                (now, session),
            )
            rows = connection.execute(
                "SELECT r.* FROM github_requests r JOIN jobs j ON j.id=r.job "
                "JOIN sessions s ON s.id=j.session WHERE s.state<>'expired' "
                "AND j.session=%s ORDER BY j.rowid",
                (session,),
            ).fetchall()
            for row in rows:
                if row["state"] not in ("ready", "sending", "delivered"):
                    raise failures.InvariantViolation("Invalid GitHub delivery state")
                if row["state"] == "sending":
                    waiting.append(row["deadline"])
                    continue
                if row["retry_at"] > now:
                    waiting.append(row["retry_at"])
                    continue
                association = github_sessions.resolve(
                    connection, self.app.config.repository, row["pr"]
                )
                if association["session"] != session:
                    raise failures.InvariantViolation(
                        "GitHub reply conflicts with its session association"
                    )
                result = task_results.load(connection, row["job"], self.public_url)
                text, fingerprint = self.render(result)
                fallback = self.render(result, compact=True)[0] if result.summary else ""
                compact = row["compact_fingerprint"] == fingerprint
                if compact and fallback:
                    text = fallback
                if row["state"] == "delivered" and row["fingerprint"] == fingerprint:
                    continue
                lease = uuid.uuid4().hex
                connection.execute(
                    "UPDATE github_requests SET state='sending',lease=%s,deadline=%s WHERE job=%s",
                    (lease, now + 60, row["job"]),
                )
                return dict(
                    row,
                    text=text,
                    fingerprint=fingerprint,
                    fallback=fallback,
                    compact=compact,
                    lease=lease,
                    deadline=now + 60,
                )
        return provider_work.Deferred(min(waiting)) if waiting else None

    def current(self, item):
        with self.db.read() as connection:
            row = connection.execute(
                "SELECT r.state,r.lease,r.deadline,s.state AS session_state "
                "FROM github_requests r JOIN jobs j ON j.id=r.job "
                "JOIN sessions s ON s.id=j.session WHERE r.job=%s",
                (item["job"],),
            ).fetchone()
            return bool(
                row
                and row["state"] == "sending"
                and row["lease"] == item["lease"]
                and row["deadline"] > time.time()
                and row["session_state"] != "expired"
                and self.render(task_results.load(connection, item["job"], self.public_url))[1]
                == item["fingerprint"]
            )

    def finish(self, item, state, comment, error="", *, invariant=False, retry_at=0):
        with self.db.connect(resource="github-replies") as connection:
            updated = connection.execute(
                "UPDATE github_requests SET state=%s,comment=%s,lease='',deadline=0,retry_at=%s,"
                "error=%s,fingerprint=CASE WHEN %s='delivered' THEN %s ELSE fingerprint END "
                "WHERE job=%s AND lease=%s",
                (
                    state,
                    comment,
                    retry_at or (time.time() + 30 if error and not invariant else 0),
                    error,
                    state,
                    item["fingerprint"],
                    item["job"],
                    item["lease"],
                ),
            )
            if invariant and updated.rowcount:
                session = connection.execute(
                    "SELECT session FROM jobs WHERE id=%s", (item["job"],)
                ).fetchone()["session"]
                self.db.add_event(
                    connection, session, "GitHub reply invariant failed: " + error, item["job"]
                )

    def use_summary(self, item):
        if item["compact"] or not item["fallback"] or not self.current(item):
            return False
        with self.db.connect(resource="github-replies") as connection:
            cursor = connection.execute(
                "UPDATE github_requests SET compact_fingerprint=%s "
                "WHERE job=%s AND state='sending' AND lease=%s AND deadline>%s",
                (item["fingerprint"], item["job"], item["lease"], time.time()),
            )
            if cursor.rowcount != 1:
                return False
        item.update(text=item["fallback"], compact=True)
        return True

    def send(self, item):
        if item["comment"]:
            return self.app.request(
                "update_comment",
                id=item["comment"],
                body=item["text"],
                inline=bool(item["thread"]),
                not_after=item["deadline"],
            )
        return self.app.request(
            "create_comment",
            number=item["pr"],
            body=item["text"],
            thread=item["thread"],
            not_after=item["deadline"],
        )

    def step(self, session):
        item = self.claim(session)
        if isinstance(item, provider_work.Deferred):
            return item
        if item is None:
            return False
        comment = item["comment"]
        try:
            if not self.current(item):
                self.finish(item, "ready", comment)
                return True
            try:
                result = self.send(item)
            except github_repository.GitHubContentRejected:
                if not self.use_summary(item):
                    raise
                result = self.send(item)
            if not isinstance(result, dict):
                raise github_repository.GitHubUnavailable("GitHub reply was not confirmed")
            identity = result.get("user")
            if (
                isinstance(identity, dict)
                and isinstance(identity.get("login"), str)
                and identity["login"]
                and identity["login"] != self.app.config.bot_login
            ):
                raise failures.InvariantViolation("GitHub acknowledged an unexpected bot identity")
            if (
                comment
                and type(result.get("id")) is int
                and result["id"] > 0
                and result["id"] != comment
            ):
                raise failures.InvariantViolation("GitHub acknowledged a different comment")
            if (
                type(result.get("id")) is not int
                or result["id"] <= 0
                or not isinstance(identity, dict)
                or not identity.get("login")
                or result.get("body") != item["text"]
            ):
                raise github_repository.GitHubUnavailable("GitHub reply was not confirmed")
            self.finish(item, "delivered", result["id"])
        except failures.InvariantViolation as error:
            self.finish(item, "ready", comment, str(error), invariant=True)
            raise
        except github_repository.GitHubSuperseded:
            self.finish(item, "ready", comment)
        except github_repository.GitHubNotFound:
            self.finish(item, "ready", 0, "GitHub comment or destination unavailable")
        except github_repository.GitHubAppError as error:
            LOGGER.warning("GitHub reply remains pending: error=%s", type(error).__name__)
            self.finish(
                item,
                "ready",
                comment,
                str(error),
                retry_at=error.retry_at
                if isinstance(error, github_repository.GitHubRateLimited)
                else 0,
            )
        return True


def status(db, job=None):
    with db.read() as connection:
        return connection.execute(
            "SELECT r.job,j.session,r.pr,r.thread,r.comment,r.state,r.retry_at,r.error "
            "FROM github_requests r JOIN jobs j ON j.id=r.job "
            "WHERE (%s::text IS NULL OR r.job=%s) ORDER BY j.rowid DESC LIMIT 20",
            (job, job),
        ).fetchall()
