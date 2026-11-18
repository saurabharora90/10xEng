"""Stop-hook boundaries, same-turn evidence, isolation and bounded continuation."""

import io
import json
import subprocess
from pathlib import Path

import pytest

from mobile_dev import stop_check


def entry(role, content):
    return json.dumps({"type": role, "message": {"role": role, "content": content}})


def setup(tmp_path):
    config = tmp_path / "claude"
    config.mkdir(mode=0o700)
    context = tmp_path / "job"
    context.mkdir(mode=0o700)
    assignment = stop_check.install(
        config,
        context,
        "Fix this. Policy: check changes.",
        "Check turn",
        token="sk-ant-oat01-testcredential",
    )
    transcript = config / "session.jsonl"
    transcript.write_text(
        "\n".join(
            [
                entry("user", "Old task"),
                entry("assistant", "Old audit passed"),
                entry("user", assignment),
                entry(
                    "assistant",
                    [
                        {
                            "type": "tool_use",
                            "id": "t",
                            "name": "Bash",
                            "input": {"command": "format | tail; git diff"},
                        }
                    ],
                ),
                entry(
                    "user",
                    [
                        {
                            "type": "tool_result",
                            "tool_use_id": "t",
                            "content": "mise ERROR No version set; compound exit 0",
                        }
                    ],
                ),
            ]
        )
    )
    event = {
        "hook_event_name": "Stop",
        "transcript_path": str(transcript),
        "last_assistant_message": "Skipped audit and formatting.",
        "stop_hook_active": False,
    }
    return context / "stop-check.json", event, config


def test_same_turn_evidence_and_compound_output(tmp_path):
    context, event, config = setup(tmp_path)
    state = json.loads(context.read_text())
    data = stop_check.evidence(event["transcript_path"], state["marker"])
    text = json.dumps(data)
    assert "Old audit passed" not in text
    assert "mise ERROR" in text and "format | tail" in text
    assert not data["truncated"]
    settings = json.loads((config / "settings.json").read_text())
    assert set(settings["hooks"]) == {"Stop"}
    assert context.stat().st_mode & 0o777 == 0o600
    assert (config / "settings.json").stat().st_mode & 0o777 == 0o600
    token = context.with_name("stop-check.token")
    assert token.stat().st_mode & 0o777 == 0o600
    assert token.read_text().strip() not in (config / "settings.json").read_text()
    assert token.read_text().strip() not in context.read_text()
    with pytest.raises(ValueError, match="Current turn"):
        stop_check.evidence(event["transcript_path"], "unknown")


def test_checker_blocks_at_most_twice_without_recursive_hooks(tmp_path, monkeypatch):
    context, event, _ = setup(tmp_path)
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv("GH_TOKEN", "ghs_privatecredential")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "sk-ant-oat01-secretcredential")
    calls = []

    def run(command, **kwargs):
        calls.append(kwargs)
        assert command[command.index("--setting-sources") + 1] == ""
        assert command[command.index("--tools") + 1] == ""
        assert "--no-session-persistence" in command
        assert "CLAUDECODE" not in kwargs["env"] and "GH_TOKEN" not in kwargs["env"]
        assert kwargs["env"]["CLAUDE_CODE_OAUTH_TOKEN"] == "sk-ant-oat01-testcredential"
        assert not (Path(kwargs["cwd"]) / "settings.json").exists()
        assert "mise ERROR" in kwargs["input"]
        return subprocess.CompletedProcess(
            command,
            0,
            json.dumps(
                {
                    "structured_output": {
                        "ok": False,
                        "reason": "Run the required audit and correct the formatter command.",
                    }
                }
            ),
        )

    monkeypatch.setattr(stop_check.subprocess, "run", run)
    for active in (False, True):
        event["stop_hook_active"] = active
        assert stop_check.check(context, event)["decision"] == "block"
    assert stop_check.check(context, event) == {}
    assert len(calls) == 2
    assert all(not Path(call["cwd"]).exists() for call in calls)
    # A subsequent invocation in the same Claude config gets a new turn and fresh bound.
    next_turn = tmp_path / "next"
    next_turn.mkdir(mode=0o700)
    stop_check.install(
        tmp_path / "claude",
        next_turn,
        "Next request",
        "Check turn",
        token="sk-ant-oat01-testcredential",
    )
    assert json.loads((next_turn / "stop-check.json").read_text())["blocks"] == 0


@pytest.mark.parametrize("value", [{"ok": True}, {"ok": False, "reason": "Continue"}])
def test_structured_output_only(value):
    output = json.dumps({"result": "Unvalidated claim", "structured_output": value})
    expected = {} if value["ok"] else {"decision": "block", "reason": "Continue"}
    assert stop_check.parse(output) == expected


@pytest.mark.parametrize(
    "value",
    [
        {"ok": "true"},
        {"ok": False},
        {"ok": False, "reason": ""},
        {"ok": False, "reason": "x" * 401},
    ],
)
def test_invalid_decisions(value):
    with pytest.raises(ValueError):
        stop_check.parse(json.dumps({"structured_output": value}))


def test_bounded_excerpts_omit_binary_and_redact_credentials(tmp_path, monkeypatch):
    context, event, _ = setup(tmp_path)
    path = Path(event["transcript_path"])
    with path.open("a") as stream:
        for _ in range(15):
            stream.write(
                "\n"
                + entry(
                    "user",
                    [
                        {"type": "tool_result", "content": "x" * 15000},
                        {"type": "image", "source": "base64-secret"},
                    ],
                )
            )
    data = stop_check.evidence(path, json.loads(context.read_text())["marker"])
    assert data["truncated"]
    assert sum(map(len, data["excerpts"])) <= stop_check.MAX_EVIDENCE
    assert "base64-secret" not in json.dumps(data)
    monkeypatch.setenv("CUSTOM_SECRET", "custom-private-value")
    assert stop_check.redact("custom-private-value ghs_abc ya29.foo sk-ant-test") == (
        "[credential redacted] [credential redacted] [credential redacted] [credential redacted]"
    )


def test_main_fails_open_without_printing_raw_errors(tmp_path, monkeypatch, capsys):
    context, event, _ = setup(tmp_path)
    monkeypatch.setattr(stop_check.sys, "argv", ["stop-check", str(context)])
    monkeypatch.setattr(stop_check.sys, "stdin", io.StringIO(json.dumps(event)))

    def fail(*args, **kwargs):
        raise subprocess.TimeoutExpired("secret-command", 50, output="secret-provider-output")

    monkeypatch.setattr(stop_check.subprocess, "run", fail)
    stop_check.main()
    captured = capsys.readouterr()
    assert json.loads(captured.out) == {}
    assert "unavailable" in captured.err and "secret" not in captured.err
