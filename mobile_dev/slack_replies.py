"""Durable Slack status delivery with fenced claims and SDK delivery and occasional duplicate retries."""

import dataclasses
import hashlib
import json
import os
import re
import secrets
import time
from pathlib import Path
from urllib.parse import urlsplit

from mobile_dev import failures, provider_work, slack, slack_api, task_results


@dataclasses.dataclass(frozen=True)
class Config:
    token_path: Path
    team: str
    app: str
    bot: str
    public_url: str

    @classmethod
    def from_env(cls):
        values = [
            os.environ.get("MOBILE_DEV_SLACK_" + k, "")
            for k in ("TEAM_ID", "APP_ID", "BOT_USER_ID")
        ]
        url = os.environ.get("MOBILE_DEV_PUBLIC_URL", "").rstrip("/")
        parsed = urlsplit(url)
        if (
            any(not re.fullmatch(slack.ID, x) for x in values)
            or parsed.scheme != "https"
            or not parsed.hostname
            or len(url) > 2048
            or not re.fullmatch(r"https://[A-Za-z0-9.-]+(?::[0-9]{1,5})?", url)
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
            or parsed.path not in ("", "/")
            or not os.environ.get("MOBILE_DEV_SLACK_BOT_TOKEN_PATH")
        ):
            raise RuntimeError("Configure Slack reply identity, token file and HTTPS public URL")
        return cls(
            Path(os.environ["MOBILE_DEV_SLACK_BOT_TOKEN_PATH"]),
            values[0],
            values[1],
            values[2],
            url,
        )


