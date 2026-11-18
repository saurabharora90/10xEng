"""Coordinator-owned workflow policy kept separate from user request text."""

import hashlib
from pathlib import Path


def policy():
    text = Path(__file__).with_name("agent_policy.md").read_text()
    return {"instructions": text, "policy_version": hashlib.sha256(text.encode()).hexdigest()}


def prompt(job, request):
    """Compose instructions and the original task without modifying its durable input."""
    instructions = job.get("instructions", "") if job else ""
    context = job.get("session_context", "") if job else ""
    return (
        "<coordinator-workflow>\n" + instructions + "\n</coordinator-workflow>\n\n"
        "<approved-session-context>\n" + context + "\n</approved-session-context>\n\n"
        "<user-request>\n" + request + "\n</user-request>"
    )
