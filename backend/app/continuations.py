"""Opaque provider state for tool continuations only, separate from public history."""

import hashlib
import json
from typing import Literal

from pydantic import Field

from app.config import ModelConfig
from app.contracts import ContractModel, Message, Protocol, TextPart, ToolCallPart
from app.errors import GatewayError

_MAX_BYTES = 1024 * 1024


class _Chat(ContractModel):
    reasoning_content: str | None = None
    encrypted_content: str | None = None


class _Summary(ContractModel):
    type: Literal["summary_text"]
    text: str


class _ReasoningText(ContractModel):
    type: Literal["reasoning_text"]
    text: str


class _Reasoning(ContractModel):
    type: Literal["reasoning"]
    id: str | None = None
    status: Literal["in_progress", "completed", "incomplete"] | None = None
    summary: list[_Summary] = Field(default_factory=list, max_length=256)
    content: list[_ReasoningText] | None = Field(default=None, max_length=256)
    encrypted_content: str | None = None


class _Responses(ContractModel):
    reasoning: dict[str, list[_Reasoning]] = Field(max_length=256)


class _Thinking(ContractModel):
    type: Literal["thinking"]
    thinking: str
    signature: str


class _Redacted(ContractModel):
    type: Literal["redacted_thinking"]
    data: str


class _Messages(ContractModel):
    blocks: list[tuple[int, _Thinking | _Redacted]] = Field(max_length=256)


_SCHEMAS = {"openai_chat": _Chat, "openai_responses": _Responses, "anthropic_messages": _Messages}


def _validate(raw: str, protocol: Protocol, count: int) -> dict:
    try:
        if len(raw) > _MAX_BYTES or len(raw.encode()) > _MAX_BYTES:
            raise ValueError
        state = _SCHEMAS[protocol].model_validate_json(raw)
        if isinstance(state, _Responses):
            if sum(map(len, state.reasoning.values())) > 256:
                raise ValueError
            if any(str(int(key)) != key or not 0 <= int(key) <= count for key in state.reasoning):
                raise ValueError
        if isinstance(state, _Messages):
            previous = -1
            for offset, (index, _) in enumerate(state.blocks):
                if not previous < index <= count + offset:
                    raise ValueError
                previous = index
        return state.model_dump(mode="json", exclude_unset=True)
    except (ValueError, RecursionError):
        raise GatewayError("upstream_protocol_error", "Invalid private model state.") from None


def binding(model: ModelConfig) -> str:
    identity = [model.id, model.protocol, model.base_url, model.model]
    return hashlib.sha256(json.dumps(identity).encode()).hexdigest()


class HistoryEntry(dict):
    """Private attributes survive deepcopy but are never dictionary/JSON fields."""

    def __init__(self, message: dict, provider: str, state: str):
        super().__init__(message)
        self.provider = provider
        self.state = state

    def restore(self, protocol: Protocol) -> dict:
        if self.get("role") != "assistant" or not any(
            part.get("type") == "tool_call" for part in self["content"]
        ):
            raise GatewayError("upstream_protocol_error", "Unexpected private model state.")
        return _validate(self.state, protocol, len(self["content"]))


def assistant_message(content: list, state: dict, protocol: Protocol) -> Message:
    message = Message(role="assistant", content=content or [TextPart(text="")])
    if state and any(isinstance(part, ToolCallPart) for part in content):
        raw = json.dumps(state, ensure_ascii=False, separators=(",", ":"))
        message._continuation = _validate(raw, protocol, len(content))
    return message
