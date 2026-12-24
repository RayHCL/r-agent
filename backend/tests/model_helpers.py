"""Reusable mock provider payloads for HTTP and execution tests."""

import json

import httpx

from app.config import ModelConfig


def model_config(**values):
    return ModelConfig(
        **{
            "id": "test",
            "model": "upstream-model",
            "protocol": "openai_chat",
            "base_url": "https://upstream.test/v1",
            **values,
        }
    )


def model_stream(*deltas, finish="stop", usage=None, response_id="chat_1"):
    events = [
        {
            "id": response_id,
            "choices": [{"index": 0, "delta": delta, "finish_reason": None}],
        }
        for delta in deltas
    ]
    events.append(
        {
            "id": response_id,
            "choices": [{"index": 0, "delta": {}, "finish_reason": finish}],
        }
    )
    if usage is not None:
        events.append({"id": response_id, "choices": [], "usage": usage})
    content = "".join(f"data: {json.dumps(event)}\n\n" for event in events)
    return httpx.Response(
        200,
        text=content + "data: [DONE]\n\n",
        headers={"content-type": "text/event-stream"},
    )


def tool_call(name="echo", arguments=None, call_id="call_1", index=0):
    return {
        "index": index,
        "id": call_id,
        "type": "function",
        "function": {
            "name": name,
            "arguments": json.dumps(arguments if arguments is not None else {"text": "hello"}),
        },
    }
