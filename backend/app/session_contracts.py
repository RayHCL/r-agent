"""Strict contracts for durable conversations and replayable Agent runs."""

import re
from datetime import datetime
from typing import Annotated, Literal, Self

from pydantic import AfterValidator, Field, model_validator

from app.agent_contracts import (
    AgentErrorEvent,
    AgentStartedEvent,
    StepFailedEvent,
    StepStartedEvent,
    ToolCompletedEvent,
    ToolStartedEvent,
)
from app.contracts import (
    ContentPart,
    ContractModel,
    ErrorDetail,
    GenerationOptions,
    Message,
    ModelOutput,
    Protocol,
    TextDelta,
    ToolCallDelta,
    ToolCallPart,
    Usage,
)
from app.prompt_security import MAX_SYSTEM_PROMPT_CHARACTERS


def _valid_system_prompt(value: str) -> str:
    try:
        value.encode("utf-8")
    except UnicodeError:
        raise ValueError("System prompts must contain valid Unicode text") from None
    if "\x00" in value:
        raise ValueError("System prompts cannot contain NUL characters")
    return value


SystemPrompt = Annotated[
    str, Field(max_length=MAX_SYSTEM_PROMPT_CHARACTERS), AfterValidator(_valid_system_prompt)
]


class PromptConfiguration(ContractModel):
    system_prompt: SystemPrompt = ""


class ToolApprovalDecision(ContractModel):
    decision: Literal["approved", "denied"]


class ToolApproval(ContractModel):
    id: str
    run_id: str
    tool_call_id: str
    name: str
    arguments: dict
    status: Literal["pending", "approved", "denied", "consumed"]
    created_at: str
    decided_at: str | None = None


def _utc_timestamp(value: str) -> str:
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|\+00:00)", value):
        raise ValueError("Timestamps must use UTC RFC 3339 format")
    datetime.fromisoformat(value)
    return value


Timestamp = Annotated[str, AfterValidator(_utc_timestamp)]
Identifier = Annotated[str, Field(min_length=1)]
SessionStatus = Literal["active", "archived"]
MessageStatus = Literal["streaming", "completed", "partial"]
RunStatus = Literal[
    "queued", "running", "cancelling", "completed", "failed", "cancelled", "interrupted"
]
TERMINAL_RUN_STATUSES = frozenset({"completed", "failed", "cancelled", "interrupted"})
ACTIVE_RUN_STATUSES = frozenset({"queued", "running", "cancelling"})


def _unique_skill_ids(value: list[str]) -> list[str]:
    if len(value) != len(set(value)):
        raise ValueError("Skill IDs must be unique")
    return value


SkillIds = Annotated[list[Identifier], Field(max_length=8), AfterValidator(_unique_skill_ids)]


class SessionRecord(ContractModel):
    id: Identifier
    title: str = Field(min_length=1, max_length=200)
    title_status: Literal["default", "pending", "generated", "fallback", "manual"] = "manual"
    status: SessionStatus
    pinned: bool = False
    active_run_id: Identifier | None
    last_message_sequence: int = Field(ge=0)
    created_at: Timestamp
    updated_at: Timestamp
    skill_ids: SkillIds = Field(default_factory=list)
    system_prompt: SystemPrompt | None = None

    @model_validator(mode="after")
    def archived_is_idle(self) -> Self:
        if self.status == "archived" and self.active_run_id is not None:
            raise ValueError("An archived session cannot have an active run")
        return self


class DraftTextBlock(ContractModel):
    index: int = Field(ge=0)
    text: str


class DraftToolCall(ContractModel):
    index: int = Field(ge=0)
    id: str | None
    name: str | None
    arguments_text: str


class MessageDraft(ContractModel):
    text_blocks: list[DraftTextBlock] = Field(default_factory=list)
    tool_calls: list[DraftToolCall] = Field(default_factory=list)

    @model_validator(mode="after")
    def distinct_indices(self) -> Self:
        indices = [block.index for block in self.text_blocks] + [
            call.index for call in self.tool_calls
        ]
        if len(indices) != len(set(indices)):
            raise ValueError("Draft content block indices must be unique")
        return self


class SessionFileRecord(ContractModel):
    id: str = Field(pattern=r"^file_[0-9a-f]{32}$")
    session_id: Identifier
    name: str = Field(min_length=1, max_length=255)
    path: str = Field(min_length=1, max_length=1024)
    size_bytes: int = Field(ge=0, le=10 * 1024 * 1024)
    content_type: str = Field(min_length=1, max_length=255)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    readable_text: bool
    created_at: Timestamp


MAX_SESSION_FILES = 100
MAX_SESSION_FILE_BYTES = 100 * 1024 * 1024


