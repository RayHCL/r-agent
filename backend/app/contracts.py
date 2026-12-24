"""Shared public contracts. Provider wire formats never cross this boundary."""

from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, JsonValue, PrivateAttr, model_validator

Protocol = Literal["openai_chat", "openai_responses", "anthropic_messages"]


class ContractModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


class TextPart(ContractModel):
    type: Literal["text"] = "text"
    text: str


class ToolCallPart(ContractModel):
    type: Literal["tool_call"] = "tool_call"
    id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    arguments: dict[str, JsonValue]


class ToolResultPart(ContractModel):
    type: Literal["tool_result"] = "tool_result"
    tool_call_id: str = Field(min_length=1)
    content: str
    is_error: bool = False


ContentPart = Annotated[TextPart | ToolCallPart | ToolResultPart, Field(discriminator="type")]


class Message(ContractModel):
    _continuation: dict = PrivateAttr(default_factory=dict)
    role: Literal["system", "user", "assistant", "tool"]
    content: list[ContentPart] = Field(min_length=1)

    @model_validator(mode="after")
    def check_content(self) -> Self:
        allowed = {
            "system": {"text"},
            "user": {"text"},
            "assistant": {"text", "tool_call"},
            "tool": {"tool_result"},
        }
        if any(part.type not in allowed[self.role] for part in self.content):
            raise ValueError(f"Content type is not allowed for role '{self.role}'")
        return self


class ToolDefinition(ContractModel):
    name: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")
    description: str = ""
    parameters: dict[str, JsonValue] = Field(
        default_factory=lambda: {"type": "object", "properties": {}}
    )

    @model_validator(mode="after")
    def check_parameters(self) -> Self:
        if self.parameters.get("type") != "object":
            raise ValueError("Tool parameters must be an object JSON Schema")
        return self


class GenerationOptions(ContractModel):
    max_output_tokens: int = Field(default=1024, ge=1, le=131072)
    temperature: float | None = Field(default=None, ge=0, le=2)
    top_p: float | None = Field(default=None, gt=0, le=1)
    stop: list[str] | None = Field(default=None, min_length=1, max_length=4)

    @model_validator(mode="after")
    def check_stop(self) -> Self:
        if self.stop and any(not value for value in self.stop):
            raise ValueError("Stop sequences must not be empty")
        return self


class ChatRequest(ContractModel):
    model: str = Field(min_length=1, description="Server-configured model alias")
    messages: list[Message] = Field(min_length=1)
    tools: list[ToolDefinition] = Field(default_factory=list)
    tool_choice: Literal["auto", "none", "required"] = "auto"
    options: GenerationOptions = Field(default_factory=GenerationOptions)
    stream: bool = False

    @model_validator(mode="after")
    def check_history(self) -> Self:
        names = [tool.name for tool in self.tools]
        if len(names) != len(set(names)):
            raise ValueError("Tool names must be unique")
        if self.tool_choice == "required" and not self.tools:
            raise ValueError("tool_choice=required needs tools")
        seen: set[str] = set()
        pending: set[str] = set()
        dialogue_started = False
        for message in self.messages:
            if message.role == "system":
                if dialogue_started:
                    raise ValueError("System messages must precede the conversation")
            else:
                dialogue_started = True
            if pending and message.role != "tool":
                raise ValueError("Tool calls must be answered before the next message")
            for part in message.content:
                if isinstance(part, ToolCallPart):
                    if part.id in seen:
                        raise ValueError("Tool call IDs must be unique in the conversation")
                    seen.add(part.id)
                    pending.add(part.id)
                elif isinstance(part, ToolResultPart):
                    if part.tool_call_id not in pending:
                        raise ValueError("Tool result must reference an unanswered tool call")
                    pending.remove(part.tool_call_id)
        if not dialogue_started:
            raise ValueError("At least one conversation message is required")
        if pending:
            raise ValueError("All tool calls need results before requesting another model turn")
        return self


class Usage(ContractModel):
    input_tokens: int | None = Field(default=None, ge=0)
    output_tokens: int | None = Field(default=None, ge=0)
    total_tokens: int | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def reconcile_total(self) -> Self:
        # A contradictory provider total must not discount observed work.
        if self.total_tokens is not None:
            self.total_tokens = max(
                self.total_tokens, (self.input_tokens or 0) + (self.output_tokens or 0)
            )
        return self


FinishReason = Literal["stop", "tool_calls", "length", "content_filter", "other"]


class ModelOutput(ContractModel):
    provider_response_id: str | None = None
    message: Message
    finish_reason: FinishReason
    usage: Usage = Field(default_factory=Usage)

    @model_validator(mode="after")
    def assistant_only(self) -> Self:
        if self.message.role != "assistant":
            raise ValueError("Model output must have the assistant role")
        return self


class ChatResponse(ContractModel):
    request_id: str
    model: str
    protocol: Protocol
    output: ModelOutput


class ApiResponse[T](ContractModel):
    request_id: str = Field(min_length=1)
    data: T


class ErrorDetail(ContractModel):
    code: str
    message: str
    retryable: bool = False
    details: dict[str, JsonValue] | None = None


class ErrorResponse(ContractModel):
    request_id: str
    error: ErrorDetail


class StartedEvent(ContractModel):
    type: Literal["response.started"] = "response.started"
    model: str
    protocol: Protocol


class TextDelta(ContractModel):
    type: Literal["text.delta"] = "text.delta"
    index: int = Field(ge=0, description="Content block index within the output message")
    delta: str


class ToolCallDelta(ContractModel):
    type: Literal["tool_call.delta"] = "tool_call.delta"
    index: int = Field(ge=0)
    id: str | None = None
    name: str | None = None
    arguments_delta: str = ""


class CompletedEvent(ContractModel):
    type: Literal["response.completed"] = "response.completed"
    output: ModelOutput


class ErrorEvent(ContractModel):
    type: Literal["response.error"] = "response.error"
    error: ErrorDetail


AdapterEvent = TextDelta | ToolCallDelta | CompletedEvent
EventPayload = Annotated[
    StartedEvent | TextDelta | ToolCallDelta | CompletedEvent | ErrorEvent,
    Field(discriminator="type"),
]


class StreamEvent(ContractModel):
    request_id: str
    sequence: int = Field(ge=0)
    event: EventPayload


class ModelInfo(ContractModel):
    id: str
    protocol: Protocol
    available: bool
    supports_tools: bool
    supports_streaming: bool
    supported_options: list[str]
    context_window_tokens: int | None = None
    default_max_output_tokens: int = 8192


class ModelList(ContractModel):
    data: list[ModelInfo]
