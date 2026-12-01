"""Shared outcomes use actual artifacts and keep model output separate from delivery controls."""

import json

import pytest
from job_support import start_job
from postgres_observer import result_rows

from mobile_dev import agent_response, server, store, task_results


@pytest.mark.parametrize("value", [None, {}, "", "x" * 901, "hello\x00world"])
def test_summary_schema_rejects_invalid_text(value):
    with pytest.raises(ValueError):
        agent_response.parse(
            {"structured_output": {"response": "Done", "summary": value, "outcome": "completed"}}
        )


def test_agent_response_requires_successful_structured_result():
    value = {
        "response": "## Findings\n\n| Platform | Result |\n| --- | --- |\n| iOS | Stable |",
        "summary": "iOS is stable.",
        "outcome": "completed",
    }
    parsed = agent_response.parse({"type": "result", "structured_output": value})
    assert isinstance(parsed, agent_response.AgentResponse)
    assert parsed.model_dump() == value
    for payload in (
        {"result": json.dumps(value)},
        {"is_error": True, "structured_output": value},
        {"structured_output": {"summary": "Done", "outcome": "completed"}},
        {"structured_output": dict(value, outcome="unknown")},
        {"structured_output": dict(value, response=" ")},
        {"structured_output": dict(value, extra="unrecognized")},
        {"structured_output": dict(value, response=42)},
        {"structured_output": dict(value, summary=["Done"])},
        {"structured_output": dict(value, response="private\x00text")},
        {"structured_output": dict(value, summary="x" * 901)},
        {"structured_output": dict(value, response="x" * (agent_response.MAX_RESPONSE + 1))},
    ):
        with pytest.raises(ValueError):
            agent_response.parse(payload)


@pytest.mark.parametrize(
    "url", ["https://example.com/pull/1", "http://example.com", "www.example.com"]
)
def test_result_with_url_in_summary_is_accepted_and_deliverable(url):
    summary = f"The fix is ready for review at {url}. All 48 tests passed."
    value = {
        "response": "The fix is ready with the disclosed caveats.",
        "summary": summary,
        "outcome": "completed",
    }
    result = agent_response.parse(
        {"type": "result", "subtype": "success", "is_error": False, "structured_output": value}
    )
    assert result.summary == summary
    presentation = task_results.Result(
        "succeeded",
        result.summary,
        "https://example.com/session",
        outcome=result.outcome,
        response=result.response,
    )
    assert summary in presentation.text(completion=True, compact=True)


def test_empty_cli_trailer_preserves_latest_structured_answer():
    first = {
        "type": "result",
        "structured_output": {"response": "Waiting", "summary": "Waiting", "outcome": "incomplete"},
    }
    latest = {
        "type": "result",
        "structured_output": {"response": "Done", "summary": "Done", "outcome": "completed"},
    }
    result = None
    for event in (
        first,
        {"type": "assistant", "message": {"content": []}},
        latest,
        {"type": "system", "subtype": "init"},
        {"type": "result", "subtype": "success", "is_error": False, "result": ""},
    ):
        result = agent_response.update_result(result, event)
    assert agent_response.parse(result).model_dump() == latest["structured_output"]


@pytest.mark.parametrize("next_turn", [False, "assistant", "user"])
@pytest.mark.parametrize(
    "trailer",
    [
        {"type": "result", "subtype": "success", "is_error": False, "result": ""},
        {"type": "result", "subtype": "success", "is_error": False, "result": "new prose"},
        {"type": "result", "subtype": "success", "is_error": False, "structured_output": {}},
        {"type": "result", "subtype": "error", "is_error": True, "result": ""},
    ],
)
def test_cli_trailers_cannot_hide_new_work_or_invalid_results(next_turn, trailer):
    result = {
        "type": "result",
        "structured_output": {"response": "Done", "summary": "Done", "outcome": "completed"},
    }
    if next_turn:
        result = agent_response.update_result(result, {"type": next_turn})
    result = agent_response.update_result(result, trailer)
    if not next_turn and trailer.get("result") == "" and not trailer.get("is_error"):
        assert agent_response.parse(result).response == "Done"
    else:
        with pytest.raises(ValueError):
            agent_response.parse(result)


def test_typed_response_preserves_summary_and_answer():
    parsed = agent_response.parse(
        {
            "structured_output": {
                "response": "## Answer\n\nFull details.\n",
                "summary": "  Full\n details.  ",
                "outcome": "completed",
            }
        }
    )
    assert parsed.response == "## Answer\n\nFull details.\n"
    assert parsed.summary == "  Full\n details.  "


