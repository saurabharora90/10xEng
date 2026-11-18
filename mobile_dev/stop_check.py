"""Managed Stop hook: bounded current-turn evidence and a tool-free Haiku check."""

import collections
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
from pathlib import Path

from mobile_dev import private_files

SCHEMA = {
    "type": "object",
    "properties": {"ok": {"type": "boolean"}, "reason": {"type": "string", "maxLength": 400}},
    "required": ["ok"],
    "additionalProperties": False,
}
MAX_BLOCKS = 2
MAX_EVIDENCE = 100000


def instructions():
    return Path(__file__).with_suffix(".md").read_text()


def install(config, directory, assignment, checker, *, token):
    """Install only the managed hook in the worker's isolated user settings."""
    if not isinstance(checker, str) or not 1 <= len(checker) <= 30000:
        raise ValueError("Coordinator returned invalid stop-check instructions")
    marker = "mobile-dev-turn:" + os.urandom(16).hex()
    # Claude removes OAuth credentials from hook environments. Keep the existing
    # job credential private and temporary, outside settings and prompts.
    private_files.save_private(directory / "stop-check.token", token)
    context = directory / "stop-check.json"
    private_files.save_private(
        context,
        json.dumps({"marker": marker, "assignment": assignment, "checker": checker, "blocks": 0}),
    )
    command = shlex.join([sys.executable, "-m", "mobile_dev.stop_check", str(context)])
    # An absolute package path lets the hook run from any repository, using the installed venv.
    command = "PYTHONPATH=" + shlex.quote(str(Path(__file__).resolve().parents[1])) + " " + command
    private_files.save_private(
        config / "settings.json",
        json.dumps(
            {
                "hooks": {
                    "Stop": [{"hooks": [{"type": "command", "command": command, "timeout": 65}]}]
                }
            }
        ),
        replace=True,
    )
    return assignment + f"\nHarness turn identifier: {marker}\n"


def clean(value):
    """Omit binary blocks; preserve tool inputs/results without semantic inference."""
    if isinstance(value, list):
        return [
            clean(item)
            for item in value
            if not isinstance(item, dict)
            or item.get("type") not in ("image", "document", "thinking", "redacted_thinking")
        ]
    if isinstance(value, dict):
        return {key: clean(item) for key, item in value.items()}
    return value


def redact(text):
    for key, value in os.environ.items():
        if len(value) >= 12 and any(word in key for word in ("TOKEN", "SECRET", "PASSWORD")):
            text = text.replace(value, "[credential redacted]")
    return re.sub(r"(?:sk-ant-[\w-]+|gh[spour]_[\w]+|ya29\.[\w.-]+)", "[credential redacted]", text)


def evidence(path, marker):
    """Find the current invocation in resumed history; keep bounded, explicit excerpts."""
    records = collections.deque()
    size = 0
    found = False
    omitted = False
    with Path(path).open() as stream:
        for line in stream:
            entry = json.loads(line)
            if entry.get("type") not in ("user", "assistant"):
                continue
            message = clean(entry.get("message", {}))
            if not isinstance(message, dict):
                continue
            text = json.dumps(message)
            content = message.get("content", "")
            user_text = (
                content
                if isinstance(content, str)
                else "\n".join(
                    item.get("text", "")
                    for item in content
                    if isinstance(item, dict) and item.get("type") == "text"
                )
            )
            if not found and entry["type"] == "user" and marker in user_text:
                found = True
                records.clear()
                size = 0
                omitted = False
            if not found:
                continue
            if len(text) > 12000:
                text = text[:6000] + "\n[message middle omitted]\n" + text[-6000:]
                omitted = True
            records.append(text)
            size += len(text)
            while size > MAX_EVIDENCE:
                size -= len(records.popleft())
                omitted = True
    if not found:
        raise ValueError("Current turn not found in transcript")
    return {"excerpts": list(records), "truncated": omitted}


def command(checker):
    return [
        "claude",
        "-p",
        "--model",
        "haiku",
        "--output-format",
        "json",
        "--json-schema",
        json.dumps(SCHEMA),
        "--tools",
        "",
        "--max-turns",
        "3",
        "--no-session-persistence",
        "--setting-sources",
        "",
        "--strict-mcp-config",
        "--mcp-config",
        '{"mcpServers":{}}',
        "--system-prompt",
        checker,
    ]


def parse(output):
    for line in reversed(output.splitlines()):
        try:
            payload = json.loads(line)
        except ValueError:
            continue
        if not isinstance(payload, dict):
            continue
        result = payload.get("structured_output")
        if payload.get("is_error") or not isinstance(result, dict):
            continue
        if set(result) - {"ok", "reason"} or type(result.get("ok")) is not bool:
            continue
        if result["ok"]:
            return {}
        reason = result.get("reason")
        if isinstance(reason, str) and 1 <= len(reason.strip()) <= 400:
            return {"decision": "block", "reason": reason.strip()}
    raise ValueError("Invalid stop-check response")


def check(context, event):
    if event.get("hook_event_name") != "Stop":
        return {}
    state = json.loads(private_files.read_private(context))
    if state["blocks"] >= MAX_BLOCKS:
        print("mobile-dev stop check: continuation limit reached", file=sys.stderr)
        return {}
    transcript = evidence(event["transcript_path"], state["marker"])
    prompt = redact(
        json.dumps(
            {
                "assignment": state["assignment"],
                "transcript": transcript,
                "proposed_response": event["last_assistant_message"],
            }
        )
    )
    if len(prompt) > 200000:
        raise ValueError("Stop-check input exceeds its supported bound")
    token = private_files.read_private(context.with_name("stop-check.token"))
    prompt = prompt.replace(token, "[credential redacted]")
    with tempfile.TemporaryDirectory(prefix="stop-haiku-", dir=context.parent) as directory:
        env = {key: value for key, value in os.environ.items() if key in ("PATH", "HOME", "TMPDIR")}
        env.update(
            CLAUDE_CONFIG_DIR=directory,
            CLAUDE_CODE_OAUTH_TOKEN=token,
            ANTHROPIC_API_KEY="",
            DISABLE_AUTOUPDATER="1",
        )
        result = subprocess.run(
            command(state["checker"]),
            input=prompt,
            text=True,
            capture_output=True,
            timeout=50,
            cwd=directory,
            env=env,
            check=True,
        )
    decision = parse(result.stdout)
    if decision:
        state["blocks"] += 1
        private_files.save_private(context, json.dumps(state), replace=True)
    print("mobile-dev stop check: " + ("continue" if decision else "allow"), file=sys.stderr)
    return decision


def main():
    try:
        decision = check(Path(sys.argv[1]), json.load(sys.stdin))
    except Exception as error:
        # No raw model output or credentials in logs. Failure does not fabricate verification
        # or prevent delivery of the agent's original response.
        print(
            f"mobile-dev stop check: unavailable ({type(error).__name__}); "
            "allowing original response",
            file=sys.stderr,
        )
        decision = {}
    print(json.dumps(decision))


if __name__ == "__main__":
    main()
