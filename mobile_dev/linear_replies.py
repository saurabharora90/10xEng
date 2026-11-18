"""Durable native Linear activities; retries may create an occasional duplicate."""

import dataclasses
import hashlib
import json
import logging
import os
import re
import secrets
import time

from mobile_dev import failures, linear_client, provider_work, task_results

LOGGER = logging.getLogger(__name__)


@dataclasses.dataclass(frozen=True)
class Config:
    auth: linear_client.Config
    public_url: str

    @classmethod
    def from_env(cls):
        auth = linear_client.Config.from_env()
        url = os.environ.get("MOBILE_DEV_PUBLIC_URL", "").rstrip("/")
        if (
            auth is None
            or len(url) > 2048
            or not re.fullmatch(r"https://[A-Za-z0-9.-]+(?::[0-9]{1,5})?", url)
        ):
            raise RuntimeError("Configure Linear app credentials and the HTTPS dashboard URL")
        return cls(auth, url)


class Delivery:
    def __init__(self, db, config, client):
        self.db, self.config, self.client = db, config, client
        self.scope = config.auth.organization + ":" + config.auth.client_id

    def snapshot(self, connection, binding, row, *, compact=False):
        jobs = connection.execute(
            "SELECT DISTINCT j.id,j.state,j.result,j.created,j.rowid,j.result_revision,"
            "COALESCE(d.revision,-1) AS delivered_revision FROM linear_events e "
            "JOIN jobs j ON j.id=e.job LEFT JOIN linear_job_deliveries d "
            "ON d.organization=e.organization AND d.app=e.app AND d.native_session=e.native_session "
            "AND d.job=j.id WHERE e.organization=%s AND e.app=%s AND e.native_session=%s "
            "ORDER BY j.rowid",
            (binding["organization"], binding["app"], binding["native_session"]),
        ).fetchall()
        # Wait for native processes to stop before acknowledging a cancellation.
        if any(job["state"] == "cancelling" for job in jobs):
            return None
        # Never advance the cursor past an unfinished earlier turn.
        pending = next((job for job in jobs if job["rowid"] > row["response_rowid"]), None)
        finished = (
            pending
            if pending and pending["state"] in ("succeeded", "failed", "cancelled")
            else None
        )
        if finished is None:
            finished = next(
                (
                    job
                    for job in jobs
                    if job["rowid"] <= row["response_rowid"]
                    and job["state"] in ("succeeded", "failed", "cancelled")
                    and job["result_revision"] > job["delivered_revision"]
                ),
                None,
            )
        active = next((job for job in jobs if job["state"] == "running"), None)
        if active is None:
            active = next((job for job in jobs if job["state"] in ("assigned", "queued")), None)
        if active is None and pending and pending["state"] == "interrupted":
            active = pending
        latest = finished or active
        if latest is None:
            if not jobs and binding["stop_at"]:
                url = f"{self.config.public_url}/#session={binding['session']}"
                return {
                    "content": {
                        "type": "response",
                        "body": f"Your task was stopped before work started.\n[View session]({url})",
                    },
                    "externalUrls": [{"label": "View session", "url": url}],
                }, row["response_rowid"]
            return None
        outcome = task_results.load(connection, latest["id"], self.config.public_url)
        kind = "thought"
        if finished or outcome.state == "interrupted":
            kind = (
                "error"
                if outcome.state in ("failed", "interrupted")
                else "elicitation"
                if outcome.outcome == "needs_input"
                else "response"
            )
        text = outcome.text(completion=finished is not None, compact=compact)
        links = outcome.links()
        text += "".join(f"\n[{label}]({url})" for label, url in links)
        if outcome.footer():
            text += "\n\n" + outcome.footer()
        presentation = {
            "content": {"type": kind, "body": text},
            "externalUrls": [{"label": label, "url": url} for label, url in links],
        }
        if finished:
            presentation["completed_job"] = finished["id"]
            presentation["result_revision"] = finished["result_revision"]
        return presentation, max(finished["rowid"], row["response_rowid"]) if finished else row[
            "response_rowid"
        ]

    def claim(self, session):
        self.progress = False
        now, waiting = time.time(), []
        with self.db.connect(resource="linear-replies") as connection:
            connection.execute(
                "UPDATE linear_replies SET state='ready',lease='',retry_at=0,"
                "error='Delivery interrupted; retry pending' WHERE state='sending' AND deadline<=%s "
                "AND (organization,app,native_session) IN "
                "(SELECT organization,app,native_session FROM linear_sessions WHERE session=%s)",
                (now, session),
            )
            limit = connection.execute(
                "SELECT next_at FROM linear_delivery_limits WHERE scope=%s", (self.scope,)
            ).fetchone()
            if limit and limit["next_at"] > now:
                return provider_work.Deferred(limit["next_at"])
            bindings = connection.execute(
                "SELECT n.*,s.state AS session_state FROM linear_sessions n "
                "JOIN sessions s ON s.id=n.session WHERE n.organization=%s AND n.app=%s "
                "AND s.state<>'expired' AND n.session=%s ORDER BY s.created,n.native_session",
                (self.config.auth.organization, self.config.auth.client_id, session),
            ).fetchall()
            items = []
            for binding in bindings:
                key = (binding["organization"], binding["app"], binding["native_session"])
                connection.execute(
                    "INSERT INTO linear_replies(organization,app,native_session) VALUES(%s,%s,%s) "
                    "ON CONFLICT(organization,app,native_session) DO NOTHING",
                    key,
                )
                row = connection.execute(
                    "SELECT * FROM linear_replies WHERE organization=%s AND app=%s AND native_session=%s",
                    key,
                ).fetchone()
                items.append((binding, row, key))
            items.sort(key=lambda item: bool(item[1]["fingerprint"]))
            for binding, row, key in items:
                if row["state"] not in ("ready", "sending", "delivered"):
                    raise failures.InvariantViolation("Invalid Linear delivery state")
                if row["state"] == "sending":
                    waiting.append(row["deadline"])
                    continue
                if row["retry_at"] > now:
                    waiting.append(row["retry_at"])
                    continue
                snapshot = self.snapshot(connection, binding, row)
                if snapshot is None:
                    continue
                presentation, response_rowid = snapshot
                payload = json.dumps(presentation, sort_keys=True)
                visible = {
                    name: value
                    for name, value in presentation.items()
                    if name not in ("completed_job", "result_revision")
                }
                fingerprint = hashlib.sha256(
                    (str(response_rowid) + ":" + json.dumps(visible, sort_keys=True)).encode()
                ).hexdigest()
                fallback = ""
                if presentation.get("completed_job"):
                    outcome = task_results.load(
                        connection, presentation["completed_job"], self.config.public_url
                    )
                    if outcome.summary:
                        compact_snapshot = self.snapshot(connection, binding, row, compact=True)
                        if compact_snapshot is not None:
                            fallback = json.dumps(compact_snapshot[0], sort_keys=True)
                compact = row["compact_fingerprint"] == fingerprint
                if row["fingerprint"] == fingerprint:
                    self.progress = mark_delivered(connection, key, presentation) or self.progress
                    continue
                lease = secrets.token_urlsafe(24)
                connection.execute(
                    "UPDATE linear_replies SET state='sending',lease=%s,deadline=%s,error='' "
                    "WHERE organization=%s AND app=%s AND native_session=%s",
                    (lease, now + 60, *key),
                )
                return {
                    "key": key,
                    "lease": lease,
                    "payload": fallback if compact and fallback else payload,
                    "full_payload": payload,
                    "fallback": fallback,
                    "compact": compact,
                    "session": binding["session"],
                    "fingerprint": fingerprint,
                    "response_rowid": response_rowid,
                    "deadline": now + 60,
                }
        return provider_work.Deferred(min(waiting)) if waiting and not self.progress else None

    def finish(self, item, state, *, activity="", delay=0, error="", cooldown=False):
        with self.db.connect(resource="linear-replies") as connection:
            cursor = connection.execute(
                "UPDATE linear_replies SET state=%s,lease='',deadline=0,retry_at=%s,error=%s,"
                "activity=CASE WHEN %s='delivered' THEN %s ELSE activity END,"
                "response_rowid=CASE WHEN %s='delivered' THEN %s ELSE response_rowid END,"
                "fingerprint=CASE WHEN %s='delivered' THEN %s ELSE fingerprint END "
                "WHERE organization=%s AND app=%s AND native_session=%s AND state='sending' AND lease=%s",
                (
                    state,
                    time.time() + delay,
                    error,
                    state,
                    activity,
                    state,
                    item["response_rowid"],
                    state,
                    item["fingerprint"],
                    *item["key"],
                    item["lease"],
                ),
            )
            if cursor.rowcount != 1:
                return False
            if state == "delivered":
                mark_delivered(connection, item["key"], json.loads(item["payload"]))
            if cooldown:
                connection.execute(
                    "INSERT INTO linear_delivery_limits(scope,next_at) VALUES(%s,%s) "
                    "ON CONFLICT(scope) DO UPDATE SET next_at=GREATEST(linear_delivery_limits.next_at,excluded.next_at)",
                    (self.scope, time.time() + delay),
                )
        return True

    def current(self, item):
        with self.db.read() as connection:
            row = connection.execute(
                "SELECT * FROM linear_replies WHERE organization=%s AND app=%s AND native_session=%s",
                item["key"],
            ).fetchone()
            if (
                not row
                or row["state"] != "sending"
                or row["lease"] != item["lease"]
                or row["deadline"] <= time.time()
            ):
                return False
            binding = connection.execute(
                "SELECT n.*,s.state AS session_state FROM linear_sessions n JOIN sessions s ON s.id=n.session "
                "WHERE n.organization=%s AND n.app=%s AND n.native_session=%s",
                item["key"],
            ).fetchone()
            if not binding or binding["session_state"] == "expired":
                return False
            snapshot = self.snapshot(connection, binding, row)
            return bool(
                snapshot is not None
                and snapshot[1] == item["response_rowid"]
                and json.dumps(snapshot[0], sort_keys=True) == item["full_payload"]
            )

    def use_summary(self, item):
        if item["compact"] or not item["fallback"] or not self.current(item):
            return False
        with self.db.connect(resource="linear-replies") as connection:
            cursor = connection.execute(
                "UPDATE linear_replies SET compact_fingerprint=%s "
                "WHERE organization=%s AND app=%s AND native_session=%s "
                "AND state='sending' AND lease=%s AND deadline>%s",
                (item["fingerprint"], *item["key"], item["lease"], time.time()),
            )
            if cursor.rowcount != 1:
                return False
        item.update(payload=item["fallback"], compact=True)
        return True

    def step(self, session):
        item = self.claim(session)
        if isinstance(item, provider_work.Deferred):
            return item
        if item is None:
            return self.progress
        try:
            if not self.current(item):
                self.finish(item, "ready")
                return True
            payload = json.loads(item["payload"])
            try:
                result = self.client.update_session(
                    item["key"][2], payload["externalUrls"], not_after=item["deadline"]
                )
                if (
                    result.get("success") is True
                    and isinstance(result.get("sessionId"), str)
                    and result["sessionId"]
                    and result["sessionId"] != item["key"][2]
                ):
                    raise failures.InvariantViolation("Linear metadata session mismatch")
                if result != {"success": True, "sessionId": item["key"][2]}:
                    raise linear_client.APIError("invalid_response")
            except linear_client.APIError as error:
                if not error.retryable or error.kind in ("rate_limited", "superseded"):
                    raise
                LOGGER.warning("Linear optional metadata unavailable: kind=%s", error.kind)
            if not self.current(item):
                self.finish(item, "ready")
                return True
            try:
                result = self.client.create_activity(
                    item["key"][2], payload["content"], not_after=item["deadline"]
                )
            except linear_client.APIError as error:
                if error.kind != "content_rejected" or not self.use_summary(item):
                    raise
                payload = json.loads(item["payload"])
                result = self.client.create_activity(
                    item["key"][2], payload["content"], not_after=item["deadline"]
                )
            if (
                result.get("success") is not True
                or not isinstance(result.get("activityId"), str)
                or not result["activityId"]
            ):
                raise linear_client.APIError("invalid_response")
            self.finish(item, "delivered", activity=result["activityId"])
        except failures.InvariantViolation as error:
            self.finish(item, "ready", error=str(error))
            raise
        except linear_client.APIError as error:
            self.finish(
                item,
                "ready",
                delay=0
                if error.kind == "superseded"
                else max(1, error.retry_after)
                if error.kind == "rate_limited"
                else 30,
                error=str(error),
                cooldown=error.kind == "rate_limited",
            )
            if not error.retryable:
                raise
        return True


def status(db):
    with db.read() as connection:
        return connection.execute(
            "SELECT organization,app,native_session,activity,state,retry_at,error FROM linear_replies "
            "ORDER BY organization,app,native_session"
        ).fetchall()


def mark_delivered(connection, key, payload):
    job, revision = payload.get("completed_job"), payload.get("result_revision")
    if job is None:
        return False
    return bool(
        connection.execute(
            "INSERT INTO linear_job_deliveries(organization,app,native_session,job,revision) "
            "VALUES(%s,%s,%s,%s,%s) ON CONFLICT(organization,app,native_session,job) "
            "DO UPDATE SET revision=excluded.revision WHERE linear_job_deliveries.revision<excluded.revision",
            (*key, job, revision),
        ).rowcount
    )
