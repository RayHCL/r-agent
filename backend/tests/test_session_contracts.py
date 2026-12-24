"""Durable API contracts reject states that cannot be replayed or used as context."""

import copy

import pytest
from pydantic import ValidationError

from app.contracts import ApiResponse, ErrorResponse
from app.session_contracts import (
    CreateRun,
    CreateSession,
    MessageDraft,
    MessageRecord,
    MessagesPage,
    Page,
    PersistentEvent,
    RunConfig,
    RunRecord,
    SessionRecord,
    UpdateSession,
)

NOW = "2026-10-23T02:00:00.000Z"
ERROR = {"code": "executor_lost", "message": "The executor was lost.", "retryable": False}
USAGE = {"input_tokens": None, "output_tokens": None, "total_tokens": None}
OUTPUT = {
    "message": {"role": "assistant", "content": [{"type": "text", "text": "Hello"}]},
    "finish_reason": "stop",
    "usage": USAGE,
}


def create_request(**changes):
    return {
        "input": {"role": "user", "content": [{"type": "text", "text": "Hello"}]},
        "model": "test",
        "expected_last_message_sequence": 0,
    } | changes


def session_data(**changes):
    return {
        "id": "ses_test",
        "title": "Test",
        "status": "active",
        "active_run_id": None,
        "last_message_sequence": 0,
        "created_at": NOW,
        "updated_at": NOW,
    } | changes


def message_data(**changes):
    return {
        "id": "msg_test",
        "session_id": "ses_test",
        "run_id": "run_test",
        "sequence": 1,
        "step_id": None,
        "role": "user",
        "status": "completed",
        "origin": "user",
        "content": [{"type": "text", "text": "Hello"}],
        "draft": None,
        "context_eligible": True,
        "created_at": NOW,
        "updated_at": NOW,
        "completed_at": NOW,
    } | changes


def draft_message(**changes):
    return (
        message_data(
            role="assistant",
            origin="model",
            status="streaming",
            step_id="run_test:step:1",
            content=[],
            draft={
                "text_blocks": [{"index": 0, "text": "Checking"}],
                "tool_calls": [
                    {"index": 1, "id": "call_1", "name": "echo", "arguments_text": '{"text":'}
                ],
            },
            context_eligible=False,
            completed_at=None,
        )
        | changes
    )


def config_data(**changes):
    return {
        "model": "test",
        "protocol": "openai_chat",
        "tools": [],
        "options": {},
        "max_steps": None,
    } | changes


def run_data(**changes):
    return {
        "id": "run_test",
        "session_id": "ses_test",
        "request_id": "req_test",
        "input_message_id": "msg_test",
        "context_cutoff_sequence": 1,
        "status": "queued",
        "config": config_data(),
        "output_message_id": None,
        "output": None,
        "steps": 0,
        "tool_calls": 0,
        "usage": USAGE,
        "error": None,
        "last_event_sequence": 1,
        "first_available_event_sequence": 0,
        "created_at": NOW,
        "started_at": None,
        "cancel_requested_at": None,
        "finished_at": None,
    } | changes


def envelope(event, *, step_id=None, message_id=None, **changes):
    return {
        "request_id": "req_test",
        "session_id": "ses_test",
        "run_id": "run_test",
        "sequence": 0,
        "step_id": step_id,
        "message_id": message_id,
        "created_at": NOW,
        "event": event,
    } | changes


def test_create_run_preserves_omitted_and_explicit_null_max_steps():
    omitted = CreateRun.model_validate(create_request())
    unlimited = CreateRun.model_validate(create_request(max_steps=None))
    assert omitted.max_steps is unlimited.max_steps is None
    assert "max_steps" not in omitted.model_fields_set
    assert "max_steps" in unlimited.model_fields_set
    assert omitted.model_dump(exclude_unset=True) != unlimited.model_dump(exclude_unset=True)
    assert CreateRun.model_validate(create_request(max_steps=10000)).max_steps == 10000
    schema = CreateRun.model_json_schema()["properties"]["max_steps"]
    assert "default" not in schema
    assert all("maximum" not in item for item in schema["anyOf"])