def test_invalid_structured_response_does_not_expose_model_output():
    secret = "sk-ant-private-test-value"
    with pytest.raises(ValueError) as error:
        agent_response.parse(
            {"structured_output": {"response": secret, "summary": secret, "outcome": "unknown"}}
        )
    assert secret not in str(error.value)


def test_agent_response_preserves_long_answer_and_late_question():
    response = "Analysis. " * 10000 + "Which date range should I use?"
    value = {
        "response": response,
        "summary": "Which date range should I use?",
        "outcome": "needs_input",
    }
    assert agent_response.parse({"structured_output": value}).response == response


def test_artifacts_and_preview_footer_are_independent_of_the_model_report():
    db = store.Store()
    job = db.submit("Preview", "owner", "test", "Preview only", "agent", "preview")
    claimed = start_job(db, "mac", "test")
    db.finish(
        job["id"],
        "mac",
        claimed["lease"],
        "succeeded",
        "Invented PR https://github.com/example/mobile-app/pull/999",
        summary="Created a preview to try.",
        summary_outcome="completed",
    )
    with db.connect() as connection:
        connection.execute(
            "UPDATE session_lifecycle SET build=%s WHERE session=%s",
            (json.dumps({"job_id": job["id"]}), job["session"]),
        )
        outcome = task_results.load(connection, job["id"], "https://mobile.example")
    assert outcome.text(completion=True) == (
        "Completed.\n\nInvented PR https://github.com/example/mobile-app/pull/999"
    )
    assert outcome.text(completion=True, compact=True).startswith(
        "Completed. Created a preview to try."
    )
    assert outcome.links() == [
        ("View session", "https://mobile.example/#session=" + job["session"])
    ]
    assert outcome.footer()
    with db.connect() as connection:
        connection.execute(
            "UPDATE session_lifecycle SET pr_url=%s,build=%s WHERE session=%s",
            (
                "https://github.com/example/mobile-app/pull/42",
                json.dumps({"job_id": "older-job"}),
                job["session"],
            ),
        )
        outcome = task_results.load(connection, job["id"], "https://mobile.example")
    assert outcome.links()[0] == ("View PR", "https://github.com/example/mobile-app/pull/42")
    assert not outcome.footer()
    assert outcome.text() == "Completed."


@pytest.mark.parametrize(
    "outcome,summary,heading",
    [
        ("completed", "Built the requested preview.", "Completed."),
        ("needs_input", "Should the button be blue or green?", "Needs your input."),
        ("incomplete", "Simulator testing is blocked by an unavailable login.", "Work incomplete."),
    ],
)
def test_normal_exit_does_not_imply_work_is_complete(outcome, summary, heading):
    parsed = agent_response.parse(
        {
            "structured_output": {
                "response": "agent final report",
                "outcome": outcome,
                "summary": summary,
            }
        }
    )
    db = store.Store()
    job = db.submit("Task", "owner", "source", "task", "agent", "one")
    claimed = start_job(db, "mac", "test")
    db.finish(
        job["id"],
        "mac",
        claimed["lease"],
        "succeeded",
        "agent final report",
        summary=parsed.summary,
        summary_outcome=parsed.outcome,
    )
    with db.connect() as connection:
        result = task_results.load(connection, job["id"], "https://mobile.example")
    assert result.text(completion=True) == heading + "\n\nagent final report"
    compact = result.text(completion=True, compact=True)
    assert compact == heading + " " + summary + "\n\n" + task_results.SUMMARY_NOTICE
    assert result.text() == heading
    with db.connect() as connection:
        connection.execute(
            "UPDATE session_lifecycle SET pr_url=%s WHERE session=%s",
            ("https://github.com/example/mobile-app/pull/42", job["session"]),
        )
        result = task_results.load(connection, job["id"], "https://mobile.example")
    assert dict(result.links())["View PR"] == "https://github.com/example/mobile-app/pull/42"
    assert (
        task_results.Result("failed", summary, "session", outcome="completed")
        .text(completion=True)
        .startswith("Your task failed.")
    )
    assert (
        task_results.Result("succeeded", "", "session").text(completion=True)
        == "Task finished. View the session for details."
    )