class SessionFileUsage(ContractModel):
    used_bytes: int = Field(ge=0)
    file_count: int = Field(ge=0)
    max_bytes: int = MAX_SESSION_FILE_BYTES
    max_files: int = MAX_SESSION_FILES


class UnmanagedFile(ContractModel):
    path: str
    size_bytes: int = Field(ge=0)


class SessionFiles(ContractModel):
    items: list[SessionFileRecord]
    usage: SessionFileUsage
    deleting_ids: list[str]
    uploading_ids: list[str] = Field(default_factory=list)
    unmanaged_files: list[UnmanagedFile] = Field(default_factory=list)
    unmanaged_scan_incomplete: bool = False


class MessageRecord(ContractModel):
    id: Identifier
    session_id: Identifier
    run_id: Identifier
    sequence: int = Field(ge=1)
    step_id: Identifier | None
    role: Literal["user", "assistant", "tool"]
    status: MessageStatus
    origin: Literal["user", "model", "tool", "runtime"]
    content: list[ContentPart]
    draft: MessageDraft | None
    context_eligible: bool
    created_at: Timestamp
    updated_at: Timestamp
    completed_at: Timestamp | None
    attachments: list[SessionFileRecord] = Field(default_factory=list, max_length=8)

    @model_validator(mode="after")
    def consistent_message(self) -> Self:
        if self.attachments and (
            self.role != "user"
            or any(file.session_id != self.session_id for file in self.attachments)
            or len({file.id for file in self.attachments}) != len(self.attachments)
        ):
            raise ValueError("Attachments must uniquely belong to this user message's session")
        if self.role == "user":
            if self.origin != "user" or self.step_id is not None:
                raise ValueError("User messages have user origin and no step_id")
            if self.status != "completed" or not self.context_eligible:
                raise ValueError("User messages must be complete and eligible for context")
        else:
            if self.step_id is None:
                raise ValueError("Assistant and tool messages require step_id")
            origins = {"assistant": {"model"}, "tool": {"tool", "runtime"}}
            if self.origin not in origins[self.role]:
                raise ValueError("Message role and origin must agree")
        if self.status == "completed":
            Message(role=self.role, content=self.content)
            if self.draft is not None or self.completed_at is None:
                raise ValueError("Completed messages require completed_at and no draft")
        else:
            if self.role != "assistant":
                raise ValueError("Only assistant messages can be streaming or partial")
            if self.content or self.draft is None or self.context_eligible:
                raise ValueError(
                    "Unfinished messages require only a draft and are excluded from context"
                )
            if (self.completed_at is None) != (self.status == "streaming"):
                raise ValueError(
                    "Streaming messages have no completed_at; partial messages require it"
                )
        return self


def _check_tools(tools: list[str]) -> None:
    if len(tools) != len(set(tools)) or any(not name for name in tools):
        raise ValueError("Tool names must be non-empty and unique")


class RunSkill(ContractModel):
    id: Identifier
    name: str
    digest: str


class RunBudget(ContractModel):
    max_tool_calls: int = Field(default=64, ge=1, le=10000)
    max_active_seconds: int = Field(default=1800, ge=1, le=86400)
    max_total_tokens: int | None = Field(default=None, ge=1, le=1_000_000_000)


class RunConfig(ContractModel):
    # Runs created before schema v6 did not record any budget.
    budget: RunBudget | None = None
    model: Identifier
    protocol: Protocol
    tools: list[str]
    options: GenerationOptions
    max_steps: int | None = Field(ge=1)
    skills: list[RunSkill] = Field(default_factory=list)

    @model_validator(mode="after")
    def valid_tools(self) -> Self:
        _check_tools(self.tools)
        return self


def _check_final_output(output: ModelOutput) -> None:
    if output.finish_reason not in {"stop", "content_filter"} or any(
        isinstance(part, ToolCallPart) for part in output.message.content
    ):
        raise ValueError("A completed run requires a complete final answer without tool calls")


