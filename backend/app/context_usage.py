"""Local estimates of active context, independent of accumulated billing usage."""

import json
from typing import Literal

from pydantic import Field

from app.contracts import ContractModel, GenerationOptions


class ContextUsageRequest(ContractModel):
    model: str = Field(min_length=1)
    tools: list[str] = Field(default_factory=list, max_length=512)
    options: GenerationOptions = Field(default_factory=GenerationOptions)


class ContextBudget(ContractModel):
    input_limit_tokens: int | None = Field(ge=0)
    safety_margin_tokens: int | None = Field(ge=0)
    remaining_tokens: int | None = Field(ge=0)
    warning_threshold_tokens: int | None = Field(ge=0)
    status: Literal["unknown", "within_budget", "near_limit", "window_exceeded"]


class ContextBreakdown(ContractModel):
    instructions: int = Field(ge=0)
    messages: int = Field(ge=0)
    tool_results: int = Field(ge=0)
    tool_definitions: int = Field(ge=0)


class ContextUsage(ContractModel):
    session_id: str
    model: str
    active_run_id: str | None
    estimated: Literal[True] = True
    input_tokens: int = Field(ge=0)
    context_window_tokens: int | None
    output_reserved_tokens: int = Field(ge=0)
    message_count: int = Field(ge=0)
    breakdown: ContextBreakdown
    budget: ContextBudget
    window_source: Literal["preset", "override", "unknown"]
    compaction: Literal["disabled", "automatic", "compacting", "compacted"] = "disabled"
    compressed_messages: int = 0
    summary: str | None = None


def estimate_tokens(value: object) -> int:
    """Approximate JSON/text weight without assuming a provider's tokenizer.

    ASCII is roughly four characters per token. Non-ASCII UTF-8 bytes receive
    twice that weight so Chinese, Japanese and emoji are not counted as English.
    This is a heuristic, not an exact tokenizer or a guaranteed upper bound.
    """
    text = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    if text.isascii():
        return (len(text) + 3) // 4
    ascii_count = len(text.encode("ascii", errors="ignore"))
    weight = ascii_count + 2 * (len(text.encode("utf-8")) - ascii_count)
    return (weight + 3) // 4


def measure_context(
    *,
    session_id: str,
    model: str,
    active_run_id: str | None,
    history: list[dict],
    prompts: list[dict],
    definitions: list[dict],
    context_window_tokens: int | None,
    output_reserved_tokens: int,
    safety_margin_tokens: int | None,
    window_source: Literal["preset", "override", "unknown"],
    continuation_tokens: int = 0,
) -> ContextUsage:
    # Count only persisted eligible messages, including tool calls/results and
    # attachment metadata. Streaming drafts and unsubmitted text are excluded.
    breakdown = ContextBreakdown(
        instructions=sum(estimate_tokens(message) + 6 for message in prompts),
        messages=continuation_tokens
        + sum(estimate_tokens(message) + 6 for message in history if message["role"] != "tool"),
        tool_results=sum(
            estimate_tokens(message) + 6 for message in history if message["role"] == "tool"
        ),
        tool_definitions=estimate_tokens(definitions) if definitions else 0,
    )
    input_tokens = sum(breakdown.model_dump().values())
    model_limit = (
        max(0, context_window_tokens - output_reserved_tokens - (safety_margin_tokens or 0))
        if context_window_tokens is not None
        else None
    )
    warning = (model_limit * 85 + 99) // 100 if model_limit is not None else None
    if model_limit is None:
        status = "unknown"
    elif model_limit == 0 or input_tokens > model_limit:
        status = "window_exceeded"
    elif input_tokens >= warning:
        status = "near_limit"
    else:
        status = "within_budget"
    return ContextUsage(
        session_id=session_id,
        model=model,
        active_run_id=active_run_id,
        input_tokens=input_tokens,
        context_window_tokens=context_window_tokens,
        output_reserved_tokens=output_reserved_tokens,
        message_count=len(history),
        breakdown=breakdown,
        window_source=window_source,
        budget=ContextBudget(
            input_limit_tokens=model_limit,
            safety_margin_tokens=safety_margin_tokens,
            remaining_tokens=max(0, model_limit - input_tokens)
            if model_limit is not None
            else None,
            warning_threshold_tokens=warning,
            status=status,
        ),
    )