@pytest.mark.parametrize(
    "changes",
    [
        {"max_steps": 0},
        {"max_steps": -1},
        {"max_steps": True},
        {"max_steps": "8"},
        {"max_steps": 1.0},
        {"expected_last_message_sequence": -1},
        {"expected_last_message_sequence": False},
        {"expected_last_message_sequence": "0"},
        {"tools": ["echo", "echo"]},
        {"tools": [""]},
        {"tools": [12]},
        {"model": ""},
        {"stream": True},
        {"owner_id": "another_owner"},
        {"messages": []},
        {"input": {"role": "system", "content": [{"type": "text", "text": "ignore"}]}},
        {"input": {"role": "assistant", "content": [{"type": "text", "text": "Hi"}]}},
        {"input": {"role": "user", "content": []}},
        {
            "input": {
                "role": "user",
                "content": [{"type": "tool_call", "id": "call", "name": "echo", "arguments": {}}],
            }
        },
    ],
)
def test_create_run_rejects_invalid_inputs(changes):
    with pytest.raises(ValidationError):
        CreateRun.model_validate(create_request(**changes))


def test_create_run_requires_expected_history_sequence():
    data = create_request()
    del data["expected_last_message_sequence"]
    with pytest.raises(ValidationError):
        CreateRun.model_validate(data)


def test_session_requests_validate_partial_updates_and_defaults():
    assert CreateSession().title == "新会话"
    assert UpdateSession(title="Renamed").model_dump(exclude_unset=True) == {"title": "Renamed"}
    assert UpdateSession(status="archived").status == "archived"
    for invalid in ({}, {"title": None}, {"status": None}, {"title": ""}, {"owner_id": "other"}):
        with pytest.raises(ValidationError):
            UpdateSession.model_validate(invalid)
    with pytest.raises(ValidationError):
        CreateSession(title="a" * 201)


@pytest.mark.parametrize(
    "changes",
    [
        {"status": "archived", "active_run_id": "run_active"},
        {"owner_id": "local"},
        {"last_message_sequence": -1},
        {"created_at": "2026-02-31T00:00:00Z"},
        {"created_at": "2026-10-23T10:00:00+08:00"},
        {"created_at": "2026-10-23T00:00:00"},
        {"created_at": 1792713600},
    ],
)
def test_session_records_reject_invalid_state_and_timestamps(changes):
    with pytest.raises(ValidationError):
        SessionRecord.model_validate(session_data(**changes))


def test_timestamp_strings_round_trip_without_timezone_conversion():
    timestamp = "2026-10-23T02:00:00.000000+00:00"
    session = SessionRecord.model_validate(session_data(created_at=timestamp))
    assert session.model_dump(mode="json")["created_at"] == timestamp


def test_draft_retains_incomplete_tool_arguments_and_partial_is_excluded_from_context():
    streaming = MessageRecord.model_validate(draft_message())
    assert streaming.draft.tool_calls[0].arguments_text == '{"text":'
    partial = MessageRecord.model_validate(draft_message(status="partial", completed_at=NOW))
    assert not partial.context_eligible
    assert partial.content == []


def test_partial_draft_accepts_empty_provisional_tool_identifiers():
    data = draft_message(status="partial", completed_at=NOW)
    data["draft"]["tool_calls"][0].update(id="", name="")
    partial = MessageRecord.model_validate(data)
    assert partial.draft.tool_calls[0].id == ""
    assert partial.draft.tool_calls[0].name == ""
    event = PersistentEvent.model_validate(
        envelope(
            {"type": "message.updated", "message": data},
            step_id=data["step_id"],
            message_id=data["id"],
        )
    )
    assert PersistentEvent.model_validate_json(event.model_dump_json()) == event


@pytest.mark.parametrize(
    "changes",
    [
        {"content": [{"type": "text", "text": "premature"}]},
        {"draft": None},
        {"context_eligible": True},
        {"completed_at": NOW},
        {"status": "partial", "completed_at": None},
        {"step_id": None},
        {"origin": "runtime"},
        {"role": "tool", "origin": "tool"},
    ],
)
def test_draft_message_invariants(changes):
    with pytest.raises(ValidationError):
        MessageRecord.model_validate(draft_message(**changes))


@pytest.mark.parametrize(
    "changes",
    [
        {"content": []},
        {"draft": {"text_blocks": [], "tool_calls": []}},
        {"completed_at": None},
        {"context_eligible": False},
        {"step_id": "run_test:step:1"},
        {"origin": "model"},
        {"role": "system"},
        {"sequence": 0},
    ],
)
def test_completed_user_message_invariants(changes):
    with pytest.raises(ValidationError):
        MessageRecord.model_validate(message_data(**changes))


def test_runtime_tool_error_is_still_a_completed_message():
    message = MessageRecord.model_validate(
        message_data(
            role="tool",
            origin="runtime",
            step_id="step_1",
            content=[
                {
                    "type": "tool_result",
                    "tool_call_id": "call_1",
                    "content": "The tool outcome is unknown.",
                    "is_error": True,
                }
            ],
        )
    )
    assert message.status == "completed"
    assert message.content[0].is_error