@pytest.mark.parametrize("outcome", ["completed", "needs_input", "incomplete", ""])
@pytest.mark.parametrize("state", ["succeeded", "failed", "cancelled"])
def test_confirmed_links_and_preview_do_not_depend_on_assessment(outcome, state):
    result = task_results.Result(
        state,
        "Report",
        "session",
        pr_url="pr",
        recording_url="recording",
        preview_available=True,
        outcome=outcome,
    )
    assert result.links() == [
        ("View PR", "pr"),
        ("View session", "session"),
        ("View recording", "recording"),
    ]
    assert result.footer()
    missing = task_results.Result(
        state, "Report claims artifacts exist", "session", outcome=outcome
    )
    assert missing.links() == [("View session", "session")]
    assert not missing.footer()


def test_browser_recording_lookup_is_bounded_to_displayed_jobs(monkeypatch):
    db = store.Store()
    first = db.submit("Task", "owner", "recording:history", "first", "agent", "first")
    later = db.submit(
        "Task", "owner", "recording:history", "later", "agent", "later", first["session"]
    )
    with db.connect() as connection:
        for job, identity, created in ((first, "b" * 32, 1), (later, "c" * 32, 2)):
            connection.execute(
                "INSERT INTO proofs(id,session,job,name,sha256,size,created,url) VALUES(%s,%s,%s,'after.mp4',%s,32,%s,%s)",
                (
                    identity,
                    first["session"],
                    job["id"],
                    "a" * 64,
                    created,
                    "https://recordings.example/" + identity,
                ),
            )

    def lookup():
        with result_rows(monkeypatch) as rows, db.read() as connection:

            def visited():
                return connection.execute(
                    "SELECT seq_tup_read+idx_tup_fetch AS n FROM pg_stat_xact_user_tables "
                    "WHERE schemaname=current_schema() AND relname='proofs'"
                ).fetchone()["n"]

            before = visited()
            actions, recordings = task_results.browser_artifacts(
                connection, first["session"], [later["id"]]
            )
            cost = visited() - before
            assert recordings == {later["id"]: "/recordings/" + "c" * 32}
            assert actions["recording_url"] == "/recordings/session/" + first["session"]
        return rows.count, cost

    small_rows, small_cost = lookup()
    with db.connect() as connection:
        connection.execute(
            "INSERT INTO proofs(id,session,job,name,sha256,size,created,url) "
            "SELECT md5('unrelated-proof-'||i),%s,%s,'after.mp4',%s,32,-i,'https://recordings.example/old' "
            "FROM generate_series(1,5000) i",
            (first["session"], first["id"], "a" * 64),
        )
        connection.execute("ANALYZE proofs")
    large_rows, large_cost = lookup()
    assert large_rows <= small_rows + 2, "Unrelated recordings crossed the database boundary"
    assert large_cost <= small_cost + 32, "Recording lookup scanned unrelated history"
    with db.read() as connection:
        actions, recordings = task_results.browser_artifacts(connection, first["session"], [])
        assert recordings == {} and actions["recording_url"]


@pytest.mark.parametrize(
    "summary",
    [
        "Use `<token>` in the command.",
        "The literal prefix sk-ant- identifies this credential format.",
        "Example names: xoxb-example, ghs_example, mdw_example and mde_example.",
        "  See https://example.com/pull/1.\n**Checks passed.**  ",
    ],
)
def test_summary_is_preserved_through_completion_enrichment_and_delivery(summary):
    parsed = agent_response.parse(
        {
            "structured_output": {
                "response": "Full answer",
                "summary": summary,
                "outcome": "completed",
            }
        }
    )
    db = store.Store()
    job = db.submit("Task", "owner", "source", "task", "agent", "one")
    claimed = start_job(db, "mac", "test")
    db.finish(
        job["id"],
        "mac",
        claimed["lease"],
        "succeeded",
        parsed.response,
        summary=parsed.summary,
        summary_outcome=parsed.outcome,
    )
    for enriched in (False, True):
        if enriched:
            db.enrich(
                job["id"], "mac", claimed["lease"], parsed.response, parsed.summary, parsed.outcome
            )
        with db.connect() as connection:
            result = task_results.load(connection, job["id"], "https://example.com/session")
        assert result.summary == summary
        assert result.outcome == "completed"
        assert result.text(completion=True, compact=True) == (
            "Completed. " + summary + "\n\n" + task_results.SUMMARY_NOTICE
        )


def test_worker_update_schema_rejects_nul_before_database_storage():
    with pytest.raises(ValueError):
        server.JobUpdate(worker="mac", lease="test", summary="Cannot store\x00this")
    assert server.JobUpdate(worker="mac", lease="test").summary == ""
