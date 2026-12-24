import math

import pytest
from pydantic import ValidationError

from app.contracts import (
    ApiResponse,
    ChatRequest,
    ChatResponse,
    ErrorDetail,
    ErrorResponse,
    StreamEvent,
)


def message(role, *parts):
    return {"role": role, "content": list(parts)}


def text(value="hello"):
    return {"type": "text", "text": value}


def call(id="call_1"):
    return {"type": "tool_call", "id": id, "name": "weather", "arguments": {"city": "杭州"}}


def result(id="call_1"):
    return {"type": "tool_result", "tool_call_id": id, "content": "sunny"}


def test_parallel_tools_roundtrip():
    request = ChatRequest.model_validate(
        {
            "model": "test",
            "messages": [
                message("system", text("be helpful")),
                message("user", text()),
                message("assistant", text("checking"), call("a"), call("b")),
                message("tool", result("b")),
                message("tool", result("a")),
            ],
        }
    )
    assert request.messages[-1].content[0].tool_call_id == "a"


@pytest.mark.parametrize(
    "messages",
    [
        [message("tool", result())],
        [message("user", call())],
        [message("assistant", result())],
        [message("assistant", call())],
        [message("assistant", call()), message("user", text())],
        [message("assistant", call()), message("tool", result(), result())],
        [message("assistant", call(), call()), message("tool", result())],
        [message("user", text()), message("system", text())],
        [message("system", text())],
    ],
)
def test_reject_invalid_message_history(messages):
    with pytest.raises(ValidationError):
        ChatRequest.model_validate({"model": "test", "messages": messages})


@pytest.mark.parametrize(
    "extra",
    [
        {"api_key": "secret"},
        {"base_url": "http://localhost"},
        {"stream": "true"},
        {"options": {"unknown": True}},
        {"options": {"max_output_tokens": True}},
        {"options": {"temperature": math.nan}},
        {"options": {"stop": [""]}},
        {"tool_choice": "required"},
        {"tools": [{"name": "same"}, {"name": "same"}]},
        {"tools": [{"name": "tool", "parameters": {"type": "array"}}]},
    ],
)
def test_reject_unknown_or_invalid_options(extra):
    with pytest.raises(ValidationError):
        ChatRequest.model_validate(
            {"model": "test", "messages": [message("user", text())], **extra}
        )


@pytest.mark.parametrize(
    ("contract", "data", "expected_fields"),
    [
        (
            ApiResponse[dict[str, str]],
            {"request_id": "req", "data": {"id": "ses_test"}},
            {"request_id", "data"},
        ),
        (
            ErrorResponse,
            {
                "request_id": "req",
                "error": {"code": "invalid_request", "message": "Invalid request."},
            },
            {"request_id", "error"},
        ),
        (
            ChatResponse,
            {
                "request_id": "req",
                "model": "test",
                "protocol": "openai_chat",
                "output": {"message": message("assistant", text()), "finish_reason": "stop"},
            },
            {"request_id", "model", "protocol", "output"},
        ),
        (
            StreamEvent,
            {
                "request_id": "req",
                "sequence": 0,
                "event": {"type": "text.delta", "index": 0, "delta": "Hello"},
            },
            {"request_id", "sequence", "event"},
        ),
    ],
)
def test_public_envelopes_use_one_unversioned_contract(contract, data, expected_fields):
    parsed = contract.model_validate(data)
    assert set(parsed.model_dump(mode="json")) == expected_fields
    assert "contract_version" not in contract.model_json_schema()["properties"]
    with pytest.raises(ValidationError):
        contract.model_validate(data | {"contract_version": "1"})


def test_shared_error_details_accept_safe_structured_metadata():
    detail = ErrorDetail(
        code="session_busy",
        message="The session has an active run.",
        details={"active_run_id": "run_test", "sequence": 7, "retry": False, "cursor": None},
    )
    response = ErrorResponse(request_id="req", error=detail)
    assert ErrorResponse.model_validate_json(response.model_dump_json()) == response
    assert ErrorDetail(code="unknown", message="No details.").details is None


@pytest.mark.parametrize("details", [[], "internal debug text", {"invalid": object()}])
def test_shared_error_details_reject_non_object_or_non_json_values(details):
    with pytest.raises(ValidationError):
        ErrorDetail(code="unknown", message="Safe message.", details=details)


def test_generic_api_response_keeps_strict_payload_and_request_id():
    with pytest.raises(ValidationError):
        ApiResponse[int](request_id="req", data="1")
    with pytest.raises(ValidationError):
        ApiResponse[int](request_id="", data=1)
