"""Local model configuration management; credentials never leave this boundary."""

from __future__ import annotations

import asyncio
import hashlib
import re
import secrets
from collections.abc import Coroutine
from contextlib import aclosing
from time import monotonic
from typing import Literal

from fastapi import APIRouter, Depends, Request
from pydantic import Field, SecretStr, ValidationError, field_validator, model_validator

from app.config import ModelConfig, OptionName
from app.contracts import (
    ApiResponse,
    ChatRequest,
    CompletedEvent,
    ContractModel,
    ErrorResponse,
    GenerationOptions,
    Message,
    ModelOutput,
    Protocol,
    TextPart,
    ToolCallPart,
    ToolDefinition,
    ToolResultPart,
    Usage,
)
from app.errors import GatewayError
from app.persistence import Repository
from app.request_security import check_origin
from app.service import ModelService

AuthMode = Literal["api_key", "none"]
TokensField = Literal["max_completion_tokens", "max_tokens"]


class ModelFields(ContractModel):
    protocol: Protocol
    model: str = Field(min_length=1, max_length=256)
    base_url: str = Field(min_length=1, max_length=2048)
    supported_options: list[OptionName] = Field(default_factory=lambda: ["max_output_tokens"])
    supports_tools: bool = True
    supports_streaming: bool = True
    context_window_tokens: int | None = Field(default=None, ge=1, le=100_000_000, strict=True)
    default_max_output_tokens: int | None = Field(default=None, ge=1, le=131072, strict=True)
    chat_max_tokens_field: TokensField = "max_completion_tokens"
    auth_mode: AuthMode = "api_key"

    @field_validator("model", "base_url")
    @classmethod
    def clean_text(cls, value: str) -> str:
        value = value.strip()
        if not value or any(ord(char) < 32 or ord(char) == 127 for char in value):
            raise ValueError("Invalid configuration text")
        return value

    @field_validator("supported_options")
    @classmethod
    def check_options(cls, value: list[str]) -> list[str]:
        if "max_output_tokens" not in value or len(set(value)) != len(value):
            raise ValueError("Options must be unique and support max_output_tokens")
        return value


class ModelConfiguration(ModelFields):
    id: str
    api_key_configured: bool


class CreateModelConfiguration(ModelFields):
    id: str = Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,99}$")
    api_key: SecretStr | None = Field(default=None, repr=False, exclude=True)

    @field_validator("api_key")
    @classmethod
    def check_key(cls, value: SecretStr | None) -> SecretStr | None:
        if value is not None:
            key = value.get_secret_value()
            if not key.strip() or len(key) > 8192 or any(ord(c) < 32 or ord(c) == 127 for c in key):
                raise ValueError("Invalid API key")
        return value


class UpdateModelConfiguration(ContractModel):
    protocol: Protocol | None = None
    model: str | None = Field(default=None, min_length=1, max_length=256)
    base_url: str | None = Field(default=None, min_length=1, max_length=2048)
    supported_options: list[OptionName] | None = None
    supports_tools: bool | None = None
    supports_streaming: bool | None = None
    context_window_tokens: int | None = Field(default=None, ge=1, le=100_000_000, strict=True)
    default_max_output_tokens: int | None = Field(default=None, ge=1, le=131072, strict=True)
    chat_max_tokens_field: TokensField | None = None
    auth_mode: AuthMode | None = None
    api_key: SecretStr | None = Field(default=None, repr=False, exclude=True)

    _check_key = field_validator("api_key")(CreateModelConfiguration.check_key.__func__)

    @model_validator(mode="after")
    def reject_null_config(self):
        nullable = {"api_key", "context_window_tokens", "default_max_output_tokens"}
        if any(getattr(self, field) is None for field in self.model_fields_set - nullable):
            raise ValueError("Only credentials and automatic model limits can be null")
        return self


class DeletedModel(ContractModel):
    id: str
    deleted: Literal[True] = True


class TestModelConfiguration(ModelFields):
    test_tools: bool = False
    saved_model_id: str | None = Field(default=None, min_length=1, max_length=256)
    api_key: SecretStr | None = Field(default=None, repr=False, exclude=True)
    max_output_tokens: int = Field(default=4096, ge=1, le=131072, strict=True)

    _check_key = field_validator("api_key")(CreateModelConfiguration.check_key.__func__)


