"""Agent runtime events: a step is one model turn and its tool executions."""

from typing import Literal, Self

from pydantic import Field, JsonValue, model_validator

from app.contracts import (
    ContractModel,
    ErrorDetail,
    Protocol,
    ToolDefinition,
    ToolResultPart,
    Usage,
)


class AgentStartedEvent(ContractModel):
    type: Literal["agent.started"] = "agent.started"
    model: str
    protocol: Protocol
    max_steps: int | None = Field(
        ge=1, description="Effective maximum model turns; null means unlimited"
    )


class StepStartedEvent(ContractModel):
    type: Literal["agent.step.started"] = "agent.step.started"
    step_index: int = Field(ge=1)


class StepFailedEvent(ContractModel):
    type: Literal["agent.step.failed"] = "agent.step.failed"
    step_index: int = Field(ge=1)
    error: ErrorDetail
    duration_ms: int = Field(ge=0)


class ToolStartedEvent(ContractModel):
    type: Literal["tool.started"] = "tool.started"
    tool_call_id: str
    name: str
    arguments: dict[str, JsonValue] = Field(
        description="Validated tool arguments, including defaults"
    )


class ToolCompletedEvent(ContractModel):
    type: Literal["tool.completed"] = "tool.completed"
    tool_call_id: str
    name: str
    status: Literal["success", "error"]
    result: ToolResultPart
    error: ErrorDetail | None = None
    duration_ms: int = Field(ge=0)

    @model_validator(mode="after")
    def consistent_result(self) -> Self:
        if self.tool_call_id != self.result.tool_call_id:
            raise ValueError("Tool result must match the execution ID")
        failed = self.status == "error"
        if self.result.is_error != failed or (self.error is not None) != failed:
            raise ValueError("Tool execution status, result and error must agree")
        return self


class AgentErrorEvent(ContractModel):
    type: Literal["agent.error"] = "agent.error"
    error: ErrorDetail
    steps: int = Field(ge=0)
    tool_calls: int = Field(ge=0)
    usage: Usage
    duration_ms: int = Field(ge=0)


class ToolList(ContractModel):
    data: list[ToolDefinition]
