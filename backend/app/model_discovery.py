"""Discover provider catalogs with bounded reads and import a private, frozen preview."""

import asyncio
import json
import re
import secrets
from dataclasses import dataclass
from time import monotonic
from urllib.parse import urlsplit

import httpx
from fastapi import APIRouter, Depends, Request
from pydantic import Field, SecretStr, field_validator

from app.config import ModelConfig
from app.contracts import ApiResponse, ContractModel, Protocol
from app.errors import GatewayError
from app.model_settings import (
    AuthMode,
    CreateModelConfiguration,
    ModelConfigurationStore,
    check_configuration_request,
    check_credential_destination,
    envelope,
    errors,
)

MAX_MODELS = 5000
MAX_PAGES = 100
MAX_BYTES = 8 * 1024 * 1024
PREVIEW_TTL = 600


class DiscoverModels(ContractModel):
    base_url: str = Field(min_length=1, max_length=2048)
    protocol: Protocol = "openai_chat"
    auth_mode: AuthMode = "api_key"
    api_key: SecretStr | None = Field(default=None, repr=False, exclude=True)
    saved_model_id: str | None = Field(default=None, min_length=1, max_length=256)

    _check_key = field_validator("api_key")(CreateModelConfiguration.check_key.__func__)

    @field_validator("base_url")
    @classmethod
    def clean_url(cls, value: str) -> str:
        return ModelConfig.validate_base_url(value.strip())


class DiscoveredModel(ContractModel):
    id: str
    name: str
    chat_supported: bool | None = None
    supports_tools: bool | None = None
    supports_streaming: bool | None = None
    context_window_tokens: int | None = None
    already_configured: bool = False


class DiscoveryResult(ContractModel):
    discovery_id: str
    models: list[DiscoveredModel]
    expires_in_seconds: int = PREVIEW_TTL


class ImportModels(ContractModel):
    discovery_id: str = Field(min_length=1, max_length=128)
    model_ids: list[str] = Field(min_length=1, max_length=MAX_MODELS)


class ImportResult(ContractModel):
    added: list[str]
    skipped: list[str]


@dataclass
class Preview:
    expires_at: float
    configs: dict[str, ModelConfig]
    source_id: str | None


def invalid_catalog() -> GatewayError:
    return GatewayError("invalid_model_catalog", "The provider returned an invalid model catalog.")


def bounded_text(value, *, maximum=256) -> str | None:
    if not isinstance(value, str) or not value.strip() or len(value) > maximum:
        return None
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        return None
    return value.strip()


def model_metadata(item: dict, *, native: bool) -> DiscoveredModel:
    model_id = bounded_text(item.get("model" if native else "id"))
    if not model_id:
        raise invalid_catalog()
    name = bounded_text(item.get("name") or item.get("display_name")) or model_id
    tasks = item.get("capabilities" if native else "task_type")
    chat = None
    if isinstance(tasks, list) and tasks:
        chat = bool(
            set(value for value in tasks if isinstance(value, str))
            & {
                "TG",
                "Reasoning",
                "Chat",
                "TextGeneration",
                "VisualQuestionAnswering",
            }
        )
    if str(item.get("status", "")).lower() in {"disabled", "retired", "offline", "unavailable"}:
        chat = False
    features = item.get("features")
    tools = None
    if native and isinstance(features, list):
        tools = "function-calling" in features
    elif isinstance(features, dict):
        tool_features = features.get("tools")
        if isinstance(tool_features, dict) and isinstance(
            tool_features.get("function_calling"), bool
        ):
            tools = tool_features["function_calling"]
    if isinstance(item.get("supports_tools"), bool):
        tools = item["supports_tools"]
    limits = item.get("model_info" if native else "token_limits")
    window = limits.get("context_window") if isinstance(limits, dict) else None
    if type(window) is not int or not 1 <= window <= 100_000_000:
        window = None
    streaming = item.get("supports_streaming")
    return DiscoveredModel(
        id=model_id,
        name=name,
        chat_supported=chat,
        supports_tools=tools,
        supports_streaming=streaming if isinstance(streaming, bool) else None,
        context_window_tokens=window,
    )


