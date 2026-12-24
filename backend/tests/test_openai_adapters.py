import json

import httpx
import pytest

from app.adapters.openai_chat import OpenAIChatAdapter
from app.adapters.openai_responses import OpenAIResponsesAdapter
from app.config import ModelConfig
from app.contracts import ChatRequest, CompletedEvent, TextDelta, ToolCallDelta
from app.errors import GatewayError
from app.transport import HTTPTransport


def config(protocol="openai_chat", **kwargs):
    return ModelConfig(
        id="test",
        protocol=protocol,
        model="upstream-model",
        base_url="https://model.test/v1",
        **kwargs,
    )


def request(**kwargs):
    return ChatRequest.model_validate(
        {
            "model": "test",
            "messages": [{"role": "user", "content": [{"type": "text", "text": "Hi"}]}],
            **kwargs,
        }
    )


def chunk(delta, finish=None, **kwargs):
    return {
        "id": "chat-123",
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
        **kwargs,
    }


def sse(events, *, done=False):
    body = "".join("data: " + json.dumps(event, ensure_ascii=False) + "\n\n" for event in events)
    if done:
        body += "data: [DONE]\n\n"
    return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body)


def response_output(*items, status="completed", **kwargs):
    return {"id": "resp-123", "status": status, "output": list(items), **kwargs}


def message_item(text):
    return {
        "type": "message",
        "role": "assistant",
        "content": [{"type": "output_text", "text": text}],
    }


def history():
    return [
        {"role": "system", "content": [{"type": "text", "text": "Be helpful"}]},
        {"role": "user", "content": [{"type": "text", "text": "Weather?"}]},
        {
            "role": "assistant",
            "content": [
                {"type": "text", "text": "Checking"},
                {
                    "type": "tool_call",
                    "id": "call-1",
                    "name": "weather",
                    "arguments": {"city": "上海"},
                },
            ],
        },
        {
            "role": "tool",
            "content": [
                {
                    "type": "tool_result",
                    "tool_call_id": "call-1",
                    "content": "Unavailable",
                    "is_error": True,
                },
            ],
        },
    ]


async def test_chat_request_mapping_and_normalization(monkeypatch):
    monkeypatch.setenv("TEST_MODEL_KEY", "server-key")

    def handler(req):
        assert str(req.url) == "https://model.test/v1/chat/completions"
        assert req.headers["authorization"] == "Bearer server-key"
        body = json.loads(req.content)
        assert body["model"] == "upstream-model"
        assert body["max_tokens"] == 1024
        assert body["messages"][2]["tool_calls"][0]["function"]["arguments"] == '{"city": "上海"}'
        assert json.loads(body["messages"][3]["content"])["is_error"] is True
        assert body["tools"][0]["function"]["name"] == "weather"
        assert body["tool_choice"] == "required"
        return httpx.Response(
            200,
            json={
                "id": "chat-1",
                "choices": [
                    {
                        "message": {"role": "assistant", "content": "Try later"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 8, "completion_tokens": 2, "total_tokens": 10},
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        adapter = OpenAIChatAdapter(
            config(api_key_env="TEST_MODEL_KEY", chat_max_tokens_field="max_tokens"),
            HTTPTransport(client),
        )
        result = await adapter.complete(
            request(messages=history(), tools=[{"name": "weather"}], tool_choice="required")
        )
    assert result.message.content[0].text == "Try later"
    assert result.usage.total_tokens == 10


async def test_chat_stream_parallel_tools_and_trailing_usage():
    events = [
        chunk({"role": "assistant", "content": "Checking "}),
        chunk({"content": "weather"}),
        chunk(
            {
                "tool_calls": [
                    {
                        "index": 0,
                        "id": "a",
                        "type": "function",
                        "function": {"name": "weather", "arguments": '{"city":'},
                    },
                    {
                        "index": 1,
                        "id": "b",
                        "type": "function",
                        "function": {"name": "weather", "arguments": '{"city":'},
                    },
                ]
            }
        ),
        chunk(
            {
                "tool_calls": [
                    {"index": 1, "function": {"arguments": '"北京"}'}},
                    {"index": 0, "function": {"arguments": '"上海"}'}},
                ]
            }
        ),
        chunk({}, "tool_calls"),
        {
            "id": "chat-123",
            "choices": [],
            "usage": {"prompt_tokens": 4, "completion_tokens": 6, "total_tokens": 10},
        },
    ]
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: sse(events, done=True))
    ) as client:
        adapter = OpenAIChatAdapter(config(), HTTPTransport(client))
        output = [event async for event in adapter.stream(request(stream=True))]
    assert [event.delta for event in output if isinstance(event, TextDelta)] == [
        "Checking ",
        "weather",
    ]
    tool_events = [event for event in output if isinstance(event, ToolCallDelta)]
    assert [event.index for event in tool_events] == [1, 2, 2, 1]
    completed = output[-1]
    assert isinstance(completed, CompletedEvent)
    assert completed.output.finish_reason == "tool_calls"
    assert completed.output.message.content[1].arguments == {"city": "上海"}
    assert completed.output.message.content[2].arguments == {"city": "北京"}
    assert completed.output.usage.total_tokens == 10


@pytest.mark.parametrize(
    "events",
    [
        [chunk({"content": "partial"})],
        [
            chunk(
                {
                    "tool_calls": [
                        {"index": 0, "id": "a", "function": {"name": "f", "arguments": "{"}}
                    ]
                }
            ),
            chunk({}, "tool_calls"),
        ],
        [chunk({"audio": {"data": "unsupported"}}), chunk({}, "stop")],
        [
            chunk(
                {
                    "tool_calls": [
                        {"index": 0, "id": "a", "function": {"name": "f", "arguments": "[]"}}
                    ]
                }
            ),
            chunk({}, "tool_calls"),
        ],
    ],
)
async def test_chat_stream_rejects_incomplete_or_invalid_output(events):
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: sse(events))) as client:
        adapter = OpenAIChatAdapter(config(), HTTPTransport(client))
        with pytest.raises(GatewayError) as error:
            _ = [event async for event in adapter.stream(request(stream=True))]
    assert error.value.detail.code == "upstream_protocol_error"


