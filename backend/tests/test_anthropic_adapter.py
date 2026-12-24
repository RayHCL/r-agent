import copy
from typing import Any

import pytest

from app.adapters.anthropic import AnthropicAdapter
from app.config import ModelConfig
from app.contracts import ChatRequest, CompletedEvent, TextDelta, ToolCallDelta
from app.errors import GatewayError


class FakeTransport:
    def __init__(self, response=None, events=None):
        self.response = response
        self.events = events or []
        self.payload = None
        self.path = None
        self.closed = False

    async def post(self, config, path, payload):
        self.path, self.payload = path, payload
        return copy.deepcopy(self.response)

    async def stream(self, config, path, payload):
        self.path, self.payload = path, payload
        try:
            for event in self.events:
                yield copy.deepcopy(event)
        finally:
            self.closed = True


def adapter(transport):
    return AnthropicAdapter(
        ModelConfig(
            id="claude",
            protocol="anthropic_messages",
            model="configured-model",
            base_url="https://example.test/v1",
            supported_options=["max_output_tokens", "temperature", "top_p", "stop"],
            supports_tools=True,
            supports_streaming=True,
        ),
        transport,
    )


def request(**overrides):
    return ChatRequest.model_validate(
        {
            "model": "claude",
            "messages": [{"role": "user", "content": [{"type": "text", "text": "Hello"}]}],
            **overrides,
        }
    )


def response(content=None, reason="end_turn", **overrides):
    return {
        "id": "msg_1",
        "type": "message",
        "role": "assistant",
        "content": content if content is not None else [{"type": "text", "text": "Hello"}],
        "stop_reason": reason,
        "usage": {"input_tokens": 10, "output_tokens": 4},
        **overrides,
    }


def stream_events(*, tools=False, thinking=False):
    events: list[dict[str, Any]] = [
        {"type": "message_start", "message": response(content=[], reason=None)},
        {"type": "ping"},
    ]
    index = 0
    if thinking:
        events.extend(
            [
                {
                    "type": "content_block_start",
                    "index": index,
                    "content_block": {"type": "thinking", "thinking": "", "signature": ""},
                },
                {
                    "type": "content_block_delta",
                    "index": index,
                    "delta": {"type": "thinking_delta", "thinking": "private"},
                },
                {"type": "content_block_stop", "index": index},
            ]
        )
        index += 1
    events.extend(
        [
            {
                "type": "content_block_start",
                "index": index,
                "content_block": {"type": "text", "text": ""},
            },
            {
                "type": "content_block_delta",
                "index": index,
                "delta": {"type": "text_delta", "text": "Hello"},
            },
            {"type": "content_block_stop", "index": index},
        ]
    )
    if tools:
        index += 1
        events.extend(
            [
                {
                    "type": "content_block_start",
                    "index": index,
                    "content_block": {
                        "type": "tool_use",
                        "id": "call_1",
                        "name": "city",
                        "input": {},
                    },
                },
                {
                    "type": "content_block_delta",
                    "index": index,
                    "delta": {"type": "input_json_delta", "partial_json": '{"city": "'},
                },
                {
                    "type": "content_block_delta",
                    "index": index,
                    "delta": {"type": "input_json_delta", "partial_json": '上海"}'},
                },
                {"type": "content_block_stop", "index": index},
            ]
        )
    events.extend(
        [
            {
                "type": "message_delta",
                "delta": {"stop_reason": "tool_use" if tools else "end_turn"},
                "usage": {"output_tokens": 15},
            },
            {"type": "message_stop"},
        ]
    )
    return events


async def test_complete_maps_tools_and_usage():
    transport = FakeTransport(
        response=response(
            content=[
                {"type": "text", "text": "Checking"},
                {"type": "tool_use", "id": "call_1", "name": "city", "input": {"city": "上海"}},
            ],
            reason="tool_use",
            usage={
                "input_tokens": 10,
                "cache_creation_input_tokens": 20,
                "cache_read_input_tokens": 30,
                "output_tokens": 4,
            },
        )
    )
    result = await adapter(transport).complete(request())
    assert transport.path == "/messages"
    assert transport.payload["model"] == "configured-model"
    assert transport.payload["max_tokens"] == 1024
    assert result.finish_reason == "tool_calls"
    assert result.message.content[1].arguments == {"city": "上海"}
    assert result.usage.input_tokens == 60
    assert result.usage.total_tokens == 64


