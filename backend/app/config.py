"""Trusted server configuration. API requests can select aliases, never URLs or keys."""

import json
import os
import re
from pathlib import Path
from typing import Literal, Self
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.contracts import Protocol
from app.ocr_config import OCRConfig

OptionName = Literal["max_output_tokens", "temperature", "top_p", "stop"]


class ModelConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1)
    protocol: Protocol
    model: str = Field(min_length=1)
    base_url: str
    api_key_env: str | None = None
    # Runtime-only credentials never enter public contracts or persisted Run snapshots.
    api_key: SecretStr | None = Field(default=None, exclude=True, repr=False)
    auth_mode: Literal["api_key", "none"] | None = Field(default=None, exclude=True)
    supported_options: list[OptionName] = Field(default_factory=lambda: ["max_output_tokens"])
    supports_tools: bool = True
    supports_streaming: bool = True
    context_window_tokens: int | None = Field(default=None, ge=1, le=100_000_000, strict=True)
    default_max_output_tokens: int | None = Field(default=None, ge=1, le=131072, strict=True)
    # Read older configurations/snapshots without exposing or applying these
    # superseded knobs to new Runs. Old Runs resolve their own frozen policy.
    working_context_tokens: int | None = Field(default=None, exclude=True, ge=1, strict=True)
    context_safety_margin_tokens: int | None = Field(default=None, exclude=True, ge=0, strict=True)
    chat_max_tokens_field: Literal["max_completion_tokens", "max_tokens"] = "max_completion_tokens"

    @field_validator("base_url")
    @classmethod
    def validate_base_url(cls, value: str) -> str:
        parsed = urlsplit(value)
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or any(c in value for c in "\\?#")
            or any(c in parsed.netloc for c in "@%")
            or parsed.netloc.endswith(":")
            or parsed.port == 0
            or any(character.isspace() or ord(character) < 32 for character in value)
        ):
            raise ValueError(
                "base_url must be an HTTP(S) URL without credentials, query or fragment"
            )
        return value.rstrip("/")

    @model_validator(mode="after")
    def required_option(self) -> Self:
        if "max_output_tokens" not in self.supported_options:
            raise ValueError("max_output_tokens must be supported")
        return self

    def is_available(self) -> bool:
        return not self.requires_api_key() or bool(self.credential())

    def requires_api_key(self) -> bool:
        return self.auth_mode == "api_key" or (
            self.auth_mode is None and bool(self.api_key_env or self.api_key)
        )

    def bind_credentials(self) -> Self:
        """Resolve the environment once for the lifetime of a private request."""
        key = self.credential()
        return self.model_copy(
            deep=True,
            update={
                "auth_mode": "api_key" if self.requires_api_key() else "none",
                "api_key": SecretStr(key) if key else None,
                "api_key_env": None,
            },
        )

    def credential(self) -> str | None:
        if self.auth_mode == "none":
            return None
        if self.api_key is not None:
            return self.api_key.get_secret_value()
        return os.environ.get(self.api_key_env) if self.api_key_env else None


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="R_AGENT_", env_nested_delimiter="__", extra="ignore"
    )

    models_file: Path = Path("models.json")
    local_model_urls: list[str] = Field(default_factory=list)

    @field_validator("local_model_urls")
    @classmethod
    def validate_local_models(cls, values: list[str]) -> list[str]:
        return [ModelConfig.validate_base_url(value) for value in values]

    cors_origins: list[str] = Field(
        default_factory=lambda: [
            f"http://{host}:{port}"
            for host in ("localhost", "127.0.0.1", "[::1]")
            for port in (5173, 8000)
        ]
    )
    allowed_hosts: list[str] = Field(default_factory=lambda: ["localhost", "127.0.0.1", "::1"])

    @field_validator("allowed_hosts")
    @classmethod
    def valid_allowed_hosts(cls, values: list[str]) -> list[str]:
        if not values or any(
            value != "::1" and not re.fullmatch(r"[A-Za-z0-9]+(?:[.-][A-Za-z0-9]+)*", value)
            for value in values
        ):
            raise ValueError(
                "allowed_hosts must contain explicit hostnames without ports or wildcards"
            )
        return list(dict.fromkeys(value.lower() for value in values))

    @field_validator("cors_origins")
    @classmethod
    def valid_origins(cls, values: list[str]) -> list[str]:
        from app.request_security import normalized_origin

        if any(normalized_origin(value) is None for value in values):
            raise ValueError("cors_origins must contain explicit HTTP(S) origins")
        return values

    request_timeout_seconds: float = Field(default=60, gt=0, le=600)
    connect_timeout_seconds: float = Field(default=10, gt=0, le=60)
    model_test_timeout_seconds: float = Field(default=30, gt=0, le=120)
    title_model: str | None = Field(default=None, min_length=1, max_length=256)
    title_max_output_tokens: int = Field(default=128, ge=16, le=4096)
    title_timeout_seconds: float = Field(default=15, gt=0, le=120, allow_inf_nan=False)
    max_upstream_frame_bytes: int = Field(default=1048576, ge=1024)
    max_upstream_response_bytes: int = Field(
        default=32 * 1024 * 1024, ge=1024, le=256 * 1024 * 1024
    )
    max_upstream_events: int = Field(default=200_000, ge=1, le=1_000_000)
    model_step_timeout_seconds: float = Field(default=600, gt=0, le=3600, allow_inf_nan=False)
    default_max_steps: int | None = Field(default=8, ge=1, strict=True)
    database_path: Path = Path("data/r-agent.sqlite3")
    workspace_root: Path = Path("workspace")
    opensandbox_url: str = "http://127.0.0.1:8080"
    opensandbox_api_key: SecretStr | None = Field(default=None, repr=False)
    opensandbox_image: str = Field(default="r-agent-tools:latest", min_length=1, max_length=512)
    opensandbox_timeout_seconds: int = Field(default=300, ge=60, le=86400)
    opensandbox_request_timeout_seconds: float = Field(default=15, gt=0, le=120)
    opensandbox_ready_timeout_seconds: float = Field(default=30, gt=0, le=300)
    # Set by the local launcher; remote OpenSandbox deployments leave this unset.
    opensandbox_docker_socket: Path | None = None
    opensandbox_tool_timeout_seconds: float = Field(default=20, gt=0, le=300)
    opensandbox_memory: str = Field(default="2Gi", pattern=r"^[1-9][0-9]*(Mi|Gi)$")
    ocr: OCRConfig = Field(default_factory=OCRConfig)
    max_concurrent_runs: int = Field(default=4, ge=1)
    sse_heartbeat_seconds: float = Field(default=15, gt=0)

    @field_validator("opensandbox_url")
    @classmethod
    def valid_opensandbox_url(cls, value: str) -> str:
        value = ModelConfig.validate_base_url(value)
        if urlsplit(value).path not in {"", "/"}:
            raise ValueError("opensandbox_url must contain only a scheme, host and optional port")
        return value

    @field_validator("opensandbox_image")
    @classmethod
    def valid_opensandbox_image(cls, value: str) -> str:
        if any(character.isspace() or ord(character) < 32 for character in value):
            raise ValueError("opensandbox_image must be an image reference")
        return value

    @field_validator("opensandbox_docker_socket")
    @classmethod
    def valid_docker_socket(cls, value: Path | None) -> Path | None:
        if value is not None and (not value.is_absolute() or "\x00" in str(value)):
            raise ValueError("opensandbox_docker_socket must be an absolute Unix socket path")
        return value

    @model_validator(mode="after")
    def sandbox_lifetime_budget(self) -> Self:
        minimum = (
            self.opensandbox_ready_timeout_seconds
            + max(
                self.opensandbox_tool_timeout_seconds,
                self.ocr.timeout_seconds if self.ocr.enabled else 0,
            )
            + self.opensandbox_request_timeout_seconds
            + 5
        )
        if self.opensandbox_timeout_seconds < minimum:
            raise ValueError("opensandbox_timeout_seconds is shorter than the execution budget")
        return self

    @field_validator("workspace_root", mode="before")
    @classmethod
    def valid_workspace_root(cls, value: object) -> object:
        if isinstance(value, str) and (not value.strip() or "\x00" in value):
            raise ValueError("workspace_root must be a non-empty directory path")
        return value

    @field_validator("default_max_steps", mode="before")
    @classmethod
    def parse_default_max_steps(cls, value: object) -> object:
        # Environment variables are strings; keep other inputs strictly typed.
        if isinstance(value, str):
            if value == "null":
                return None
            try:
                return int(value)
            except ValueError:
                return value
        return value


def load_models(path: Path) -> list[ModelConfig]:
    if not path.exists():
        return []
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, list):
        raise ValueError("Model configuration must be a JSON array")
    models = [ModelConfig.model_validate(value) for value in data]
    if len({model.id for model in models}) != len(models):
        raise ValueError("Model aliases must be unique")
    return models