async def test_chat_refusal_preserved():
    raw = {
        "id": "chat-refusal",
        "choices": [
            {
                "message": {"role": "assistant", "content": None, "refusal": "Cannot help"},
                "finish_reason": "stop",
            }
        ],
    }
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json=raw))
    ) as client:
        result = await OpenAIChatAdapter(config(), HTTPTransport(client)).complete(request())
    assert result.finish_reason == "content_filter"
    assert result.message.content[0].text == "Cannot help"
    assert result.usage.input_tokens is None


async def test_responses_request_mapping_and_output():
    def handler(req):
        assert str(req.url) == "https://model.test/v1/responses"
        body = json.loads(req.content)
        assert body["store"] is False
        assert body["input"][2] == {"role": "assistant", "content": "Checking"}
        assert body["input"][3]["call_id"] == "call-1"
        assert body["input"][4]["type"] == "function_call_output"
        assert json.loads(body["input"][4]["output"])["is_error"] is True
        assert body["tools"][0]["strict"] is False
        return httpx.Response(
            200,
            json=response_output(
                {"type": "reasoning", "summary": []},
                {
                    "type": "function_call",
                    "id": "fc-new",
                    "call_id": "call-2",
                    "name": "weather",
                    "arguments": '{"city":"北京"}',
                },
            ),
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        adapter = OpenAIResponsesAdapter(config("openai_responses"), HTTPTransport(client))
        result = await adapter.complete(request(messages=history(), tools=[{"name": "weather"}]))
    assert result.finish_reason == "tool_calls"
    assert result.message.content[0].id == "call-2"


async def test_responses_stream_indices_skip_reasoning_and_keep_tools():
    final = response_output(
        {"type": "reasoning", "summary": []},
        message_item("你好"),
        {
            "type": "function_call",
            "call_id": "call-2",
            "name": "weather",
            "arguments": '{"city":"上海"}',
        },
        usage={"input_tokens": 2, "output_tokens": 3, "total_tokens": 5},
    )
    events = [
        {"type": "response.output_item.added", "output_index": 0, "item": {"type": "reasoning"}},
        {
            "type": "response.output_item.added",
            "output_index": 1,
            "item": {"type": "message", "content": []},
        },
        {
            "type": "response.content_part.added",
            "output_index": 1,
            "content_index": 0,
            "part": {"type": "output_text", "text": ""},
        },
        {
            "type": "response.output_text.delta",
            "output_index": 1,
            "content_index": 0,
            "delta": "你好",
        },
        {
            "type": "response.output_item.added",
            "output_index": 2,
            "item": {
                "type": "function_call",
                "call_id": "call-2",
                "name": "weather",
                "arguments": "",
            },
        },
        {"type": "response.function_call_arguments.delta", "output_index": 2, "delta": '{"city":'},
        {"type": "response.function_call_arguments.delta", "output_index": 2, "delta": '"上海"}'},
        {"type": "response.completed", "response": final},
    ]
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: sse(events))) as client:
        adapter = OpenAIResponsesAdapter(config("openai_responses"), HTTPTransport(client))
        output = [event async for event in adapter.stream(request(stream=True))]
    assert output[0] == TextDelta(index=0, delta="你好")
    assert output[1].index == 1
    assert output[-1].output.message.content[1].arguments == {"city": "上海"}
    assert output[-1].output.usage.total_tokens == 5


