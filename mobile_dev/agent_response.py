"""The coding agent's final response contract; no separate model assessment."""

from typing import Literal

import pydantic

from mobile_dev import task_results

MAX_RESPONSE = 1_000_000


class AgentResponse(pydantic.BaseModel):
    """Author the final answer, fallback summary and fulfillment outcome as part of this task."""

    model_config = pydantic.ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)

    response: str = pydantic.Field(
        min_length=1,
        max_length=MAX_RESPONSE,
        description=(
            "The complete user-facing answer in Markdown. Lead with the answer or concrete result, "
            "then supporting detail appropriate to the request. Tables, code blocks, lists and "
            "source citations are allowed. Answer questions and analysis requests directly; do not "
            "manufacture code changes or a PR for non-implementation work. Preserve material "
            "caveats, unresolved requirements and decisions from earlier turns that still apply. "
            "Distinguish observed evidence from assumptions. Do not expose credentials or raw "
            "execution transcripts. The harness adds confirmed PR, recording and session actions; "
            "this answer does not control which artifacts are available. If input is needed, "
            "include the blocking question and meaningful options."
        ),
    )
    summary: str = pydantic.Field(
        min_length=1,
        max_length=900,
        description=(
            "A concise, self-contained plain-text alternative used only if the provider rejects "
            "the full response for length or content. Aim for two short sentences, at most 900 "
            "characters. Preserve the main result and material caveats. If input is needed, include "
            "the actual blocking question and meaningful options. Do not repeat a status heading "
            "or include links, markup, credentials or internal filesystem paths. For a short "
            "answer, this can contain the same text as response."
        ),
    )
    outcome: Literal["completed", "needs_input", "incomplete"] = pydantic.Field(
        description=(
            "Fulfillment of the current request, including applicable follow-ups. completed: "
            "delivered the requested answer, analysis or implementation, even with disclosed "
            "caveats; optional next steps do not make completed work incomplete. needs_input: a "
            "specific user answer or decision blocks progress; put the question in both response "
            "and summary. incomplete: essential requested work or verification remains unfinished "
            "or blocked without a user question that would resolve the gap; explain what remains. "
            "Judge the request and applicable workflow, not whether a PR exists. A normal process "
            "exit is not proof of completion. This is your assessment, not independent verification, "
            "and does not change the harness's execution state."
        ),
    )

    @pydantic.field_validator("response")
    @classmethod
    def validate_response(cls, value: str) -> str:
        if not value.strip() or "\x00" in value:
            raise ValueError("Response must contain text without null characters")
        return value

    @pydantic.field_validator("summary")
    @classmethod
    def validate_summary(cls, value: str) -> str:
        summary = task_results.clean_summary(value)
        if not summary:
            raise ValueError("Summary must be safe plain text")
        return summary


def update_result(previous, event):
    """Keep an answer across empty CLI trailers, never across further agent work."""
    if event.get("type") in ("assistant", "user"):
        return None
    if event.get("type") != "result":
        return previous
    if (
        previous is not None
        and event.get("subtype") == "success"
        and event.get("is_error") is False
        and event.get("result") == ""
        and event.get("structured_output") is None
    ):
        return previous
    return event


def parse(result) -> AgentResponse:
    """Accept only a successful CLI structured result, never parse assistant prose."""
    if not isinstance(result, dict) or result.get("is_error"):
        raise ValueError("Agent did not return a successful structured response")
    try:
        return AgentResponse.model_validate(result.get("structured_output"))
    except pydantic.ValidationError:
        raise ValueError("Agent response did not match the required schema") from None