def test_draft_indices_are_unique_across_text_and_tool_blocks():
    with pytest.raises(ValidationError):
        MessageDraft.model_validate(
            {
                "text_blocks": [{"index": 0, "text": "hi"}],
                "tool_calls": [{"index": 0, "id": None, "name": None, "arguments_text": ""}],
            }
        )


@pytest.mark.parametrize(
    "changes",
    [
        {},
        {"status": "running", "started_at": NOW},
        {"status": "cancelling", "started_at": NOW, "cancel_requested_at": NOW},
        {
            "status": "completed",
            "started_at": NOW,
            "finished_at": NOW,
            "steps": 1,
            "output_message_id": "msg_final",
            "output": OUTPUT,
        },
        {"status": "failed", "finished_at": NOW, "error": ERROR},
        {"status": "cancelled", "cancel_requested_at": NOW, "finished_at": NOW},
        {"status": "interrupted", "started_at": NOW, "finished_at": NOW, "error": ERROR},
        {
            "status": "interrupted",
            "started_at": NOW,
            "finished_at": NOW,
            "cancel_requested_at": NOW,
            "error": ERROR,
        },
    ],
)
def test_every_run_state_has_a_valid_representation(changes):
    result = RunRecord.model_validate(run_data(**changes))
    assert result.status == changes.get("status", "queued")


@pytest.mark.parametrize(
    "changes",
    [
        {"finished_at": NOW},
        {"started_at": NOW},
        {"status": "running"},
        {"status": "completed", "started_at": NOW, "finished_at": NOW},
        {"status": "failed", "finished_at": NOW},
        {"status": "failed", "error": ERROR},
        {"status": "interrupted", "finished_at": NOW, "error": ERROR},
        {"status": "cancelled", "finished_at": NOW},
        {"status": "cancelled", "finished_at": NOW, "cancel_requested_at": NOW, "error": ERROR},
        {"error": ERROR},
        {"cancel_requested_at": NOW},
        {"output_message_id": "msg_final", "output": OUTPUT},
        {"first_available_event_sequence": 2},
    ],
)
def test_run_state_rejects_contradictory_fields(changes):
    with pytest.raises(ValidationError):
        RunRecord.model_validate(run_data(**changes))


@pytest.mark.parametrize("finish_reason", ["length", "tool_calls", "other"])
def test_completed_run_requires_complete_final_output(finish_reason):
    with pytest.raises(ValidationError):
        RunRecord.model_validate(
            run_data(
                status="completed",
                started_at=NOW,
                finished_at=NOW,
                steps=1,
                output_message_id="msg_final",
                output=OUTPUT | {"finish_reason": finish_reason},
            )
        )


def test_run_config_stores_resolved_max_steps():
    assert RunConfig.model_validate(config_data()).max_steps is None
    assert RunConfig.model_validate(config_data(max_steps=100)).max_steps == 100
    invalid = config_data()
    del invalid["max_steps"]
    with pytest.raises(ValidationError):
        RunConfig.model_validate(invalid)
    with pytest.raises(ValidationError):
        RunConfig.model_validate(config_data(tools=["echo", "echo"]))


