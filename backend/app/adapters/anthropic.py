"""Anthropic Messages mapping for the text / client-tool contract.

Signed continuation blocks stay private and retain their original positions.
"""

import json
from collections.abc import AsyncIterator
from contextlib import aclosing
from typing import Any

from app.adapters.base import ModelAdapter
from app.continuations import assistant_message
from app.contracts import (
    AdapterEvent,
    ChatRequest,
    CompletedEvent,
    FinishReason,
    ModelOutput,
    TextDelta,
    TextPart,
    ToolCallDelta,
    ToolCallPart,
    ToolResultPart,
    Usage,
)
from app.errors import GatewayError

_PRIVATE_BLOCKS = {"thinking", "redacted_thinking"}
_FINISH_REASONS: dict[str, FinishReason] = {
    "end_turn": "stop",
    "stop_sequence": "stop",
    "tool_use": "tool_calls",
    "max_tokens": "length",
    "model_context_window_exceeded": "length",
    "refusal": "content_filter",
}


def _protocol_error() -> GatewayError:
    return GatewayError(
        "upstream_protocol_error", "The model returned an invalid or unsupported Messages response."
    )


def _reject_json_constant(value: str) -> None:
    raise _protocol_error()


def _usage(raw: dict[str, Any]) -> Usage:
    # Anthropic reports cached and uncached input separately. Do not sum the
    # cache_creation TTL breakdown again: it is already in its parent count.
    count = raw.get("input_tokens")
    input_tokens = None
    if count is not None:
        counts = [
            count,
            raw.get("cache_creation_input_tokens") or 0,
            raw.get("cache_read_input_tokens") or 0,
        ]
        if any(type(value) is not int or value < 0 for value in counts):
            raise _protocol_error()
        input_tokens = sum(counts)
    output_tokens = raw.get("output_tokens")
    # Validate before adding so malformed usage cannot be coerced into numbers.
    result = Usage(input_tokens=input_tokens, output_tokens=output_tokens)
    if input_tokens is not None and output_tokens is not None:
        result.total_tokens = input_tokens + output_tokens
    return result


def _output(raw: dict[str, Any]) -> ModelOutput:
    if raw.get("type") != "message" or raw.get("role") != "assistant":
        raise _protocol_error()
    if not isinstance(raw.get("id"), str) or not raw["id"]:
        raise _protocol_error()
    reason = raw.get("stop_reason")
    if not isinstance(reason, str) or not reason:
        raise _protocol_error()
    content: list[TextPart | ToolCallPart] = []
    if not isinstance(raw.get("content"), list):
        raise _protocol_error()
    hidden = []
    for index, block in enumerate(raw["content"]):
        kind = block["type"]
        if kind == "text":
            content.append(TextPart(text=block["text"]))
        elif kind == "tool_use":
            content.append(
                ToolCallPart(id=block["id"], name=block["name"], arguments=block["input"])
            )
        elif kind in _PRIVATE_BLOCKS:
            fields = {"type", "thinking", "signature"} if kind == "thinking" else {"type", "data"}
            hidden.append([index, {key: block[key] for key in fields if key in block}])
        else:
            raise _protocol_error()
    if not content:
        content.append(TextPart(text=""))
    return ModelOutput(
        provider_response_id=raw["id"],
        message=assistant_message(
            content, {"blocks": hidden} if hidden else {}, "anthropic_messages"
        ),
        finish_reason=_FINISH_REASONS.get(reason, "other"),
        usage=_usage(raw.get("usage") or {}),
    )