class ModelConnectionResult(ContractModel):
    ok: Literal[True] = True
    latency_ms: int = Field(ge=0)
    protocol: Protocol
    model: str
    stream: bool
    usage: Usage


async def _generate(service: ModelService, request: ChatRequest) -> ModelOutput:
    adapter = service.prepare(request)
    if not request.stream:
        return await service.complete(adapter, request)
    async with aclosing(service.events(adapter, request)) as events:
        async for event in events:
            if isinstance(event, CompletedEvent):
                return event.output
    raise GatewayError("connection_test_empty_output", "No test output was received.", 502)


async def _verify_tool_round_trip(
    service: ModelService, request: ChatRequest, first: ModelOutput
) -> ModelOutput:
    # This probe has no access to the application registry, sessions or workspace.
    calls = [p for p in first.message.content if isinstance(p, ToolCallPart)]
    if (
        first.finish_reason != "tool_calls"
        or len(calls) != 1
        or (calls[0].name != "probe" or calls[0].arguments)
    ):
        raise GatewayError(
            "connection_test_tool_call", "Expected exactly one argument-free probe call.", 502
        )
    value = secrets.token_hex(12)
    result = Message(role="tool", content=[ToolResultPart(tool_call_id=calls[0].id, content=value)])
    followup = ChatRequest(
        model=request.model,
        messages=[*request.messages, first.message, result],
        tools=request.tools,
        options=request.options,
        stream=request.stream,
    )
    second = await _generate(service, followup)
    if (
        second.finish_reason != "stop"
        or any(not isinstance(part, TextPart) for part in second.message.content)
        or "".join(part.text for part in second.message.content).strip() != value
    ):
        raise GatewayError(
            "connection_test_tool_result", "The model did not return the probe value.", 502
        )
    totals = {}
    for key, a in first.usage.model_dump().items():
        b = getattr(second.usage, key)
        totals[key] = a + b if a is not None and b is not None else None
    return second.model_copy(update={"usage": Usage(**totals)})


async def _finish_commit(commit: Coroutine) -> None:
    """Hold the config lock through database and catalog updates even on cancellation."""
    task = asyncio.create_task(commit)
    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
    task.result()
    if cancelled:
        raise asyncio.CancelledError


def check_credential_destination(previous: ModelConfig, target: ModelConfig, code: str) -> None:
    if previous.base_url != target.base_url or previous.protocol != target.protocol:
        raise GatewayError(
            code, "Enter an explicit API key for the changed endpoint or protocol.", 422
        )


def _matches_preview(source: ModelConfig | None, configs: list[ModelConfig]) -> bool:
    if source is None or not (key := source.credential()):
        return False
    return all(
        config.base_url == source.base_url
        and config.protocol == source.protocol
        and config.credential() == key
        for config in configs
    )