class ModelDiscoveryStore:
    def __init__(self, configurations: ModelConfigurationStore):
        self.configurations = configurations
        self.service = configurations.service
        self.previews: dict[str, Preview] = {}
        self._slots = asyncio.Semaphore(2)

    def _prune(self) -> None:
        now = monotonic()
        self.previews = {
            key: value for key, value in self.previews.items() if value.expires_at > now
        }
        while len(self.previews) >= 16:
            self.previews.pop(next(iter(self.previews)))

    async def _connection(self, body: DiscoverModels) -> ModelConfig:
        async with self.service.configuration_lock:
            config = ModelConfig(
                id="discovery",
                model="discovery",
                protocol=body.protocol,
                base_url=body.base_url,
                auth_mode=body.auth_mode,
                api_key=body.api_key if body.auth_mode == "api_key" else None,
            )
            if body.saved_model_id is not None:
                previous = self.service.models.get(body.saved_model_id)
                if previous is None:
                    raise GatewayError("model_not_found", "Unknown saved connection.", 404)
                if config.requires_api_key() and "api_key" not in body.model_fields_set:
                    check_credential_destination(previous, config, "discovery_credentials_required")
                    credential = previous.credential()
                    config.api_key = SecretStr(credential) if credential else None
            if not config.is_available():
                raise GatewayError("missing_api_key", "Enter an API key to fetch models.", 422)
            return config

    async def _get(self, config, url, params, budget):
        transport = self.service.transport
        headers = transport.headers(config) | {"accept": "application/json"}
        async with transport.client.stream(
            "GET",
            url,
            headers=headers,
            params=params,
            follow_redirects=False,
        ) as response:
            if response.status_code in {404, 405, 501}:
                raise GatewayError(
                    "model_discovery_unsupported",
                    "This endpoint does not expose a model list.",
                    422,
                )
            transport.check_status(response)
            content = bytearray()
            async for chunk in response.aiter_bytes():
                budget[0] += len(chunk)
                if budget[0] > MAX_BYTES:
                    raise GatewayError("model_catalog_too_large", "The model catalog is too large.")
                content.extend(chunk)
        try:
            result = json.loads(content)
        except (ValueError, RecursionError):
            raise invalid_catalog() from None
        if not isinstance(result, dict) or result.get("error") or result.get("success") is False:
            raise invalid_catalog()
        return result

    @staticmethod
    def _bailian_native_url(config: ModelConfig) -> str | None:
        url = urlsplit(config.base_url)
        host = url.hostname or ""
        known = re.fullmatch(r"dashscope(?:-intl|-us)?\.aliyuncs\.com", host) or re.fullmatch(
            r"(?:[a-z0-9-]+\.maas|[a-z0-9-]+\.dashscope|[a-z0-9-]+\.[a-z0-9-]+\.maas)\.aliyuncs\.com",
            host,
        )
        if known and url.path == "/compatible-mode/v1" and config.protocol != "anthropic_messages":
            return f"{url.scheme}://{url.netloc}/api/v1/models"
        return None

    async def discover(self, body: DiscoverModels, timeout: float) -> DiscoveryResult:
        found: dict[str, DiscoveredModel] = {}
        budget, native, params = [0], False, {}
        try:
            async with asyncio.timeout(timeout), self._slots:
                config = await self._connection(body)
                url = config.base_url + "/models"
                for page in range(1, MAX_PAGES + 1):
                    try:
                        payload = await self._get(config, url, params, budget)
                    except GatewayError as exc:
                        fallback = self._bailian_native_url(config)
                        if (
                            page != 1
                            or exc.detail.code != "model_discovery_unsupported"
                            or not fallback
                        ):
                            raise
                        native, url, params = True, fallback, {"page_no": 1, "page_size": 100}
                        payload = await self._get(config, url, params, budget)
                    output = payload.get("output") if native else payload
                    if not isinstance(output, dict):
                        raise invalid_catalog()
                    entries = output.get("models" if native else "data")
                    if not isinstance(entries, list):
                        raise invalid_catalog()
                    before = len(found)
                    for item in entries:
                        if not isinstance(item, dict):
                            raise invalid_catalog()
                        entry = model_metadata(item, native=native)
                        # A broken provider must not echo the submitted key into the public result.
                        key = config.credential()
                        if key and (key in entry.id or key in entry.name):
                            raise invalid_catalog()
                        found.setdefault(entry.id, entry)
                    if len(found) > MAX_MODELS:
                        raise GatewayError(
                            "model_catalog_too_large", "Too many models in the catalog."
                        )
                    if native:
                        total = output.get("total")
                        if type(total) is not int or total < 0:
                            raise invalid_catalog()
                        more = len(found) < total
                        params = {"page_no": page + 1, "page_size": 100}
                    else:
                        more = payload.get("has_more", False)
                        if not isinstance(more, bool):
                            raise invalid_catalog()
                        if "has_more" not in payload and any(
                            payload.get(field) for field in ("next", "next_page", "next_cursor")
                        ):
                            # Never silently label a partial catalog as the complete list,
                            # or follow provider-controlled URLs with saved credentials.
                            raise invalid_catalog()
                        if more:
                            cursor = bounded_text(payload.get("last_id"))
                            if cursor is None:
                                raise invalid_catalog()
                            params = {
                                "after_id"
                                if config.protocol == "anthropic_messages"
                                else "after": cursor
                            }
                    if not more:
                        break
                    if len(found) == before:
                        raise invalid_catalog()
                else:
                    raise GatewayError("model_catalog_too_large", "Too many model catalog pages.")
        except (TimeoutError, httpx.TimeoutException):
            raise GatewayError(
                "model_discovery_timeout", "Fetching models timed out.", 504, True
            ) from None
        except httpx.RequestError:
            raise GatewayError(
                "upstream_unavailable", "Cannot reach the model service.", 502, True
            ) from None
        configs = {}
        existing = {
            saved.model
            for saved in self.service.models.values()
            if saved.base_url == config.base_url and saved.protocol == config.protocol
        }
        for entry in found.values():
            entry.already_configured = entry.id in existing
            if entry.chat_supported is not False:
                configs[entry.id] = config.model_copy(
                    update={
                        "model": entry.id,
                        "supports_tools": entry.supports_tools is True,
                        "supports_streaming": entry.supports_streaming is not False,
                        "context_window_tokens": entry.context_window_tokens,
                        "chat_max_tokens_field": "max_tokens"
                        if native
                        else "max_completion_tokens",
                    }
                )
        self._prune()
        token = secrets.token_urlsafe(24)
        reused = config.requires_api_key() and "api_key" not in body.model_fields_set
        self.previews[token] = Preview(
            monotonic() + PREVIEW_TTL, configs, body.saved_model_id if reused else None
        )
        return DiscoveryResult(
            discovery_id=token, models=sorted(found.values(), key=lambda entry: entry.id)
        )

    async def import_selected(self, body: ImportModels) -> ImportResult:
        preview = self.previews.get(body.discovery_id)
        if preview is None or preview.expires_at <= monotonic():
            self.previews.pop(body.discovery_id, None)
            raise GatewayError(
                "model_discovery_expired", "Fetch the model list again before importing.", 409
            )
        ids = list(dict.fromkeys(body.model_ids))
        if any(model_id not in preview.configs for model_id in ids):
            raise GatewayError(
                "invalid_model_selection", "Select chat models from this preview.", 422
            )
        added, skipped = await self.configurations.import_models(
            [preview.configs[model_id] for model_id in ids],
            source_id=preview.source_id,
            expires_at=preview.expires_at,
        )
        return ImportResult(added=added, skipped=skipped)


router = APIRouter(
    prefix="/api/model-discovery",
    tags=["Model discovery"],
    dependencies=[Depends(check_configuration_request)],
)


@router.post("", response_model=ApiResponse[DiscoveryResult], responses=errors)
async def discover_models(body: DiscoverModels, request: Request):
    return envelope(
        request,
        await request.app.state.model_discovery.discover(
            body,
            request.app.state.settings.model_test_timeout_seconds,
        ),
    )


@router.post("/import", response_model=ApiResponse[ImportResult], responses=errors)
async def import_models(body: ImportModels, request: Request):
    return envelope(request, await request.app.state.model_discovery.import_selected(body))