class AnthropicAdapter(ModelAdapter):
    def validate(self, request: ChatRequest) -> None:
        super().validate(request)
        dialogue = [message for message in request.messages if message.role != "system"]
        if dialogue[0].role != "user" or dialogue[-1].role not in {"user", "tool"}:
            raise GatewayError(
                "unsupported_history",
                "Messages requires a user-first conversation ending in a user message "
                "or tool result.",
                422,
            )
        if request.options.temperature is not None and request.options.temperature > 1:
            raise GatewayError(
                "unsupported_option", "Messages temperature must be between 0 and 1.", 422
            )
        if request.options.temperature is not None and request.options.top_p is not None:
            raise GatewayError(
                "unsupported_option", "Choose either temperature or top_p for Messages.", 422
            )

    def _payload(self, request: ChatRequest, *, stream: bool) -> dict[str, Any]:
        self.validate(request)
        messages: list[dict[str, Any]] = []
        system: list[dict[str, Any]] = []
        for message in request.messages:
            blocks: list[dict[str, Any]] = []
            for part in message.content:
                if isinstance(part, TextPart):
                    blocks.append({"type": "text", "text": part.text})
                elif isinstance(part, ToolCallPart):
                    blocks.append(
                        {
                            "type": "tool_use",
                            "id": part.id,
                            "name": part.name,
                            "input": part.arguments,
                        }
                    )
                elif isinstance(part, ToolResultPart):
                    blocks.append(
                        {
                            "type": "tool_result",
                            "tool_use_id": part.tool_call_id,
                            "content": part.content,
                            "is_error": part.is_error,
                        }
                    )
            for index, block in message._continuation.get("blocks", []):
                blocks.insert(index, block)
            if message.role == "system":
                system.extend(blocks)
                continue
            role = "user" if message.role == "tool" else message.role
            if messages and messages[-1]["role"] == role:
                messages[-1]["content"].extend(blocks)
            else:
                messages.append({"role": role, "content": blocks})
        payload: dict[str, Any] = {
            "model": self.config.model,
            "messages": messages,
            "max_tokens": request.options.max_output_tokens,
            "stream": stream,
        }
        if system:
            payload["system"] = system
        for option in ("temperature", "top_p"):
            value = getattr(request.options, option)
            if value is not None:
                payload[option] = value
        if request.options.stop is not None:
            payload["stop_sequences"] = request.options.stop
        if request.tools:
            payload["tools"] = [
                {
                    "name": tool.name,
                    "description": tool.description,
                    "input_schema": tool.parameters,
                }
                for tool in request.tools
            ]
            choice = "any" if request.tool_choice == "required" else request.tool_choice
            payload["tool_choice"] = {"type": choice}
        return payload

    async def complete(self, request: ChatRequest) -> ModelOutput:
        raw = await self.transport.post(
            self.config, "/messages", self._payload(request, stream=False)
        )
        try:
            return _output(raw)
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            raise _protocol_error() from exc

    async def stream(self, request: ChatRequest) -> AsyncIterator[AdapterEvent]:
        raw_message: dict[str, Any] | None = None
        blocks: dict[int, dict[str, Any]] = {}
        public_indices: dict[int, int] = {}
        argument_fragments: dict[int, str] = {}
        closed: set[int] = set()
        has_stop_reason = False
        payload = self._payload(request, stream=True)
        try:
            async with aclosing(self.transport.stream(self.config, "/messages", payload)) as events:
                async for event in events:
                    kind = event.get("type")
                    if kind == "message_start":
                        if raw_message is not None:
                            raise _protocol_error()
                        raw_message = dict(event["message"])
                        if (
                            raw_message.get("type") != "message"
                            or raw_message.get("role") != "assistant"
                            or raw_message.get("content") != []
                        ):
                            raise _protocol_error()
                        raw_message["usage"] = dict(raw_message.get("usage") or {})
                    elif kind in {
                        "content_block_start",
                        "content_block_delta",
                        "content_block_stop",
                    }:
                        if raw_message is None or has_stop_reason:
                            raise _protocol_error()
                        index = event["index"]
                        if type(index) is not int or index < 0:
                            raise _protocol_error()
                        if kind == "content_block_start":
                            if index in blocks or index != len(blocks):
                                raise _protocol_error()
                            block = dict(event["content_block"])
                            block_kind = block["type"]
                            blocks[index] = block
                            if block_kind in _PRIVATE_BLOCKS:
                                continue
                            public_index = len(public_indices)
                            public_indices[index] = public_index
                            if block_kind == "text":
                                text = TextPart(text=block["text"]).text
                                if text:
                                    yield TextDelta(index=public_index, delta=text)
                            elif block_kind == "tool_use":
                                tool = ToolCallPart(
                                    id=block["id"], name=block["name"], arguments=block["input"]
                                )
                                argument_fragments[index] = ""
                                yield ToolCallDelta(index=public_index, id=tool.id, name=tool.name)
                            else:
                                raise _protocol_error()
                        else:
                            if index not in blocks or index in closed:
                                raise _protocol_error()
                            block = blocks[index]
                            block_kind = block["type"]
                            if kind == "content_block_stop":
                                closed.add(index)
                                if block_kind == "tool_use":
                                    fragment = argument_fragments[index]
                                    if fragment:
                                        block["input"] = json.loads(
                                            fragment, parse_constant=_reject_json_constant
                                        )
                                    # Empty-argument tools may have no deltas at all.
                                    ToolCallPart(
                                        id=block["id"], name=block["name"], arguments=block["input"]
                                    )
                                    if not fragment:
                                        yield ToolCallDelta(
                                            index=public_indices[index],
                                            arguments_delta=json.dumps(
                                                block["input"], ensure_ascii=False
                                            ),
                                        )
                                continue
                            delta = event["delta"]
                            delta_kind = delta["type"]
                            if block_kind in _PRIVATE_BLOCKS:
                                if delta_kind not in {"thinking_delta", "signature_delta"}:
                                    raise _protocol_error()
                                key = delta_kind.removesuffix("_delta")
                                block[key] = block.get(key, "") + delta[key]
                                continue
                            if block_kind == "text" and delta_kind == "text_delta":
                                text = TextPart(text=delta["text"]).text
                                block["text"] += text
                                yield TextDelta(index=public_indices[index], delta=text)
                            elif block_kind == "tool_use" and delta_kind == "input_json_delta":
                                fragment = delta["partial_json"]
                                if not isinstance(fragment, str):
                                    raise _protocol_error()
                                argument_fragments[index] += fragment
                                yield ToolCallDelta(
                                    index=public_indices[index], arguments_delta=fragment
                                )
                            else:
                                raise _protocol_error()
                    elif kind == "message_delta":
                        if raw_message is None or len(closed) != len(blocks):
                            raise _protocol_error()
                        delta = event["delta"]
                        if delta.get("stop_reason") is not None:
                            raw_message["stop_reason"] = delta["stop_reason"]
                            has_stop_reason = True
                        # Usage snapshots are cumulative, so replace rather than add.
                        raw_message["usage"].update(event.get("usage") or {})
                    elif kind == "message_stop":
                        if raw_message is None or not has_stop_reason or len(closed) != len(blocks):
                            raise _protocol_error()
                        raw_message["content"] = list(blocks.values())
                        yield CompletedEvent(output=_output(raw_message))
                        return
                    elif kind == "error":
                        # Normally handled by HTTPTransport; still fail if a custom
                        # transport passes an error event through.
                        raise GatewayError("upstream_error", "The model failed while streaming.")
                    # Ignore unknown top-level events (including ping) for protocol
                    # forward compatibility; unknown content is never discarded.
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            raise _protocol_error() from exc
        raise GatewayError("upstream_protocol_error", "The model stream ended before message_stop.")
