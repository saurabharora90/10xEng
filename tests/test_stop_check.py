"""Stop-hook boundaries, same-turn evidence, isolation and bounded continuation."""

import io
import json
import subprocess
from pathlib import Path

import pytest

from mobile_dev import agent_response, stop_check

RESPONSE = {"response": "Latest answer", "summary": "Latest answer", "outcome": "completed"}


def structured(context, **kwargs):
    call = {
        "tool_name": "StructuredOutput",
        "tool_input": RESPONSE,
        "tool_use_id": "structured",
        **kwargs,
    }
    stop_check.check(context, {"hook_event_name": "PostToolUse", **call})
    return stop_check.check(
        context,
        {
            "hook_event_name": "PostToolBatch",
            "tool_calls": [call],
            "agent_id": kwargs.get("agent_id"),
        },
    )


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
    path = context / "stop-check.json"
    structured(path)
    return path, event, config


def test_same_turn_evidence_and_compound_output(tmp_path):
    context, event, config = setup(tmp_path)
    state = json.loads(context.read_text())
    data = stop_check.evidence(event["transcript_path"], state["marker"])
    text = json.dumps(data)
    assert "Old audit passed" not in text
    assert "mise ERROR" in text and "format | tail" in text
    assert not data["truncated"]
    settings = json.loads((config / "settings.json").read_text())
    assert set(settings["hooks"]) == {
        "Stop",
        "UserPromptSubmit",
        "PostToolUse",
        "PostToolUseFailure",
        "PostToolBatch",
    }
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
        structured(context)
        event["stop_hook_active"] = active
        assert stop_check.check(context, event)["decision"] == "block"
    structured(context)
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


@pytest.mark.parametrize("pending", ["background_tasks", "session_crons"])
def test_idle_then_wakeup_requires_fresh_structured_response(tmp_path, monkeypatch, pending):
    context, event, _ = setup(tmp_path)

    def unexpected(*args, **kwargs):
        pytest.fail("Idle and response-format checks must not call the model")

    monkeypatch.setattr(stop_check.subprocess, "run", unexpected)
    event[pending] = [{"id": "pending"}]
    assert stop_check.check(context, event) == {}
    stop_check.check(context, {"hook_event_name": "UserPromptSubmit"})
    # Even an unstructured interim response must be allowed to yield to pending work.
    assert stop_check.check(context, event) == {}
    assert json.loads(context.read_text())["response_blocks"] == 0
    event[pending] = []
    assert stop_check.check(context, event)["decision"] == "block"
    structured(context)
    state = json.loads(context.read_text())
    state["blocks"] = stop_check.MAX_BLOCKS
    context.write_text(json.dumps(state))
    assert stop_check.check(context, event) == {}
    # The worker consumes the latest CLI result, not the pre-wakeup answer.
    previous = {"is_error": False, "structured_output": {**RESPONSE, "response": "Old answer"}}
    assert agent_response.update_result(previous, {"type": "assistant"}) is None
    assert agent_response.parse({"structured_output": RESPONSE}).response == "Latest answer"


def test_response_guard_is_bounded_and_resets_on_each_wakeup(tmp_path):
    context, event, _ = setup(tmp_path)
    stop_check.check(context, {"hook_event_name": "UserPromptSubmit"})
    for active in (False, True):
        event["stop_hook_active"] = active
        assert stop_check.check(context, event)["decision"] == "block"
    assert stop_check.check(context, event) == {}
    with pytest.raises(ValueError, match="required schema"):
        agent_response.parse({"is_error": False, "result": "Plain text"})
    stop_check.check(context, {"hook_event_name": "UserPromptSubmit"})
    assert stop_check.check(context, event)["decision"] == "block"


