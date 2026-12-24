"""OpenAI Chat Completions and compatible HTTP endpoints."""

import json
from collections.abc import AsyncIterator
from contextlib import aclosing

from app.adapters.base import ModelAdapter
from app.continuations import assistant_message
from app.contracts import (
    AdapterEvent,
    ChatRequest,
    CompletedEvent,
    ModelOutput,
    TextDelta,
    TextPart,
    ToolCallDelta,
    ToolCallPart,
    ToolResultPart,
    Usage,
)
from app.errors import GatewayError


def _protocol_error() -> GatewayError:
    return GatewayError(
        "upstream_protocol_error", "The model returned an invalid or incomplete response"
    )


def _reject_constant(value: str) -> None:
    raise ValueError("Non-finite JSON number")


def _arguments(value: str) -> dict:
    result = json.loads(value, parse_constant=_reject_constant)
    if not isinstance(result, dict):
        raise ValueError("Tool arguments must be a JSON object")
    return result


def _result_text(part: ToolResultPart) -> str:
    if part.is_error:
        return json.dumps({"is_error": True, "content": part.content}, ensure_ascii=False)
    return part.content


def _check_call_ids(content: list) -> None:
    ids = [part.id for part in content if isinstance(part, ToolCallPart)]
    if len(ids) != len(set(ids)):
        raise ValueError("Duplicate tool call IDs")


def _usage(data: dict | None, *, chat: bool = False) -> Usage:
    if data is None:
        return Usage()
    return Usage(
        input_tokens=data.get("prompt_tokens" if chat else "input_tokens"),
        output_tokens=data.get("completion_tokens" if chat else "output_tokens"),
        total_tokens=data.get("total_tokens"),
    )


def _finish(reason: str, *, refused: bool = False) -> str:
    if refused:
        return "content_filter"
    if reason in {"stop", "length", "tool_calls", "content_filter"}:
        return reason
    return "other"


def _check_supported_message(data: dict) -> None:
    # Legacy function_call and audio are outside the text/function-tool contract.
    if data.get("function_call") is not None or data.get("audio") is not None:
        raise _protocol_error()
    if data.get("role") not in {None, "assistant"}:
        raise _protocol_error()


def _continuation(data: dict) -> dict[str, str]:
    return {
        key: data[key]
        for key in ("reasoning_content", "encrypted_content")
        if isinstance(data.get(key), str)
    }