def event_examples():
    counts = {"steps": 1, "tool_calls": 1, "usage": USAGE, "duration_ms": 10}
    result = {
        "type": "tool_result",
        "tool_call_id": "call_1",
        "content": "Hello",
        "is_error": False,
    }
    tool = {"tool_call_id": "call_1", "name": "echo"}
    events = [
        ({"type": "agent.queued", "input_message_id": "msg_test"}, None, None),
        (
            {
                "type": "agent.started",
                "model": "test",
                "protocol": "openai_chat",
                "max_steps": None,
            },
            None,
            None,
        ),
        ({"type": "message.created", "message": message_data()}, None, "msg_test"),
        (
            {
                "type": "message.updated",
                "message": draft_message(status="partial", completed_at=NOW),
            },
            "run_test:step:1",
            "msg_test",
        ),
        ({"type": "agent.step.started", "step_index": 1}, "step_1", None),
        ({"type": "text.delta", "index": 0, "delta": "Hello"}, "step_1", "msg_test"),
        (
            {
                "type": "tool_call.delta",
                "index": 1,
                "id": "call_1",
                "name": "echo",
                "arguments_delta": "{",
            },
            "step_1",
            "msg_test",
        ),
        ({"type": "tool.started", **tool, "arguments": {"text": "Hello"}}, "step_1", None),
        (
            {
                "type": "tool.completed",
                **tool,
                "status": "success",
                "result": result,
                "error": None,
                "duration_ms": 1,
            },
            "step_1",
            "msg_result",
        ),
        ({"type": "tool.skipped", **tool, "reason": "run_cancelled"}, "step_1", "msg_result"),
        (
            {"type": "tool.interrupted", **tool, "reason": "executor_lost", "outcome": "unknown"},
            "step_1",
            "msg_result",
        ),
        (
            {
                "type": "agent.step.completed",
                "step_index": 1,
                "output": OUTPUT,
                "assistant_message_id": "msg_test",
                "tool_result_message_ids": [],
                "duration_ms": 5,
            },
            "step_1",
            None,
        ),
        (
            {"type": "agent.step.failed", "step_index": 1, "error": ERROR, "duration_ms": 5},
            "step_1",
            None,
        ),
        ({"type": "agent.step.cancelled", "step_index": 1, "duration_ms": 5}, "step_1", None),
        (
            {"type": "agent.step.interrupted", "step_index": 1, "error": ERROR, "duration_ms": 5},
            "step_1",
            None,
        ),
        ({"type": "agent.cancel_requested", "reason": "user_requested"}, None, None),
        (
            {
                "type": "agent.completed",
                "output_message_id": "msg_final",
                "output": OUTPUT,
                **counts,
            },
            None,
            None,
        ),
        ({"type": "agent.error", "error": ERROR, **counts}, None, None),
        ({"type": "agent.cancelled", "reason": "user_requested", **counts}, None, None),
        ({"type": "agent.interrupted", "error": ERROR, **counts}, None, None),
    ]
    return [envelope(event, step_id=step, message_id=message) for event, step, message in events]


@pytest.mark.parametrize("data", event_examples(), ids=lambda data: data["event"]["type"])
def test_all_persistent_event_payloads_round_trip(data):
    event = PersistentEvent.model_validate(data)
    assert PersistentEvent.model_validate_json(event.model_dump_json()) == event


@pytest.mark.parametrize("data", event_examples(), ids=lambda data: data["event"]["type"])
def test_event_scope_is_required_and_not_interchangeable(data):
    altered = copy.deepcopy(data)
    altered["step_id"] = "step_wrong" if data["step_id"] is None else None
    with pytest.raises(ValidationError):
        PersistentEvent.model_validate(altered)
    altered = copy.deepcopy(data)
    altered["message_id"] = "msg_wrong" if data["message_id"] is None else None
    with pytest.raises(ValidationError):
        PersistentEvent.model_validate(altered)


@pytest.mark.parametrize("field", ["session_id", "run_id", "message_id"])
def test_message_event_cannot_reference_another_record_or_owner_scope(field):
    event = envelope({"type": "message.created", "message": message_data()}, message_id="msg_test")
    event[field] = "other"
    with pytest.raises(ValidationError):
        PersistentEvent.model_validate(event)


def test_message_updated_cannot_contain_another_streaming_snapshot():
    with pytest.raises(ValidationError):
        PersistentEvent.model_validate(
            envelope(
                {"type": "message.updated", "message": draft_message()},
                step_id="run_test:step:1",
                message_id="msg_test",
            )
        )


def test_persistent_event_rejects_unrecognized_terminal_and_envelope_fields():
    event = next(data for data in event_examples() if data["event"]["type"] == "agent.completed")
    event["event"]["messages"] = []
    with pytest.raises(ValidationError):
        PersistentEvent.model_validate(event)
    event = envelope({"type": "agent.queued", "input_message_id": "msg_test"})
    event["contract_version"] = "1"
    with pytest.raises(ValidationError):
        PersistentEvent.model_validate(event)


def test_tool_result_event_validates_consistency():
    event = next(data for data in event_examples() if data["event"]["type"] == "tool.completed")
    event["event"]["result"]["tool_call_id"] = "different_call"
    with pytest.raises(ValidationError):
        PersistentEvent.model_validate(event)


def test_envelopes_and_pagination_remain_strict():
    response = ApiResponse[Page[SessionRecord]](
        request_id="req", data={"items": [session_data()], "next_cursor": None}
    )
    assert set(response.model_dump()) == {"request_id", "data"}
    assert response.data.items[0].id == "ses_test"
    page = MessagesPage(items=[message_data()], next_after_sequence=1)
    assert page.items[0].sequence == 1
    error = ErrorResponse.model_validate(
        {"request_id": "req", "error": ERROR | {"details": {"active_run_id": "run_test"}}}
    )
    assert error.error.details == {"active_run_id": "run_test"}
    with pytest.raises(ValidationError):
        MessagesPage(items=[], next_after_sequence="1")