class ModelConfigurationStore:
    def __init__(self, repository: Repository, service: ModelService) -> None:
        self.repository = repository
        self.service = service
        self._test_slots = asyncio.Semaphore(2)

    async def load(self) -> None:
        catalog = dict(self.service.models)
        for saved in await self.repository.model_configurations():
            if saved["deleted"]:
                catalog.pop(saved["id"], None)
            else:
                catalog[saved["id"]] = ModelConfig(
                    **saved["config"],
                    api_key=SecretStr(saved["api_key"]) if saved["api_key"] else None,
                )
        self.service.models = catalog

    @staticmethod
    def view(config: ModelConfig) -> ModelConfiguration:
        public = config.model_dump(exclude={"api_key_env"})
        return ModelConfiguration(
            **public,
            auth_mode="api_key" if config.requires_api_key() else "none",
            api_key_configured=bool(config.credential()),
        )

    def list(self) -> list[ModelConfiguration]:
        return [self.view(config) for config in self.service.models.values()]

    async def _persist(self, model_id: str, config: ModelConfig | None) -> None:
        async def commit():
            stored = None
            key = None
            if config is not None:
                stored = config.model_dump(mode="json") | {"auth_mode": config.auth_mode}
                key = config.api_key.get_secret_value() if config.api_key else None
            await self.repository.save_model_configuration(model_id, stored, key)
            # Durable storage and the live catalog change as one cancellation-safe operation.
            catalog = dict(self.service.models)
            if config is None:
                catalog.pop(model_id, None)
            else:
                catalog[model_id] = config
            self.service.models = catalog

        await _finish_commit(commit())

    @staticmethod
    def _build(
        model_id: str,
        fields: dict,
        body: CreateModelConfiguration | UpdateModelConfiguration | TestModelConfiguration,
        previous: ModelConfig | None = None,
    ) -> ModelConfig:
        try:
            normalized = ModelFields.model_validate(fields).model_dump()
            config = ModelConfig(id=model_id, **normalized)
        except (ValidationError, ValueError):
            # Pydantic diagnostics can contain submitted credentials or URLs.
            raise GatewayError("invalid_request", "Invalid model configuration.", 422) from None

        if not config.requires_api_key():
            return config
        if "api_key" in body.model_fields_set:
            config.api_key = body.api_key
        elif (
            previous and previous.requires_api_key() and (previous.api_key or previous.api_key_env)
        ):
            # Bind even dormant environment references to their original destination.
            check_credential_destination(previous, config, "connection_test_key_required")
            config.api_key, config.api_key_env = previous.api_key, previous.api_key_env
        return config

    async def create(self, body: CreateModelConfiguration) -> ModelConfiguration:
        async with self.service.configuration_lock:
            if body.id in self.service.models:
                raise GatewayError("model_exists", "A model with this ID already exists.", 409)
            config = self._build(body.id, body.model_dump(exclude={"id"}), body)
            await self._persist(body.id, config)
            return self.view(config)

    async def import_models(
        self, configs: list[ModelConfig], *, source_id: str | None, expires_at: float
    ) -> tuple[list[str], list[str]]:
        async with self.service.configuration_lock:
            # A preview may have waited for the lock while a saved key was revoked.
            source = self.service.models.get(source_id) if source_id else None
            if expires_at <= monotonic() or (source_id and not _matches_preview(source, configs)):
                raise GatewayError(
                    "model_discovery_expired", "Fetch the model list again before importing.", 409
                )
            catalog = dict(self.service.models)
            known = {
                (item.base_url, item.protocol, item.model): item.id for item in catalog.values()
            }
            added, skipped, values = [], [], []
            for config in configs:
                identity = (config.base_url, config.protocol, config.model)
                existing = known.get(identity)
                if existing is not None:
                    skipped.append(existing)
                    continue
                alias = config.model
                if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,99}", alias):
                    slug = re.sub(r"[^a-zA-Z0-9_.-]", "-", alias).strip("-_.")[:70] or "model"
                    alias = f"{slug}-{hashlib.sha256(config.model.encode()).hexdigest()[:10]}"
                if alias in catalog:
                    suffix = hashlib.sha256("|".join(identity).encode()).hexdigest()[:10]
                    alias = f"{alias[:80]}-{suffix}"
                base_alias, index = alias, 2
                while alias in catalog:
                    alias = f"{base_alias[:90]}-{index}"
                    index += 1
                saved = config.model_copy(update={"id": alias})
                if source is not None:
                    # Keep environment-backed credentials out of SQLite.
                    saved.api_key, saved.api_key_env = source.api_key, source.api_key_env
                catalog[alias] = saved
                known[identity] = alias
                added.append(alias)
                values.append(
                    {
                        "id": alias,
                        "config": saved.model_dump(mode="json") | {"auth_mode": saved.auth_mode},
                        "api_key": saved.api_key.get_secret_value() if saved.api_key else None,
                    }
                )

            async def commit():
                await self.repository.insert_model_configurations(values)
                self.service.models = catalog

            if values:
                await _finish_commit(commit())
            return added, skipped

    async def update(self, model_id: str, body: UpdateModelConfiguration) -> ModelConfiguration:
        async with self.service.configuration_lock:
            previous = self.service.models.get(model_id)
            if previous is None:
                raise GatewayError("model_not_found", "Unknown model alias.", 404)
            fields = self.view(previous).model_dump(exclude={"id", "api_key_configured"})
            fields.update(body.model_dump(exclude_unset=True))
            config = self._build(model_id, fields, body, previous)
            await self._persist(model_id, config)
            return self.view(config)

    async def delete(self, model_id: str) -> DeletedModel:
        async with self.service.configuration_lock:
            if model_id not in self.service.models:
                raise GatewayError("model_not_found", "Unknown model alias.", 404)
            await self._persist(model_id, None)
            return DeletedModel(id=model_id)

    async def test_connection(
        self, body: TestModelConfiguration, timeout_seconds: float
    ) -> ModelConnectionResult:
        try:
            async with asyncio.timeout(timeout_seconds), self._test_slots:
                return await self._test_connection(body)
        except TimeoutError:
            raise GatewayError(
                "connection_test_timeout", "The connection test timed out.", 504, True
            ) from None

    async def _test_connection(self, body: TestModelConfiguration) -> ModelConnectionResult:
        # Resolve credentials after acquiring a slot. Release the config lock before network I/O.
        async with self.service.configuration_lock:
            previous = None
            if body.saved_model_id is not None:
                previous = self.service.models.get(body.saved_model_id)
                if previous is None:
                    raise GatewayError("model_not_found", "Unknown model alias.", 404)
            config = self._build(
                "connection-test",
                body.model_dump(exclude={"saved_model_id", "max_output_tokens", "test_tools"}),
                body,
                previous,
            )
            config = config.bind_credentials()
            if not config.is_available():
                raise GatewayError(
                    "missing_api_key", "An API key is required to test this model.", 422
                )

        service = ModelService([config], self.service.transport)
        prompt = (
            "Call probe with no arguments exactly once. Then return only the exact value "
            "from the tool, without quotes, formatting or explanation."
            if body.test_tools
            else "Reply with OK."
        )
        request = ChatRequest(
            model=config.id,
            messages=[Message(role="user", content=[TextPart(text=prompt)])],
            tools=[ToolDefinition(name="probe", description="Return a random test value.")]
            if body.test_tools
            else [],
            tool_choice="auto" if body.test_tools else "none",
            options=GenerationOptions(max_output_tokens=body.max_output_tokens),
            stream=config.supports_streaming,
        )
        started = monotonic()
        output = await _generate(service, request)
        if body.test_tools:
            output = await _verify_tool_round_trip(service, request, output)
        if not any(
            isinstance(part, TextPart) and part.text.strip() for part in output.message.content
        ):
            if output.finish_reason == "length":
                raise GatewayError(
                    "connection_test_output_limit",
                    "The model reached the test output limit before returning text.",
                    502,
                )
            raise GatewayError(
                "connection_test_empty_output", "The model returned no test response.", 502
            )
        if output.finish_reason not in {"stop", "length"} or any(
            isinstance(part, ToolCallPart) for part in output.message.content
        ):
            raise GatewayError(
                "connection_test_unexpected_output",
                "The model returned an unexpected response.",
                502,
            )
        # Do not return generated text or upstream identifiers: a provider could
        # echo credentials in either. A bounded successful generation is sufficient.
        return ModelConnectionResult(
            latency_ms=max(0, int((monotonic() - started) * 1000)),
            protocol=config.protocol,
            model=config.model,
            stream=request.stream,
            usage=output.usage,
        )