class OpenAIChatAdapter(ModelAdapter):
    def _payload(self, request: ChatRequest, *, stream: bool) -> dict:
        self.validate(request)
        messages = []
        for message in request.messages:
            if message.role == "tool":
                for part in message.content:
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": part.tool_call_id,
                            "content": _result_text(part),
                        }
                    )
                continue
            text = "".join(part.text for part in message.content if isinstance(part, TextPart))
            calls = [
                {
                    "id": part.id,
                    "type": "function",
                    "function": {
                        "name": part.name,
                        "arguments": json.dumps(
                            part.arguments, ensure_ascii=False, allow_nan=False
                        ),
                    },
                }
                for part in message.content
                if isinstance(part, ToolCallPart)
            ]
            item = {"role": message.role, "content": text or (None if calls else "")}
            if calls:
                item["tool_calls"] = calls
                item.update(_continuation(message._continuation))
            messages.append(item)
        payload = {
            "model": self.config.model,
            "messages": messages,
            "stream": stream,
            self.config.chat_max_tokens_field: request.options.max_output_tokens,
        }
        for name in ("temperature", "top_p", "stop"):
            value = getattr(request.options, name)
            if value is not None:
                payload[name] = value
        if request.tools:
            payload["tools"] = [
                {"type": "function", "function": tool.model_dump()} for tool in request.tools
            ]
            payload["tool_choice"] = request.tool_choice
        if stream:
            payload["stream_options"] = {"include_usage": True}
        return payload

    @staticmethod
    def _output(data: dict) -> ModelOutput:
        try:
            choices = data["choices"]
            if len(choices) != 1:
                raise ValueError("Expected one completion")
            choice = choices[0]
            message = choice["message"]
            _check_supported_message(message)
            content = []
            if message.get("content") is not None:
                content.append(TextPart(text=message["content"]))
            refused = message.get("refusal") is not None
            if refused:
                content.append(TextPart(text=message["refusal"]))
            for call in message.get("tool_calls") or []:
                if call["type"] != "function":
                    raise ValueError("Unsupported tool")
                content.append(
                    ToolCallPart(
                        id=call["id"],
                        name=call["function"]["name"],
                        arguments=_arguments(call["function"]["arguments"]),
                    )
                )
            reason = choice["finish_reason"]
            if not isinstance(reason, str):
                raise ValueError("Missing finish reason")
            _check_call_ids(content)
            return ModelOutput(
                provider_response_id=data.get("id"),
                message=assistant_message(content, _continuation(message), "openai_chat"),
                finish_reason=_finish(reason, refused=refused),
                usage=_usage(data.get("usage"), chat=True),
            )
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            raise _protocol_error() from exc

    async def complete(self, request: ChatRequest) -> ModelOutput:
        return self._output(
            await self.transport.post(
                self.config, "/chat/completions", self._payload(request, stream=False)
            )
        )

    async def stream(self, request: ChatRequest) -> AsyncIterator[AdapterEvent]:
        payload = self._payload(request, stream=True)
        blocks: list[dict] = []
        text_indices: dict[str, int] = {}
        tool_indices: dict[int, int] = {}
        response_id = None
        usage = Usage()
        state: dict[str, list[str]] = {}
        finish_reason = None
        refused = False
        try:
            async with aclosing(
                self.transport.stream(self.config, "/chat/completions", payload)
            ) as upstream:
                async for chunk in upstream:
                    if chunk.get("id") is not None:
                        if response_id is not None and chunk["id"] != response_id:
                            raise ValueError("Response ID changed during stream")
                        response_id = chunk["id"]
                    if chunk.get("usage") is not None:
                        usage = _usage(chunk["usage"], chat=True)
                    choices = chunk["choices"]
                    if not choices:
                        continue  # The optional trailing usage chunk has no choices.
                    if len(choices) != 1 or choices[0].get("index", 0) != 0:
                        raise ValueError("Expected exactly one choice")
                    choice = choices[0]
                    delta = choice["delta"]
                    _check_supported_message(delta)
                    for key, value in _continuation(delta).items():
                        state.setdefault(key, []).append(value)
                    if finish_reason is not None:
                        raise ValueError("Content after terminal choice")
                    for field in ("content", "refusal"):
                        fragment = delta.get(field)
                        if fragment is None:
                            continue
                        if not isinstance(fragment, str):
                            raise ValueError("Non-text delta")
                        refused = refused or field == "refusal"
                        if field not in text_indices:
                            text_indices[field] = len(blocks)
                            blocks.append({"type": "text", "text": ""})
                        index = text_indices[field]
                        blocks[index]["text"] += fragment
                        if fragment:
                            yield TextDelta(index=index, delta=fragment)
                    for call in delta.get("tool_calls") or []:
                        if call.get("type", "function") != "function":
                            raise ValueError("Unsupported tool")
                        upstream_index = call["index"]
                        if type(upstream_index) is not int or upstream_index < 0:
                            raise ValueError("Invalid tool index")
                        if upstream_index not in tool_indices:
                            tool_indices[upstream_index] = len(blocks)
                            blocks.append({"type": "tool_call", "id": "", "name": "", "raw": ""})
                        index = tool_indices[upstream_index]
                        block = blocks[index]
                        function = call.get("function") or {}
                        call_id, name = call.get("id"), function.get("name")
                        fragment = function.get("arguments", "")
                        if not isinstance(fragment, str):
                            raise ValueError("Invalid argument delta")
                        for key, value in (("id", call_id), ("name", name)):
                            if value is not None:
                                if not isinstance(value, str) or (
                                    block[key] and block[key] != value
                                ):
                                    raise ValueError("Tool identity changed")
                                block[key] = value
                        block["raw"] += fragment
                        yield ToolCallDelta(
                            index=index, id=call_id, name=name, arguments_delta=fragment
                        )
                    reason = choice.get("finish_reason")
                    if reason is not None:
                        if not isinstance(reason, str):
                            raise ValueError("Invalid finish reason")
                        finish_reason = reason
            if finish_reason is None:
                raise _protocol_error()
            content = []
            for block in blocks:
                if block["type"] == "text":
                    content.append(TextPart(text=block["text"]))
                else:
                    content.append(
                        ToolCallPart(
                            id=block["id"], name=block["name"], arguments=_arguments(block["raw"])
                        )
                    )
            _check_call_ids(content)
            yield CompletedEvent(
                output=ModelOutput(
                    provider_response_id=response_id,
                    message=assistant_message(
                        content, {k: "".join(v) for k, v in state.items()}, "openai_chat"
                    ),
                    finish_reason=_finish(finish_reason, refused=refused),
                    usage=usage,
                )
            )
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            raise _protocol_error() from exc
