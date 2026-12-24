from abc import ABC, abstractmethod
from collections.abc import AsyncIterator

from app.config import ModelConfig
from app.contracts import AdapterEvent, ChatRequest, ModelOutput, ToolCallPart
from app.errors import GatewayError
from app.transport import HTTPTransport


class ModelAdapter(ABC):
    def __init__(self, config: ModelConfig, transport: HTTPTransport) -> None:
        self.config = config
        self.transport = transport

    def validate(self, request: ChatRequest) -> None:
        if request.stream and not self.config.supports_streaming:
            raise GatewayError("unsupported_feature", "This model does not support streaming.", 422)
        has_tool_history = any(
            isinstance(part, ToolCallPart)
            for message in request.messages
            for part in message.content
        )
        if (request.tools or has_tool_history) and not self.config.supports_tools:
            raise GatewayError("unsupported_feature", "This model does not support tools.", 422)
        for name, value in request.options.model_dump(exclude_none=True).items():
            if value is not None and name not in self.config.supported_options:
                raise GatewayError(
                    "unsupported_option", f"This model does not support option '{name}'.", 422
                )

    @abstractmethod
    async def complete(self, request: ChatRequest) -> ModelOutput: ...

    @abstractmethod
    def stream(self, request: ChatRequest) -> AsyncIterator[AdapterEvent]: ...
