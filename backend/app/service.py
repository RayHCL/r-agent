"""Resolve aliases and enforce the provider-neutral execution boundary."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import aclosing

from pydantic import ValidationError

from app.adapters.anthropic import AnthropicAdapter
from app.adapters.base import ModelAdapter
from app.adapters.openai_chat import OpenAIChatAdapter
from app.adapters.openai_responses import OpenAIResponsesAdapter
from app.config import ModelConfig
from app.context_policy import resolve_context_policy
from app.contracts import AdapterEvent, ChatRequest, CompletedEvent, ModelInfo, ModelOutput
from app.errors import GatewayError
from app.transport import HTTPTransport, protocol_error

ADAPTERS: dict[str, type[ModelAdapter]] = {
    "openai_chat": OpenAIChatAdapter,
    "openai_responses": OpenAIResponsesAdapter,
    "anthropic_messages": AnthropicAdapter,
}


class ModelService:
    def __init__(self, models: list[ModelConfig], transport: HTTPTransport) -> None:
        if len({model.id for model in models}) != len(models):
            raise ValueError("Model aliases must be unique")
        self.models = {model.id: model for model in models}
        self.transport = transport
        self.configuration_lock = asyncio.Lock()

    def list_models(self) -> list[ModelInfo]:
        return [
            ModelInfo(
                id=model.id,
                protocol=model.protocol,
                available=model.is_available(),
                supports_tools=model.supports_tools,
                supports_streaming=model.supports_streaming,
                supported_options=list(model.supported_options),
                context_window_tokens=policy.context_window_tokens,
                default_max_output_tokens=policy.default_output_tokens,
            )
            for model in self.models.values()
            for policy in [resolve_context_policy(model)]
        ]

    def prepare(self, request: ChatRequest) -> ModelAdapter:
        config = self.models.get(request.model)
        if config is None:
            raise GatewayError("model_not_found", "Unknown model alias.", 404)
        # Bind credentials once so an already prepared request retains its configuration.
        bound = config.bind_credentials()
        adapter = ADAPTERS[config.protocol](bound, self.transport)
        adapter.validate(request)
        if not bound.is_available():
            raise GatewayError("model_unavailable", "This model is not configured.", 503)
        return adapter

    async def complete(self, adapter: ModelAdapter, request: ChatRequest) -> ModelOutput:
        try:
            return await adapter.complete(request)
        except (
            ValidationError,
            ValueError,
            KeyError,
            TypeError,
            IndexError,
            AttributeError,
        ) as exc:
            raise protocol_error() from exc

    async def events(
        self, adapter: ModelAdapter, request: ChatRequest
    ) -> AsyncIterator[AdapterEvent]:
        try:
            async with aclosing(adapter.stream(request)) as source:
                async for event in source:
                    yield event
                    if isinstance(event, CompletedEvent):
                        return
            raise protocol_error()
        except (
            ValidationError,
            ValueError,
            KeyError,
            TypeError,
            IndexError,
            AttributeError,
        ) as exc:
            raise protocol_error() from exc
