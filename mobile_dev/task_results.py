"""Provider-neutral task summaries and links from coordinator-confirmed artifacts."""

import dataclasses
import json
import re

from mobile_dev import repository_config

STATUS = {
    "queued": "Finding an available Mac to pick your task. Will update when started",
    "assigned": "Assigned to a Mac; waiting to start.",
    "running": "Working on your task...",
    "succeeded": "Task finished.",
    "failed": "Your task failed.",
    "cancelled": "Your task was stopped.",
    "cancelling": "Stopping your task…",
    "interrupted": "Your task was interrupted and needs recovery.",
}
RUNNING_FOOTER = (
    "Follow live progress in the session. The simulator becomes available after testing."
)
PREVIEW_FOOTER = "Try the installed changes in the session’s live simulator."
SUMMARY_NOTICE = (
    "Showing a summary because the full response couldn’t be posted here. "
    "View session for full details."
)


def clean_summary(value):
    """Reject malformed/model-generated links and credential-shaped output; never use raw logs."""
    if not isinstance(value, str):
        return ""
    text = " ".join(value.split())
    if (
        any(ord(c) < 32 for c in text)
        or not 1 <= len(text) <= 900
        or re.search(
            r"https?://|www\.|<[^>]+>|(?:sk-ant-|xox[baprs]-|gh[pousr]_|ghs_|mdw_|mde_)", text
        )
    ):
        return ""
    return text


@dataclasses.dataclass(frozen=True)
class Result:
    state: str
    summary: str
    session_url: str
    pr_url: str = ""
    recording_url: str = ""
    preview_available: bool = False
    outcome: str = ""
    response: str = ""

    def text(self, *, completion=False, compact=False):
        text = STATUS[self.state]
        if self.state == "succeeded":
            text = {
                "completed": "Completed.",
                "needs_input": "Needs your input.",
                "incomplete": "Work incomplete.",
            }.get(self.outcome, text)
        if completion and self.state in ("succeeded", "failed"):
            answer = (
                clean_summary(self.summary)
                if compact
                else self.response or clean_summary(self.summary)
            )
            separator = "\n\n" if self.response and not compact else " "
            text += separator + (answer or "View the session for details.")
            if compact:
                text += "\n\n" + SUMMARY_NOTICE
        return text

    def links(self):
        return [
            (label, url)
            for label, url in (
                ("View PR", self.pr_url),
                ("View session", self.session_url),
                ("View recording", self.recording_url),
            )
            if url
        ]

    def footer(self):
        if self.state == "running":
            return RUNNING_FOOTER
        if self.preview_available:
            return PREVIEW_FOOTER
        return ""


def validated_pr_url(value):
    """Accept only pull requests in the configured repository."""
    value = value or ""
    return value if re.fullmatch(repository_config.load().pull_url_pattern, value) else ""


def browser_artifacts(connection, session, jobs):
    """Load session actions and recordings only for the displayed request history."""
    row = connection.execute(
        "SELECT pr_url FROM session_lifecycle WHERE session=%s", (session,)
    ).fetchone()
    proofs = connection.execute(
        "SELECT DISTINCT ON (job) job,id,created FROM proofs WHERE session=%s AND job=ANY(%s) AND url<>'' "
        "ORDER BY job,created DESC,id DESC",
        (session, jobs),
    ).fetchall()
    latest = connection.execute(
        "SELECT id FROM proofs WHERE session=%s AND url<>'' ORDER BY created DESC,id DESC LIMIT 1",
        (session,),
    ).fetchone()
    return (
        {
            "pr_url": validated_pr_url(row["pr_url"] if row else ""),
            "recording_url": f"/recordings/session/{session}" if latest else "",
        },
        {proof["job"]: f"/recordings/{proof['id']}" for proof in proofs},
    )


def load(connection, job_id, public_url):
    """Resolve actual PR/recording/build metadata without granting the model link authority."""
    job = connection.execute(
        "SELECT j.id,j.session,j.kind,j.state,j.result,j.summary,j.summary_outcome,l.pr_url,l.build, "
        "s.state AS session_state,EXISTS(SELECT 1 FROM jobs active WHERE active.session=j.session "
        "AND active.state IN ('queued','assigned','running','cancelling','interrupted')) AS busy FROM jobs j "
        "JOIN sessions s ON s.id=j.session LEFT JOIN session_lifecycle l ON l.session=j.session WHERE j.id=%s",
        (job_id,),
    ).fetchone()
    if job is None:
        raise ValueError("Task unavailable")
    pr_url = validated_pr_url(job["pr_url"])
    proof = connection.execute(
        "SELECT id FROM proofs WHERE job=%s AND url<>'' ORDER BY created DESC,id DESC LIMIT 1",
        (job_id,),
    ).fetchone()
    try:
        build = json.loads(job["build"] or "{}")
    except (ValueError, TypeError):
        build = {}
    current_build = (
        isinstance(build, dict)
        and build.get("job_id") == job_id
        and job["session_state"] == "open"
        and not job["busy"]
    )
    return Result(
        job["state"],
        job["summary"],
        f"{public_url}/#session={job['session']}",
        pr_url,
        f"{public_url}/recordings/{proof['id']}" if proof else "",
        current_build,
        job["summary_outcome"],
        job["result"] if job["kind"] == "agent" and job["state"] == "succeeded" else "",
    )