async def test_payload_round_trip_parallel_tool_results_and_options():
    transport = FakeTransport(response=response())
    req = request(
        messages=[
            {"role": "system", "content": [{"type": "text", "text": "Be concise"}]},
            {"role": "user", "content": [{"type": "text", "text": "Get both"}]},
            {
                "role": "assistant",
                "content": [
                    {"type": "tool_call", "id": "c1", "name": "city", "arguments": {}},
                    {"type": "tool_call", "id": "c2", "name": "city", "arguments": {}},
                ],
            },
            {
                "role": "tool",
                "content": [{"type": "tool_result", "tool_call_id": "c1", "content": "ok"}],
            },
            {
                "role": "tool",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_call_id": "c2",
                        "content": "failed",
                        "is_error": True,
                    }
                ],
            },
        ],
        tools=[{"name": "city", "parameters": {"type": "object", "properties": {}}}],
        tool_choice="required",
        options={"max_output_tokens": 32, "temperature": 0.5, "stop": ["END"]},
    )
    await adapter(transport).complete(req)
    payload = transport.payload
    assert payload["system"] == [{"type": "text", "text": "Be concise"}]
    assert payload["tool_choice"] == {"type": "any"}
    assert payload["tools"][0]["input_schema"] == {"type": "object", "properties": {}}
    assert payload["temperature"] == 0.5
    assert payload["stop_sequences"] == ["END"]
    assert payload["messages"][-1]["role"] == "user"
    assert len(payload["messages"][-1]["content"]) == 2
    assert payload["messages"][-1]["content"][1]["is_error"] is True


async def test_stream_accumulates_text_tools_and_cumulative_usage():
    transport = FakeTransport(events=stream_events(tools=True, thinking=True))
    events = [event async for event in adapter(transport).stream(request(stream=True))]
    assert events[0] == TextDelta(index=0, delta="Hello")
    assert events[1] == ToolCallDelta(index=1, id="call_1", name="city")
    assert events[2].arguments_delta + events[3].arguments_delta == '{"city": "上海"}'
    completed = events[-1]
    assert isinstance(completed, CompletedEvent)
    assert completed.output.message.content[1].arguments == {"city": "上海"}
    assert completed.output.usage.output_tokens == 15
    assert completed.output.usage.total_tokens == 25
    assert completed.output.finish_reason == "tool_calls"


@pytest.mark.parametrize("cutoff", [0, 1, 3, -1, -2])
async def test_truncated_stream_never_reports_success(cutoff):
    transport = FakeTransport(events=stream_events()[:cutoff])
    with pytest.raises(GatewayError) as caught:
        _ = [event async for event in adapter(transport).stream(request(stream=True))]
    assert caught.value.detail.code == "upstream_protocol_error"


async def test_invalid_tool_arguments_are_rejected():
    events = stream_events(tools=True)
    for event in events:
        if event.get("delta", {}).get("partial_json") == '上海"}':
            event["delta"]["partial_json"] = "broken"
    transport = FakeTransport(events=events)
    with pytest.raises(GatewayError) as caught:
        _ = [event async for event in adapter(transport).stream(request(stream=True))]
    assert caught.value.detail.code == "upstream_protocol_error"


@pytest.mark.parametrize(
    "content",
    [
        [{"type": "server_tool_use", "name": "web_search", "id": "call", "input": {}}],
        [{"type": "tool_use", "id": "call", "name": "city", "input": [1]}],
        [{"type": "text", "text": 123}],
    ],
)
async def test_unsupported_or_malformed_output_fails_explicitly(content):
    transport = FakeTransport(response=response(content=content))
    with pytest.raises(GatewayError) as caught:
        await adapter(transport).complete(request())
    assert caught.value.detail.code == "upstream_protocol_error"


@pytest.mark.parametrize("options", [{"temperature": 1.5}, {"temperature": 0.5, "top_p": 0.5}])
def test_unsupported_sampling_options_rejected(options):
    with pytest.raises(GatewayError) as caught:
        adapter(FakeTransport()).validate(request(options=options))
    assert caught.value.detail.code == "unsupported_option"


async def test_empty_tool_arguments_produce_valid_json_delta():
    events = stream_events(tools=True)
    events = [e for e in events if e.get("delta", {}).get("type") != "input_json_delta"]
    result = [
        event async for event in adapter(FakeTransport(events=events)).stream(request(stream=True))
    ]
    assert [e.arguments_delta for e in result if isinstance(e, ToolCallDelta)] == ["", "{}"]
    assert result[-1].output.message.content[1].arguments == {}


async def test_message_stop_without_reason_or_closed_block_is_rejected():
    events = stream_events()
    events = [e for e in events if e["type"] != "content_block_stop"]
    with pytest.raises(GatewayError):
        _ = [
            event
            async for event in adapter(FakeTransport(events=events)).stream(request(stream=True))
        ]


async def test_closing_adapter_stream_closes_transport_immediately():
    transport = FakeTransport(events=stream_events())
    stream = adapter(transport).stream(request(stream=True))
    assert isinstance(await anext(stream), TextDelta)
    await stream.aclose()
    assert transport.closed


async def test_completed_stream_closes_transport_without_consuming_trailing_events():
    transport = FakeTransport(events=[*stream_events(), {"type": "error"}])
    result = [event async for event in adapter(transport).stream(request(stream=True))]
    assert isinstance(result[-1], CompletedEvent)
    assert transport.closed


@pytest.mark.parametrize("first", ["assistant", "user"])
def test_assistant_prefill_or_assistant_first_history_is_rejected(first):
    messages = [
        {"role": first, "content": [{"type": "text", "text": "Hello"}]},
        {"role": "assistant", "content": [{"type": "text", "text": "Prefill"}]},
    ]
    with pytest.raises(GatewayError) as caught:
        adapter(FakeTransport()).validate(request(messages=messages))
    assert caught.value.detail.code == "unsupported_history"
