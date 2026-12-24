"""Stateless OpenAI Responses text/function-tool adapter (store=false)."""

import json
from collections.abc import AsyncIterator
from contextlib import aclosing

from app.adapters.base import ModelAdapter
from app.adapters.openai_chat import (
    _arguments,
    _check_call_ids,
    _protocol_error,
    _result_text,
    _usage,
)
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
)
from app.errors import GatewayError


def _flush_text(items: list[dict], role: str, text_parts: list[str]) -> None:
    if text_parts:
        items.append({"role": role, "content": "".join(text_parts)})
        text_parts.clear()


class OpenAIResponsesAdapter(ModelAdapter):
    def validate(self, request: ChatRequest) -> None:
        super().validate(request)
        if request.options.stop is not None:
            raise GatewayError(
                "unsupported_option", "The Responses protocol does not support stop sequences", 422
            )

    def _payload(self, request: ChatRequest, *, stream: bool) -> dict:
        self.validate(request)
        items = []
        for message in request.messages:
            text_parts = []
            reasoning = message._continuation.get("reasoning", {})
            for index, part in enumerate(message.content):
                if str(index) in reasoning:
                    _flush_text(items, message.role, text_parts)
                    items.extend(reasoning[str(index)])
                if isinstance(part, TextPart):
                    text_parts.append(part.text)
                elif isinstance(part, ToolCallPart):
                    _flush_text(items, message.role, text_parts)
                    items.append(
                        {
                            "type": "function_call",
                            "call_id": part.id,
                            "name": part.name,
                            "arguments": json.dumps(
                                part.arguments, ensure_ascii=False, allow_nan=False
                            ),
                        }
                    )
                elif isinstance(part, ToolResultPart):
                    items.append(
                        {
                            "type": "function_call_output",
                            "call_id": part.tool_call_id,
                            "output": _result_text(part),
                        }
                    )
            _flush_text(items, message.role, text_parts)
            items.extend(reasoning.get(str(len(message.content)), []))
        payload = {
            "model": self.config.model,
            "input": items,
            "stream": stream,
            "store": False,
            "max_output_tokens": request.options.max_output_tokens,
        }
        for name in ("temperature", "top_p"):
            value = getattr(request.options, name)
            if value is not None:
                payload[name] = value
        if request.tools:
            # Explicit false preserves the caller's optional JSON Schema fields.
            payload["tools"] = [
                {"type": "function", **tool.model_dump(), "strict": False} for tool in request.tools
            ]
            payload["tool_choice"] = request.tool_choice
        return payload

    @staticmethod
    def _output(data: dict) -> ModelOutput:
        try:
            status = data["status"]
            if status == "failed" or data.get("error"):
                raise GatewayError("upstream_error", "The model failed to generate a response")
            if status not in {"completed", "incomplete"}:
                raise ValueError("Response has no terminal status")
            content = []
            refused = False
            reasoning = {}
            for item in data["output"]:
                if item["type"] == "message":
                    if item["role"] != "assistant":
                        raise ValueError("Expected assistant output")
                    for part in item["content"]:
                        if part["type"] == "output_text":
                            content.append(TextPart(text=part["text"]))
                        elif part["type"] == "refusal":
                            refused = True
                            content.append(TextPart(text=part["refusal"]))
                        else:
                            raise ValueError("Unsupported message content")
                elif item["type"] == "function_call":
                    content.append(
                        ToolCallPart(
                            id=item["call_id"],
                            name=item["name"],
                            arguments=_arguments(item["arguments"]),
                        )
                    )
                elif item["type"] == "reasoning":
                    fields = {"type", "id", "summary", "encrypted_content", "content", "status"}
                    reasoning.setdefault(str(len(content)), []).append(
                        {key: item[key] for key in fields if key in item}
                    )
                else:
                    raise ValueError("Unsupported output item")
            _check_call_ids(content)
            reason = "tool_calls" if any(isinstance(x, ToolCallPart) for x in content) else "stop"
            if status == "incomplete":
                incomplete = (data.get("incomplete_details") or {}).get("reason")
                reason = {"max_output_tokens": "length", "content_filter": "content_filter"}.get(
                    incomplete, "other"
                )
            elif refused:
                reason = "content_filter"
            return ModelOutput(
                provider_response_id=data.get("id"),
                message=assistant_message(
                    content, {"reasoning": reasoning} if reasoning else {}, "openai_responses"
                ),
                finish_reason=reason,
                usage=_usage(data.get("usage")),
            )
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            raise _protocol_error() from exc

    async def complete(self, request: ChatRequest) -> ModelOutput:
        return self._output(
            await self.transport.post(
                self.config, "/responses", self._payload(request, stream=False)
            )
        )

    async def stream(self, request: ChatRequest) -> AsyncIterator[AdapterEvent]:
        payload = self._payload(request, stream=True)
        indices: dict[tuple[int, int], int] = {}
        try:
            async with aclosing(
                self.transport.stream(self.config, "/responses", payload)
            ) as upstream:
                async for event in upstream:
                    kind = event["type"]
                    if kind == "response.output_item.added":
                        item = event["item"]
                        if item["type"] == "function_call":
                            key = (event["output_index"], -1)
                            if key in indices:
                                raise ValueError("Duplicate output item")
                            indices[key] = len(indices)
                            yield ToolCallDelta(
                                index=indices[key],
                                id=item["call_id"],
                                name=item["name"],
                                arguments_delta=item.get("arguments", ""),
                            )
                        elif item["type"] not in {"message", "reasoning"}:
                            raise ValueError("Unsupported output item")
                    elif kind == "response.content_part.added":
                        part = event["part"]
                        if part["type"] not in {"output_text", "refusal"}:
                            raise ValueError("Unsupported output content")
                        key = (event["output_index"], event["content_index"])
                        if key in indices:
                            raise ValueError("Duplicate content part")
                        indices[key] = len(indices)
                        initial = (
                            part.get("text", "")
                            if part["type"] == "output_text"
                            else part.get("refusal", "")
                        )
                        if initial:
                            yield TextDelta(index=indices[key], delta=initial)
                    elif kind in {"response.output_text.delta", "response.refusal.delta"}:
                        key = (event["output_index"], event["content_index"])
                        if key not in indices:
                            raise ValueError("Delta precedes content part")
                        yield TextDelta(index=indices[key], delta=event["delta"])
                    elif kind == "response.function_call_arguments.delta":
                        key = (event["output_index"], -1)
                        if key not in indices:
                            raise ValueError("Arguments precede function call")
                        yield ToolCallDelta(index=indices[key], arguments_delta=event["delta"])
                    elif kind in {"response.completed", "response.incomplete"}:
                        output = self._output(event["response"])
                        final_keys = []
                        for output_index, item in enumerate(event["response"]["output"]):
                            if item["type"] == "message":
                                final_keys.extend(
                                    (output_index, content_index)
                                    for content_index in range(len(item["content"]))
                                )
                            elif item["type"] == "function_call":
                                final_keys.append((output_index, -1))
                        for key, index in indices.items():
                            if index >= len(final_keys) or final_keys[index] != key:
                                raise ValueError("Output block order changed")
                        yield CompletedEvent(output=output)
                        return
                    elif kind in {"response.failed", "error"}:
                        raise GatewayError(
                            "upstream_error", "The model failed to generate a response"
                        )
                    # Lifecycle, usage and reasoning are carried by the terminal response.
            raise _protocol_error()
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            raise _protocol_error() from exc