@pytest.mark.parametrize(
    "reason,expected",
    [("max_output_tokens", "length"), ("content_filter", "content_filter"), ("unknown", "other")],
)
async def test_responses_incomplete_is_terminal(reason, expected):
    final = response_output(
        message_item("partial"), status="incomplete", incomplete_details={"reason": reason}
    )
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _: sse([{"type": "response.incomplete", "response": final}])
        )
    ) as client:
        adapter = OpenAIResponsesAdapter(config("openai_responses"), HTTPTransport(client))
        output = [event async for event in adapter.stream(request(stream=True))]
    assert output[-1].output.finish_reason == expected


@pytest.mark.parametrize(
    "events,code",
    [
        ([{"type": "response.created"}], "upstream_protocol_error"),
        (
            [{"type": "response.failed", "response": {"error": {"message": "private"}}}],
            "upstream_error",
        ),
        (
            [
                {
                    "type": "response.output_item.added",
                    "output_index": 0,
                    "item": {"type": "computer_call"},
                }
            ],
            "upstream_protocol_error",
        ),
        (
            [
                {
                    "type": "response.completed",
                    "response": response_output(
                        {"type": "function_call", "call_id": "a", "name": "f", "arguments": "{"}
                    ),
                }
            ],
            "upstream_protocol_error",
        ),
    ],
)
async def test_responses_rejects_invalid_or_interrupted_streams(events, code):
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: sse(events))) as client:
        adapter = OpenAIResponsesAdapter(config("openai_responses"), HTTPTransport(client))
        with pytest.raises(GatewayError) as error:
            _ = [event async for event in adapter.stream(request(stream=True))]
    assert error.value.detail.code == code
    assert "private" not in error.value.detail.message


def test_responses_rejects_stop_even_when_model_config_claims_support():
    adapter = OpenAIResponsesAdapter(
        config("openai_responses", supported_options=["max_output_tokens", "stop"]), None
    )
    with pytest.raises(GatewayError) as error:
        adapter.validate(request(options={"stop": ["STOP"]}))
    assert error.value.status_code == 422


@pytest.mark.parametrize(
    "adapter_type,protocol,events",
    [
        (OpenAIChatAdapter, "openai_chat", [chunk({"content": "hello"})]),
        (
            OpenAIResponsesAdapter,
            "openai_responses",
            [
                {
                    "type": "response.content_part.added",
                    "output_index": 0,
                    "content_index": 0,
                    "part": {"type": "output_text", "text": ""},
                },
                {
                    "type": "response.output_text.delta",
                    "output_index": 0,
                    "content_index": 0,
                    "delta": "hello",
                },
            ],
        ),
    ],
)
async def test_closing_adapter_stream_closes_upstream(adapter_type, protocol, events):
    class ClosingTransport:
        closed = False

        async def stream(self, *_):
            try:
                for event in events:
                    yield event
            finally:
                self.closed = True

    transport = ClosingTransport()
    adapter = adapter_type(config(protocol), transport)
    stream = adapter.stream(request(stream=True))
    await anext(stream)
    await stream.aclose()
    assert transport.closed


async def test_responses_final_output_cannot_change_streamed_block_indices():
    events = [
        {
            "type": "response.output_item.added",
            "output_index": 1,
            "item": {"type": "function_call", "call_id": "a", "name": "f", "arguments": "{}"},
        },
        {
            "type": "response.completed",
            "response": response_output(
                message_item("unannounced"),
                {"type": "function_call", "call_id": "a", "name": "f", "arguments": "{}"},
            ),
        },
    ]
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: sse(events))) as client:
        adapter = OpenAIResponsesAdapter(config("openai_responses"), HTTPTransport(client))
        with pytest.raises(GatewayError) as error:
            _ = [event async for event in adapter.stream(request(stream=True))]
    assert error.value.detail.code == "upstream_protocol_error"


def test_chat_rejects_duplicate_tool_call_ids():
    call = {"id": "same-id", "type": "function", "function": {"name": "f", "arguments": "{}"}}
    with pytest.raises(GatewayError):
        OpenAIChatAdapter._output(
            {
                "choices": [
                    {
                        "message": {"role": "assistant", "tool_calls": [call, call]},
                        "finish_reason": "tool_calls",
                    }
                ],
            }
        )