class RunRecord(ContractModel):
    id: Identifier
    revision_of: Identifier | None = None
    session_id: Identifier
    request_id: Identifier
    input_message_id: Identifier
    context_cutoff_sequence: int = Field(ge=1)
    status: RunStatus
    config: RunConfig
    output_message_id: Identifier | None
    output: ModelOutput | None
    steps: int = Field(ge=0)
    tool_calls: int = Field(ge=0)
    usage: Usage
    error: ErrorDetail | None
    last_event_sequence: int = Field(ge=0)
    first_available_event_sequence: int = Field(ge=0)
    created_at: Timestamp
    started_at: Timestamp | None
    cancel_requested_at: Timestamp | None
    finished_at: Timestamp | None

    @model_validator(mode="after")
    def consistent_state(self) -> Self:
        terminal = self.status in TERMINAL_RUN_STATUSES
        if (self.finished_at is not None) != terminal:
            raise ValueError("Exactly terminal runs require finished_at")
        if self.status == "completed":
            if self.output is None or self.output_message_id is None or self.steps < 1:
                raise ValueError("Completed runs require an output message and at least one step")
            _check_final_output(self.output)
        elif self.output is not None or self.output_message_id is not None:
            raise ValueError("Only completed runs can have final output")
        if (self.error is not None) != (self.status in {"failed", "interrupted"}):
            raise ValueError("Exactly failed and interrupted runs require an error")
        if self.status in {"running", "cancelling", "completed", "interrupted"}:
            if self.started_at is None:
                raise ValueError("Started runs require started_at")
        if self.status == "queued" and self.started_at is not None:
            raise ValueError("Queued runs cannot already be started")
        if self.status in {"cancelling", "cancelled"}:
            if self.cancel_requested_at is None:
                raise ValueError("Cancelled and cancelling runs require a cancellation timestamp")
        elif self.status != "interrupted" and self.cancel_requested_at is not None:
            raise ValueError("This run state cannot have a cancellation request")
        if self.first_available_event_sequence > self.last_event_sequence:
            raise ValueError("Available event range must not be inverted")
        return self


class CreateSession(ContractModel):
    title: str = Field(default="新会话", min_length=1, max_length=200)
    skill_ids: SkillIds = Field(default_factory=list)
    system_prompt: SystemPrompt | None = None


class UpdateSession(ContractModel):
    title: str | None = Field(default=None, min_length=1, max_length=200)
    status: SessionStatus | None = None
    pinned: bool | None = None
    skill_ids: SkillIds | None = None
    system_prompt: SystemPrompt | None = None

    @model_validator(mode="after")
    def nonempty_patch(self) -> Self:
        if not self.model_fields_set:
            raise ValueError("At least one session field must be supplied")
        if any(
            getattr(self, name) is None for name in self.model_fields_set if name != "system_prompt"
        ):
            raise ValueError("Session fields cannot be null")
        return self


class CreateRun(ContractModel):
    budget: RunBudget = Field(default_factory=RunBudget)
    input: Message
    revision_of: Identifier | None = None
    expected_last_message_sequence: int = Field(ge=0)
    model: Identifier
    tools: list[str] = Field(default_factory=list)
    attachments: list[Annotated[str, Field(pattern=r"^file_[0-9a-f]{32}$")]] = Field(
        default_factory=list,
        max_length=8,
        description="IDs of files uploaded to this session; file contents are loaded on demand",
    )
    skills: SkillIds = Field(
        default_factory=list,
        description="Omitted uses session skills; an empty list disables skills for this run",
    )
    options: GenerationOptions = Field(default_factory=GenerationOptions)
    max_steps: int | None = Field(
        default=None,
        ge=1,
        description="Omitted uses the server default; null means unlimited model turns",
        json_schema_extra=lambda schema: schema.pop("default", None),
    )

    @model_validator(mode="after")
    def user_input_only(self) -> Self:
        if self.input.role != "user":
            raise ValueError("A run accepts only a user message, not conversation history")
        _check_tools(self.tools)
        if len(self.attachments) != len(set(self.attachments)):
            raise ValueError("Attachment IDs must be unique")
        return self


class Page[T](ContractModel):
    items: list[T]
    next_cursor: str | None


class MessagesPage(ContractModel):
    items: list[MessageRecord]
    next_after_sequence: int | None = Field(ge=1)


class SessionSearchHit(ContractModel):
    session: SessionRecord
    snippet: str
    message_id: Identifier | None = None
    run_id: Identifier | None = None


class PersistentAgentQueuedEvent(ContractModel):
    type: Literal["agent.queued"] = "agent.queued"
    input_message_id: Identifier


class PersistentMessageCreatedEvent(ContractModel):
    type: Literal["message.created"] = "message.created"
    message: MessageRecord


class PersistentMessageUpdatedEvent(ContractModel):
    type: Literal["message.updated"] = "message.updated"
    message: MessageRecord

    @model_validator(mode="after")
    def final_message_only(self) -> Self:
        if self.message.status == "streaming":
            raise ValueError("message.updated is reserved for message finalization")
        return self


class PersistentToolSkippedEvent(ContractModel):
    type: Literal["tool.skipped"] = "tool.skipped"
    tool_call_id: Identifier
    name: Identifier
    reason: Literal["run_cancelled", "run_failed", "executor_lost"]