class Delivery:
    def __init__(self, db, config, client):
        self.db, self.config, self.client = db, config, client
        self.sync_next = False

    def agent_status(self, db, session):
        latest = db.execute(
            "SELECT j.*,s.state AS session_state,s.source,s.title,c.state AS delivery_state,"
            "j.cancel_requested AS stop_requested "
            "FROM jobs j JOIN sessions s ON s.id=j.session "
            "LEFT JOIN slack_completions c ON c.job=j.id "
            "WHERE s.id=%s AND j.request_key LIKE %s ORDER BY j.rowid DESC LIMIT 1",
            (session, f"slack:{self.config.team}:{self.config.app}:%"),
        ).fetchone()
        if not latest:
            return None
        if db.execute(
            "SELECT 1 FROM jobs j WHERE session=%s AND (state IN "
            "('running','cancelling','interrupted') OR (state IN ('queued','assigned') AND %s='open')) LIMIT 1",
            (session, latest["session_state"]),
        ).fetchone():
            status = "processing"
        elif latest["session_state"] != "open":
            status = "closed"
        elif latest["state"] in ("cancelling", "cancelled") or latest["stop_requested"]:
            status = "active"
        elif latest["delivery_state"] != "delivered":
            return None  # Publish the final response before signaling completion to Slack.
        else:
            status = "suspended" if latest["summary_outcome"] == "needs_input" else "active"
        parts = latest["source"].split(":")
        if (
            len(parts) != 4
            or parts[1] != self.config.team
            or not re.fullmatch(slack.ID, parts[2])
            or not re.fullmatch(slack.TIMESTAMP, parts[3])
        ):
            return None
        return {
            "channel_id": parts[2],
            "thread_ts": parts[3],
            "status": status,
            "title": latest["title"][:200],
        }

    def sync_session(self, session):
        """Idempotent native loading/Stop state, independently retriable from message sends."""
        now = time.time()
        scope = self.config.team + ":" + self.config.app + ":agents"
        with self.db.connect(resource="slack-replies") as db:
            limit = db.execute(
                "SELECT next_at FROM slack_delivery_limits WHERE scope=%s", (scope,)
            ).fetchone()
            if limit and limit["next_at"] > now:
                return provider_work.Deferred(limit["next_at"])
            item = None
            waiting = []
            rows = db.execute(
                "SELECT * FROM slack_agent_sessions WHERE session=%s",
                (session,),
            ).fetchall()
            for row in rows:
                available = max(row["retry_at"], row["deadline"])
                if available > now:
                    waiting.append(available)
                    continue
                payload = self.agent_status(db, row["session"])
                if payload is None:
                    continue
                if row["status"] == payload["status"]:
                    if payload["status"] != "processing":
                        continue
                    refresh_at = row["refreshed"] + 1800
                    if refresh_at > now:
                        waiting.append(refresh_at)
                        continue
                lease = secrets.token_urlsafe(24)
                db.execute(
                    "UPDATE slack_agent_sessions SET status='',lease=%s,deadline=%s WHERE session=%s",
                    (lease, now + 60, row["session"]),
                )
                item = (row["session"], lease, payload)
                break
        if item is None:
            return provider_work.Deferred(min(waiting)) if waiting else False
        session, lease, payload = item
        delay, error, limited = 0, "", False
        conflict = None
        try:
            self.client.identity()
            with self.db.read() as db:
                current = db.execute(
                    "SELECT lease,deadline FROM slack_agent_sessions WHERE session=%s", (session,)
                ).fetchone()
                if (
                    not current
                    or current["lease"] != lease
                    or current["deadline"] <= time.time()
                    or self.agent_status(db, session) != payload
                ):
                    return True
            result = self.client.call("agents.sessions.setStatus", **payload)
            if "agent_status" in result:
                acknowledged = result["agent_status"]
                if acknowledged not in ("active", "processing", "suspended", "closed"):
                    raise slack_api.Unavailable(
                        "Slack returned an invalid agent status acknowledgement"
                    )
                if acknowledged != payload["status"]:
                    raise failures.InvariantViolation(
                        f"Slack agent status mismatch: requested {payload['status']}, received {acknowledged}"
                    )
            if result.get("warning") == "missing_agent_session_stopped_event_subscription":
                raise slack_api.Unavailable(
                    "Subscribe to agent_session_stopped to enable the native Stop button"
                )
        except slack_api.RateLimited as exc:
            delay, error = exc.delay, "Slack rate limited"
            limited = True
        except failures.InvariantViolation as exc:
            error, conflict = str(exc), exc
        except slack_api.Unavailable as exc:
            delay, error = 60, str(exc)
        with self.db.connect(resource="slack-replies") as db:
            updated = db.execute(
                "UPDATE slack_agent_sessions SET lease='',deadline=0,retry_at=%s,error=%s,"
                "status=CASE WHEN %s='' THEN %s ELSE '' END,"
                "refreshed=CASE WHEN %s='' THEN %s ELSE refreshed END "
                "WHERE session=%s AND lease=%s",
                (
                    time.time() + delay,
                    error,
                    error,
                    payload["status"],
                    error,
                    time.time(),
                    session,
                    lease,
                ),
            )
            if conflict is not None and updated.rowcount:
                self.db.add_event(db, session, "Slack native invariant failed: " + error)
            if limited:
                db.execute(
                    "INSERT INTO slack_delivery_limits(scope,next_at) VALUES(%s,%s) "
                    "ON CONFLICT(scope) DO UPDATE SET next_at=GREATEST(slack_delivery_limits.next_at,excluded.next_at)",
                    (scope, time.time() + delay),
                )
        if conflict is not None:
            raise conflict
        return True

    def poll(self, session):
        self.sync_next = not self.sync_next
        first, second = (
            (self.sync_session, self.step) if self.sync_next else (self.step, self.sync_session)
        )
        results = [first(session)]
        if results[0] is True:
            return True
        results.append(second(session))
        if results[1] is True:
            return True
        waits = [result.until for result in results if isinstance(result, provider_work.Deferred)]
        return provider_work.Deferred(min(waits)) if waits else False

    def message_blocks(self, text, links, *, heading=""):
        blocks = [
            {
                "type": "header" if heading else "section",
                "text": {"type": "plain_text", "text": heading or text},
            }
        ]
        if heading and text:
            blocks.append({"type": "markdown", "text": text})
        elements = [
            {
                "type": "button",
                "text": {"type": "plain_text", "text": label},
                "url": url,
                "action_id": action,
            }
            for label, url, action in links
        ]
        for element in elements:
            if element["action_id"] == "mobile_dev_open_pr":
                element["style"] = "primary"
        if elements:
            blocks.append({"type": "actions", "elements": elements})
        return blocks

    def claim(self, session):
        now = time.time()
        waiting = []
        prefix = f"slack:{self.config.team}:{self.config.app}:"
        with self.db.connect(resource="slack-replies") as db:
            for table in ("slack_replies", "slack_completions"):
                db.execute(
                    f"UPDATE {table} SET state='ready', "
                    "error='Delivery lease expired',lease='' WHERE state='sending' AND deadline<=%s "
                    "AND job IN (SELECT id FROM jobs WHERE session=%s)",
                    (now, session),
                )
            limit = db.execute(
                "SELECT next_at FROM slack_delivery_limits WHERE scope=%s",
                (self.config.team + ":" + self.config.app,),
            ).fetchone()
            if limit and limit["next_at"] > now:
                return provider_work.Deferred(limit["next_at"])
            query = (
                "SELECT j.rowid,j.id,j.session,j.state,j.result,j.worker,s.source,s.state AS session_state,l.pr_url "
                "FROM jobs j JOIN sessions s ON s.id=j.session "
                "LEFT JOIN session_lifecycle l ON l.session=j.session "
                "WHERE j.request_key LIKE %s AND s.source LIKE %s AND s.state<>'expired' "
                "AND j.session=%s "
            )
            rows = db.execute(
                query + "ORDER BY j.rowid",
                (
                    prefix + "%",
                    f"slack:{self.config.team}:%",
                    session,
                ),
            ).fetchall()
            for job in rows:
                parts = job["source"].split(":")
                if (
                    len(parts) != 4
                    or not re.fullmatch(slack.ID, parts[2])
                    or not re.fullmatch(slack.TIMESTAMP, parts[3])
                ):
                    continue
                for phase in ("status", "completion"):
                    if phase == "completion" and job["state"] not in (
                        "succeeded",
                        "failed",
                        "cancelled",
                    ):
                        continue
                    item = self.claim_reply(db, job, phase, parts[2], parts[3], now)
                    if isinstance(item, provider_work.Deferred):
                        waiting.append(item.until)
                    elif item is not None:
                        return item
        return provider_work.Deferred(min(waiting)) if waiting else None

    def presentation(self, db, job, phase, outcome, *, compact=False):
        text = outcome.text(completion=phase == "completion", compact=compact)
        if phase == "completion" and job["state"] == "failed":
            error = db.execute(
                "SELECT error FROM slack_inputs WHERE job=%s", (job["id"],)
            ).fetchone()
            if error and error["error"]:
                text += " " + error["error"]
        actions = {
            "View PR": "mobile_dev_open_pr",
            "View recording": "mobile_dev_open_recording",
        }
        links = (
            [(label, url, actions[label]) for label, url in outcome.links() if label in actions]
            if phase == "completion"
            else []
        )
        heading = ""
        body = text
        if phase == "completion":
            status = outcome.text()
            icon = (
                "✅"
                if job["state"] == "succeeded" and outcome.outcome == "completed"
                else "💬"
                if job["state"] == "succeeded" and outcome.outcome == "needs_input"
                else "⏹"
                if job["state"] == "cancelled"
                else "⚠️"
            )
            heading = f"{icon} {status.rstrip('.')}"
            body = text.removeprefix(status)
            body = body[2:] if body.startswith("\n\n") else body.removeprefix(" ")
        text += "".join(f"\n{label}: {url}" for label, url, _ in links)
        text += f"\nView session: {outcome.session_url}"
        blocks = self.message_blocks(
            body,
            links,
            heading=heading,
        )
        footer = f"↗ <{outcome.session_url}|View session>"
        if outcome.preview_available:
            footer += " · Try the installed changes in the live simulator."
        blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text": footer}]})
        return {"text": text[:3000], "blocks": blocks}

    def claim_reply(self, db, job, phase, channel, thread, now):
        table = reply_table(phase)
        terminal = job["state"] in ("succeeded", "failed", "cancelled")
        if phase == "status" and terminal:
            return None
        db.execute(
            f"INSERT INTO {table}(job,channel) VALUES(%s,%s) ON CONFLICT(job) DO NOTHING",
            (job["id"], channel),
        )
        row = db.execute(f"SELECT * FROM {table} WHERE job=%s", (job["id"],)).fetchone()
        if row["state"] not in ("ready", "sending", "delivered"):
            raise failures.InvariantViolation("Invalid Slack delivery state")
        if row["state"] == "sending":
            return provider_work.Deferred(row["deadline"])
        if row["retry_at"] > now:
            return provider_work.Deferred(row["retry_at"])
        if phase == "completion":
            original = db.execute(
                "SELECT * FROM slack_replies WHERE job=%s", (job["id"],)
            ).fetchone()
            if original and original["state"] == "sending":
                return provider_work.Deferred(original["deadline"])
            if original and original["message_ts"] and not row["message_ts"]:
                db.execute(
                    "UPDATE slack_completions SET message_ts=%s WHERE job=%s",
                    (original["message_ts"], job["id"]),
                )
                row = dict(row, message_ts=original["message_ts"])
        outcome = task_results.load(db, job["id"], self.config.public_url)
        presentation = self.presentation(db, job, phase, outcome)
        fingerprint = hashlib.sha256(json.dumps(presentation, sort_keys=True).encode()).hexdigest()
        compact = phase == "completion" and row["compact_fingerprint"] == fingerprint
        fallback = (
            self.presentation(db, job, phase, outcome, compact=True)
            if phase == "completion" and outcome.summary
            else None
        )
        if compact and fallback:
            presentation = fallback
        db.execute(
            "INSERT INTO slack_agent_sessions(session) VALUES(%s) ON CONFLICT DO NOTHING",
            (job["session"],),
        )
        if row["fingerprint"] == fingerprint:
            return None
        lease = secrets.token_urlsafe(24)
        db.execute(
            f"UPDATE {table} SET state='sending',lease=%s,deadline=%s,error='' WHERE job=%s",
            (lease, now + 60, job["id"]),
        )
        return {
            "job": job["id"],
            "phase": phase,
            "session": job["session"],
            "channel": channel,
            "thread_ts": thread,
            "message_ts": row["message_ts"],
            **presentation,
            "fallback": fallback,
            "compact": compact,
            "fingerprint": fingerprint,
            "lease": lease,
        }

    def use_summary(self, item):
        if item["compact"] or item["fallback"] is None:
            return False
        with self.db.connect(resource="slack-replies") as db:
            cursor = db.execute(
                "UPDATE slack_completions SET compact_fingerprint=%s "
                "WHERE job=%s AND state='sending' AND lease=%s AND deadline>%s "
                "AND EXISTS(SELECT 1 FROM jobs j JOIN sessions s ON s.id=j.session "
                "WHERE j.id=slack_completions.job AND s.state<>'expired')",
                (item["fingerprint"], item["job"], item["lease"], time.time()),
            )
            if cursor.rowcount != 1:
                return False
        item.update(item["fallback"], compact=True)
        return True

    def finish(self, item, state, *, timestamp=None, delay=0, error="", limited=False):
        table = reply_table(item.get("phase", "status"))
        with self.db.connect(resource="slack-replies") as db:
            row = db.execute(f"SELECT * FROM {table} WHERE job=%s", (item["job"],)).fetchone()
            if not row or row["state"] != "sending" or row["lease"] != item["lease"]:
                return False
            if timestamp == "" and item["message_ts"]:
                # Both phases can refer to the same status card. Retire that
                # confirmed-missing reference together so completion can post anew.
                for related in ("slack_replies", "slack_completions"):
                    db.execute(
                        f"UPDATE {related} SET message_ts='' WHERE job=%s AND message_ts=%s",
                        (item["job"], item["message_ts"]),
                    )
            db.execute(
                f"UPDATE {table} SET state=%s,lease='',retry_at=%s,error=%s,message_ts=%s,fingerprint=%s WHERE job=%s",
                (
                    state,
                    time.time() + delay,
                    error,
                    row["message_ts"] if timestamp is None else timestamp,
                    item["fingerprint"] if state == "delivered" else row["fingerprint"],
                    item["job"],
                ),
            )
            if limited:
                db.execute(
                    "INSERT INTO slack_delivery_limits(scope,next_at) VALUES(%s,%s) "
                    "ON CONFLICT(scope) DO UPDATE SET next_at=GREATEST(slack_delivery_limits.next_at,excluded.next_at)",
                    (self.config.team + ":" + self.config.app, time.time() + delay),
                )
        return True

    def step(self, session):
        item = self.claim(session)
        if isinstance(item, provider_work.Deferred):
            return item
        if item is None:
            return False
        updating = bool(item["message_ts"])
        try:
            self.client.identity()
            with self.db.read() as db:
                current = db.execute(
                    f"SELECT r.state,r.lease,r.deadline,s.state AS session_state FROM {reply_table(item['phase'])} r "
                    "JOIN jobs j ON j.id=r.job JOIN sessions s ON s.id=j.session WHERE r.job=%s",
                    (item["job"],),
                ).fetchone()
                if (
                    not current
                    or current["state"] != "sending"
                    or current["lease"] != item["lease"]
                    or current["deadline"] <= time.time()
                    or current["session_state"] == "expired"
                ):
                    return True
            payload = {"channel": item["channel"], "text": item["text"], "blocks": item["blocks"]}
            if updating:
                payload["ts"] = item["message_ts"]
            else:
                payload.update(
                    thread_ts=item["thread_ts"],
                    mrkdwn=False,
                    unfurl_links=False,
                    unfurl_media=False,
                )
            try:
                result = self.client.call(
                    "chat.update" if updating else "chat.postMessage", **payload
                )
            except slack_api.ContentRejected:
                if not self.use_summary(item):
                    raise
                payload.update(text=item["text"], blocks=item["blocks"])
                result = self.client.call(
                    "chat.update" if updating else "chat.postMessage", **payload
                )
            timestamp, channel = result.get("ts"), result.get("channel")
            if isinstance(channel, str) and channel and channel != item["channel"]:
                raise failures.InvariantViolation("Slack acknowledged a different delivery channel")
            if (
                updating
                and isinstance(timestamp, str)
                and timestamp
                and timestamp != item["message_ts"]
            ):
                raise failures.InvariantViolation("Slack acknowledged a different delivery message")
            if (
                not isinstance(timestamp, str)
                or not re.fullmatch(slack.TIMESTAMP, timestamp)
                or channel != item["channel"]
            ):
                raise slack_api.Unavailable("Slack delivery was not confirmed")
            self.finish(item, "delivered", timestamp=timestamp)
        except slack_api.RateLimited as error:
            self.finish(item, "ready", delay=error.delay, error=str(error), limited=True)
        except slack_api.MessageMissing as error:
            self.finish(item, "ready", timestamp="", delay=1, error=str(error))
        except slack_api.Unavailable as error:
            self.finish(item, "ready", delay=30, error=str(error))
        except failures.InvariantViolation as error:
            if self.finish(item, "ready", error=str(error)):
                with self.db.connect() as connection:
                    self.db.add_event(
                        connection,
                        item["session"],
                        "Slack reply invariant failed: " + str(error),
                        item["job"],
                    )
            raise
        return True


def reply_table(phase):
    return {"status": "slack_replies", "completion": "slack_completions"}[phase]


def status(db):
    with db.read() as connection:
        return [
            dict(row, phase=phase)
            for phase in ("status", "completion")
            for row in connection.execute(
                f"SELECT job,channel,message_ts,state,retry_at,error FROM {reply_table(phase)} ORDER BY job"
            )
        ]