async def check_configuration_request(request: Request) -> None:
    check_origin(request)
    if request.method in {"POST", "PATCH"}:
        content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if content_type != "application/json":
            raise GatewayError(
                "invalid_content_type", "Model settings require application/json.", 415
            )


router = APIRouter(
    prefix="/api/model-configs",
    tags=["Model configuration"],
    dependencies=[Depends(check_configuration_request)],
)
errors = {
    code: {"model": ErrorResponse} for code in (403, 404, 409, 415, 422, 429, 500, 502, 503, 504)
}


def store(request: Request) -> ModelConfigurationStore:
    return request.app.state.model_configurations


def envelope(request: Request, data):
    return {"request_id": request.state.request_id, "data": data}


@router.get("", response_model=ApiResponse[list[ModelConfiguration]], responses=errors)
async def list_configurations(request: Request):
    return envelope(request, store(request).list())


@router.post("", status_code=201, response_model=ApiResponse[ModelConfiguration], responses=errors)
async def create_configuration(body: CreateModelConfiguration, request: Request):
    return envelope(request, await store(request).create(body))


@router.post("/test", response_model=ApiResponse[ModelConnectionResult], responses=errors)
async def test_configuration(body: TestModelConfiguration, request: Request):
    return envelope(
        request,
        await store(request).test_connection(
            body, request.app.state.settings.model_test_timeout_seconds
        ),
    )


@router.patch("/{model_id}", response_model=ApiResponse[ModelConfiguration], responses=errors)
async def update_configuration(model_id: str, body: UpdateModelConfiguration, request: Request):
    return envelope(request, await store(request).update(model_id, body))


@router.delete("/{model_id}", response_model=ApiResponse[DeletedModel], responses=errors)
async def delete_configuration(model_id: str, request: Request):
    return envelope(request, await store(request).delete(model_id))
