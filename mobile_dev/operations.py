"""Content-free JSON operational records for coordinator and native worker logs."""

import datetime
import json
import re
import sys
import threading

LOCK = threading.Lock()
IDENTIFIER = re.compile(r"[a-f0-9]{32}")
NAME = re.compile(r"[A-Za-z0-9_.-]{1,100}")


def emit(
    component,
    event,
    *,
    severity="INFO",
    worker=None,
    session=None,
    job=None,
    request_id=None,
    route=None,
    method=None,
    status=None,
    elapsed_ms=None,
    state=None,
    kind=None,
    outcome=None,
    error_type=None,
    ready=None,
    free_bytes=None,
    state_bytes=None,
    cache_bytes=None,
):
    """Emit only fixed metadata fields; never accept prompts, credentials or error bodies.

    Logging failure must not change job or request outcomes. Records describe local
    observations, not a transactional audit log or proof of an external write.
    """
    if component not in ("coordinator", "worker") or not NAME.fullmatch(event):
        raise ValueError("Use a fixed operational component and event name")
    record = {
        "timestamp": datetime.datetime.now(datetime.UTC).isoformat(),
        "severity": severity if severity in ("INFO", "WARNING", "ERROR") else "INFO",
        "component": component,
        "event": event,
    }
    for name, value in (("session", session), ("job", job), ("request_id", request_id)):
        if isinstance(value, str) and IDENTIFIER.fullmatch(value):
            record[name] = value
    for name, value in (
        ("worker", worker),
        ("state", state),
        ("kind", kind),
        ("outcome", outcome),
        ("error_type", error_type),
    ):
        if isinstance(value, str) and NAME.fullmatch(value):
            record[name] = value
    # Route templates come from FastAPI's matched route, never the raw request URL.
    if isinstance(route, str) and len(route) <= 200 and re.fullmatch(r"/[A-Za-z0-9_/{\}-]*", route):
        record["route"] = route
    if method in ("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"):
        record["method"] = method
    if type(status) is int and 100 <= status <= 599:
        record["status"] = status
    if type(ready) is bool:
        record["ready"] = ready
    for name, value in (
        ("elapsed_ms", elapsed_ms),
        ("free_bytes", free_bytes),
        ("state_bytes", state_bytes),
        ("cache_bytes", cache_bytes),
    ):
        if type(value) is int and value >= 0:
            record[name] = value
    try:
        with LOCK:
            sys.stdout.write(json.dumps(record, separators=(",", ":")) + "\n")
            sys.stdout.flush()
    except (OSError, ValueError):
        pass
    return record