class PersistentToolInterruptedEvent(ContractModel):
    type: Literal["tool.interrupted"] = "tool.interrupted"
    tool_call_id: Identifier
    name: Identifier
    outcome: Literal["unknown"]
    reason: Literal["run_cancelled", "run_failed", "executor_lost"]


class PersistentStepCompletedEvent(ContractModel):
    type: Literal["agent.step.completed"] = "agent.step.completed"
    step_index: int = Field(ge=1)
    output: ModelOutput
    assistant_message_id: Identifier
    tool_result_message_ids: list[Identifier]
    duration_ms: int = Field(ge=0)


class PersistentStepCancelledEvent(ContractModel):
    type: Literal["agent.step.cancelled"] = "agent.step.cancelled"
    step_index: int = Field(ge=1)
    duration_ms: int = Field(ge=0)


class PersistentStepInterruptedEvent(ContractModel):
    type: Literal["agent.step.interrupted"] = "agent.step.interrupted"
    step_index: int = Field(ge=1)
    error: ErrorDetail
    duration_ms: int = Field(ge=0)


class PersistentCancelRequestedEvent(ContractModel):
    type: Literal["agent.cancel_requested"] = "agent.cancel_requested"
    reason: Literal["user_requested"]


class PersistentAgentCompletedEvent(ContractModel):
    type: Literal["agent.completed"] = "agent.completed"
    output_message_id: Identifier
    output: ModelOutput
    steps: int = Field(ge=1)
    tool_calls: int = Field(ge=0)
    usage: Usage
    duration_ms: int = Field(ge=0)

    @model_validator(mode="after")
    def final_output_only(self) -> Self:
        _check_final_output(self.output)
        return self


class PersistentAgentCancelledEvent(ContractModel):
    type: Literal["agent.cancelled"] = "agent.cancelled"
    reason: Literal["user_requested"]
    steps: int = Field(ge=0)
    tool_calls: int = Field(ge=0)
    usage: Usage
    duration_ms: int = Field(ge=0)


class PersistentAgentInterruptedEvent(ContractModel):
    type: Literal["agent.interrupted"] = "agent.interrupted"
    error: ErrorDetail
    steps: int = Field(ge=0)
    tool_calls: int = Field(ge=0)
    usage: Usage
    duration_ms: int = Field(ge=0)


class SandboxStatusEvent(ContractModel):
    type: Literal["sandbox.status"] = "sandbox.status"
    lease_id: Identifier
    sandbox_id: Identifier | None = None
    status: Literal["creating", "running", "releasing", "released", "failed", "unknown"]
    duration_ms: int = Field(ge=0)
    error: ErrorDetail | None = None


PersistentEventPayload = Annotated[
    PersistentAgentQueuedEvent
    | AgentStartedEvent
    | PersistentMessageCreatedEvent
    | PersistentMessageUpdatedEvent
    | StepStartedEvent
    | TextDelta
    | ToolCallDelta
    | ToolStartedEvent
    | ToolCompletedEvent
    | PersistentToolSkippedEvent
    | PersistentToolInterruptedEvent
    | SandboxStatusEvent
    | PersistentStepCompletedEvent
    | StepFailedEvent
    | PersistentStepCancelledEvent
    | PersistentStepInterruptedEvent
    | PersistentCancelRequestedEvent
    | PersistentAgentCompletedEvent
    | AgentErrorEvent
    | PersistentAgentCancelledEvent
    | PersistentAgentInterruptedEvent,
    Field(discriminator="type"),
]


class PersistentEvent(ContractModel):
    request_id: Identifier
    session_id: Identifier
    run_id: Identifier
    sequence: int = Field(ge=0)
    step_id: Identifier | None
    message_id: Identifier | None
    created_at: Timestamp
    event: PersistentEventPayload

    @model_validator(mode="after")
    def consistent_scope(self) -> Self:
        event_type = self.event.type
        if isinstance(self.event, (PersistentMessageCreatedEvent, PersistentMessageUpdatedEvent)):
            message = self.event.message
            if (
                self.message_id != message.id
                or self.step_id != message.step_id
                or self.session_id != message.session_id
                or self.run_id != message.run_id
            ):
                raise ValueError("Message event scope must match its message record")
            return self
        is_run_event = event_type == "sandbox.status" or (
            event_type.startswith("agent.") and not event_type.startswith("agent.step.")
        )
        if (self.step_id is None) != is_run_event:
            raise ValueError("Run events have no step_id; step, delta and tool events require one")
        needs_message = event_type in {
            "text.delta",
            "tool_call.delta",
            "tool.completed",
            "tool.skipped",
            "tool.interrupted",
        }
        if (self.message_id is not None) != needs_message:
            raise ValueError("Only message, delta and tool result events have message_id")
        return self
