"""Limits shared by all model turns, summary calls and tool batches of one Run."""

import asyncio
import hashlib
import json
from contextlib import contextmanager

from app.context_usage import estimate_tokens
from app.contracts import ChatRequest, ModelOutput
from app.errors import GatewayError
from app.result_reader import READ_RESULT
from app.sandbox_tools import FILE_TOOL_NAMES
from app.session_contracts import RunBudget
from app.skill_runtime import SKILL_TOOL_NAMES
from app.tools import PreparedToolCall, ToolExecutionResult


def time_limit() -> GatewayError:
    return GatewayError("time_limit_exceeded", "The active execution time limit was reached.", 408)


class RunPolicy:
    def __init__(self, limits: RunBudget, timer: asyncio.Timeout):
        self.limits = limits
        self.timer = timer
        self.tokens_used = 0
        self.pending_input = 0
        self.sandbox_failures = 0
        self.last_result = None
        self.repeats = 0

    def check_time(self) -> None:
        deadline = self.timer.when()
        if deadline is not None and asyncio.get_running_loop().time() >= deadline:
            raise time_limit()

    @contextmanager
    def waiting_for_approval(self):
        self.check_time()
        now = asyncio.get_running_loop().time
        remaining = self.timer.when() - now()
        self.timer.reschedule(None)
        try:
            yield
        finally:
            self.timer.reschedule(now() + remaining)

    def before_model(self, request: ChatRequest, input_tokens: int | None = None) -> None:
        self.check_time()
        limit = self.limits.max_total_tokens
        if limit is None:
            return
        self.pending_input = (
            input_tokens
            if input_tokens is not None
            else sum(estimate_tokens(message.model_dump()) + 6 for message in request.messages)
        )
        available = limit - self.tokens_used - self.pending_input
        if available < 1:
            raise GatewayError("token_limit_exceeded", "Insufficient token budget for this turn.")
        request.options.max_output_tokens = min(request.options.max_output_tokens, available)

    def after_model(self, output: ModelOutput) -> None:
        limit = self.limits.max_total_tokens
        if limit is None:
            return
        usage = output.usage
        total = usage.total_tokens
        if not total:
            # Some compatible endpoints emit an all-zero placeholder. Estimate
            # budget consumption locally without inventing provider billing data.
            total = usage.input_tokens or self.pending_input
            total += usage.output_tokens or estimate_tokens(output.message.model_dump())
            if not usage.output_tokens and output.message._continuation:
                total += estimate_tokens(output.message._continuation)
        self.tokens_used += total
        if self.tokens_used > limit or (
            self.tokens_used == limit and output.finish_reason == "tool_calls"
        ):
            raise GatewayError("token_limit_exceeded", "The cumulative token limit was reached.")

    def before_batch(self, used: int, count: int) -> None:
        self.check_time()
        if used + count > self.limits.max_tool_calls:
            raise GatewayError(
                "tool_limit_exceeded", "The batch exceeds the remaining tool budget."
            )

    def after_tool(self, execution: PreparedToolCall, result: ToolExecutionResult) -> None:
        name = execution.call.name
        code = result.error.code if result.error else None
        if name in FILE_TOOL_NAMES:
            if code in {"sandbox_unavailable", "sandbox_creation_failed"}:
                self.sandbox_failures += 1
                if self.sandbox_failures >= 2:
                    raise GatewayError(
                        "sandbox_repeated_failure",
                        "The sandbox repeatedly failed to start. Remaining calls were stopped.",
                        503,
                    )
            else:
                self.sandbox_failures = 0
        # Exact repeats of immutable reads also indicate a stalled loop. Other
        # successes (especially polling external tools) are intentionally exempt.
        if not code and name not in FILE_TOOL_NAMES | SKILL_TOOL_NAMES | {READ_RESULT}:
            self.last_result = None
            self.repeats = 0
            return
        key = (
            name,
            code,
            json.dumps(execution.argument_values(), sort_keys=True),
            None if code else hashlib.sha256(result.result.content.encode()).digest(),
        )
        self.repeats = self.repeats + 1 if key == self.last_result else 1
        self.last_result = key
        if self.repeats >= 3:
            raise GatewayError(
                "tool_no_progress", "The same tool call made no progress three times."
            )
