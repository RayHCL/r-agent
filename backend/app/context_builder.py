"""One context projection for submission, execution and UI usage estimates."""

from dataclasses import dataclass

from app.config import ModelConfig
from app.context_compaction import apply_summary, cutoff_for, summary_record, valid_summary
from app.context_policy import ContextPolicy, resolve_context_policy
from app.context_usage import ContextUsage, estimate_tokens, measure_context
from app.continuations import HistoryEntry, binding
from app.contracts import ChatRequest, GenerationOptions, Message, Protocol, ToolDefinition
from app.errors import GatewayError
from app.prompt_security import base_messages, protect_history, skill_catalog
from app.result_reader import project_results
from app.skill_runtime import skill_registry, system_prompt
from app.tools import ToolRegistry


@dataclass(frozen=True)
class ContextPlan:
    messages: list[Message]
    tools: list[ToolDefinition]
    options: GenerationOptions
    usage: ContextUsage
    policy: ContextPolicy
    source_history: list[dict]
    reader: ToolRegistry
    provider: str
    protocol: Protocol

    def can_compact(self) -> bool:
        history = self.source_history
        cutoff = cutoff_for(history, self.usage.budget.input_limit_tokens)
        if cutoff is None:
            return False
        minimum = protect_history(
            apply_summary(history, summary_record(history, cutoff, "…", self.usage.model))
        )
        tokens = sum(estimate_tokens(message) + 6 for message in minimum)
        tokens += sum(
            estimate_tokens(entry.restore(self.protocol))
            for entry in minimum
            if isinstance(entry, HistoryEntry) and entry.provider == self.provider
        )
        tokens += self.usage.breakdown.instructions + self.usage.breakdown.tool_definitions
        return tokens < self.usage.budget.input_limit_tokens

    def request(self, *, allow_compaction: bool = False) -> ChatRequest:
        # A preview can include in-flight tool groups. Actual requests must
        # still satisfy the complete history contract, before any provider call.
        request = ChatRequest(
            model=self.usage.model,
            messages=self.messages,
            tools=self.tools,
            options=self.options,
            stream=True,
        )
        if self.usage.budget.status == "window_exceeded" and not (
            allow_compaction and self.can_compact()
        ):
            failure = GatewayError(
                "context_window_exceeded",
                "Estimated context plus output reserve and safety margin exceeds the model window.",
                422,
            )
            failure.detail.details = {
                "estimated_input_tokens": self.usage.input_tokens,
                "context_window_tokens": self.usage.context_window_tokens,
                "output_reserved_tokens": self.usage.output_reserved_tokens,
                "safety_margin_tokens": self.usage.budget.safety_margin_tokens,
            }
            raise failure
        # Never silently discard messages or tool results to make a request fit.
        return request


class ContextBuilder:
    def build(
        self,
        *,
        session_id: str,
        model: ModelConfig,
        history: list[dict],
        skills: list[dict],
        definitions: list[ToolDefinition],
        options: GenerationOptions,
        active_run_id: str | None = None,
        policy: ContextPolicy | None = None,
        compaction: dict | None = None,
        automatic: bool = False,
        custom_system_prompt: str = "",
    ) -> ContextPlan:
        policy = policy or resolve_context_policy(model)
        resolved_options = GenerationOptions.model_validate(
            {
                "max_output_tokens": policy.default_output_tokens,
                **options.model_dump(exclude_unset=True),
            }
        )
        prompts = base_messages(custom_system_prompt) + system_prompt(skills)
        catalog = skill_catalog(skills)
        reader = ToolRegistry()
        if model.supports_tools:
            history, reader = project_results(history, policy.context_window_tokens, session_id)
        source_history = history
        compacted = valid_summary(history, compaction)
        history = protect_history(apply_summary(history, compaction))
        scoped_tools = skill_registry(skills, model.supports_tools).list_definitions()
        messages = []
        provider = binding(model)
        private_tokens = 0
        for entry in prompts + catalog + history:
            message = Message.model_validate(entry)
            if isinstance(entry, HistoryEntry) and entry.provider == provider:
                message._continuation = entry.restore(model.protocol)
                private_tokens += estimate_tokens(message._continuation)
            messages.append(message)
        tools = [
            tool.model_copy(deep=True)
            for tool in definitions + scoped_tools + reader.list_definitions()
        ]
        usage = measure_context(
            session_id=session_id,
            model=model.id,
            active_run_id=active_run_id,
            history=history,
            continuation_tokens=private_tokens,
            prompts=prompts + catalog,
            definitions=[tool.model_dump(mode="json") for tool in tools],
            context_window_tokens=policy.context_window_tokens,
            output_reserved_tokens=resolved_options.max_output_tokens,
            safety_margin_tokens=policy.safety_margin_tokens,
            window_source=policy.window_source,
        )
        if compacted:
            usage.compaction = "compacted"
            usage.compressed_messages = compaction["covered_messages"]
            usage.summary = compaction["summary"]
        elif automatic:
            usage.compaction = "automatic"
        return ContextPlan(
            messages=messages,
            tools=tools,
            options=resolved_options,
            usage=usage,
            policy=policy,
            source_history=source_history,
            reader=reader,
            provider=provider,
            protocol=model.protocol,
        )