@pytest.mark.parametrize("pending", ["background_tasks", "session_crons"])
def test_task_notification_cannot_reuse_interim_response_without_new_prompt(tmp_path, pending):
    context, event, _ = setup(tmp_path)
    state = json.loads(context.read_text())
    state.update(blocks=stop_check.MAX_BLOCKS, response_blocks=stop_check.MAX_RESPONSE_BLOCKS)
    context.write_text(json.dumps(state))
    event[pending] = [{"id": "pending"}]
    assert stop_check.check(context, event) == {}
    state = json.loads(context.read_text())
    assert not state["response_ready"]
    assert state["response_blocks"] == 0
    # Completion arrives as a task notification, with no UserPromptSubmit or tool calls.
    event[pending] = []
    event["last_assistant_message"] = "The background work is done."
    assert stop_check.check(context, event)["decision"] == "block"
    structured(context)
    assert stop_check.check(context, event) == {}


@pytest.mark.parametrize("name", ["PostToolUse", "PostToolUseFailure"])
def test_further_tool_work_invalidates_structured_answer(tmp_path, name):
    context, event, _ = setup(tmp_path)
    stop_check.check(context, {"hook_event_name": name, "tool_name": "Bash"})
    assert stop_check.check(context, event)["decision"] == "block"


@pytest.mark.parametrize("structured_last", [False, True])
@pytest.mark.parametrize("sibling_event", ["PostToolUse", "PostToolUseFailure"])
def test_parallel_batch_cannot_mark_response_ready(tmp_path, structured_last, sibling_event):
    context, event, _ = setup(tmp_path)
    response = {"tool_name": "StructuredOutput", "tool_input": RESPONSE, "tool_use_id": "new"}
    sibling = {"tool_name": "Bash", "tool_use_id": "sibling"}
    hooks = [
        {"hook_event_name": "PostToolUse", **response},
        {"hook_event_name": sibling_event, **sibling},
    ]
    for hook in reversed(hooks) if structured_last else hooks:
        stop_check.check(context, hook)
    stop_check.check(
        context, {"hook_event_name": "PostToolBatch", "tool_calls": [response, sibling]}
    )
    assert stop_check.check(context, event)["decision"] == "block"
    structured(context)
    assert json.loads(context.read_text())["response_ready"]


def test_batch_requires_matching_successful_structured_call(tmp_path):
    context, event, _ = setup(tmp_path)
    # A batch does not inherit an earlier tool's success when its own call was refused.
    stop_check.check(
        context,
        {
            "hook_event_name": "PostToolBatch",
            "tool_calls": [{"tool_name": "StructuredOutput", "tool_use_id": "refused"}],
        },
    )
    assert stop_check.check(context, event)["decision"] == "block"


def test_invalid_structured_call_and_subagents_cannot_satisfy_guard(tmp_path):
    context, event, _ = setup(tmp_path)
    stop_check.check(context, {"hook_event_name": "UserPromptSubmit"})
    structured(context, tool_input={**RESPONSE, "outcome": "unknown"})
    assert stop_check.check(context, event)["decision"] == "block"
    structured(context, agent_id="subagent")
    assert not json.loads(context.read_text())["response_ready"]
    structured(context)
    stop_check.check(context, {"hook_event_name": "UserPromptSubmit", "agent_id": "subagent"})
    stop_check.check(context, {"hook_event_name": "PostToolUse", "agent_id": "subagent"})
    assert json.loads(context.read_text())["response_ready"]


def test_semantic_continuation_requires_updated_structured_answer(tmp_path, monkeypatch):
    context, event, _ = setup(tmp_path)
    monkeypatch.setattr(
        stop_check.subprocess,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(
            args[0], 0, json.dumps({"structured_output": {"ok": False, "reason": "Run tests"}})
        ),
    )
    del event["last_assistant_message"]  # Tool-only replies can omit this field.
    assert stop_check.check(context, event)["reason"] == "Run tests"
    assert "StructuredOutput" in stop_check.check(context, event)["reason"]


@pytest.mark.parametrize(
    "summary",
    [
        "Ready for review at https://example.com/pull/1.",
        "Use <token> as a placeholder for a sk-ant- credential.",
    ],
)
def test_summary_is_ready_for_stop_check(tmp_path, monkeypatch, summary):
    context, event, _ = setup(tmp_path)
    assert structured(context, tool_input={**RESPONSE, "summary": summary}) == {}
    monkeypatch.setattr(
        stop_check.subprocess,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(
            args[0], 0, json.dumps({"structured_output": {"ok": True}})
        ),
    )
    assert stop_check.check(context, event) == {}
