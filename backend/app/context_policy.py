"""Versioned application defaults, resolved once and frozen into each Run."""

from dataclasses import dataclass
from typing import Literal
from urllib.parse import urlsplit

from pydantic import Field

from app.config import ModelConfig
from app.contracts import ContractModel


@dataclass(frozen=True)
class ModelProfile:
    context_window_tokens: int
    max_output_tokens: int
    agent_output_tokens: int


# Verified 2026-10-28 against the provider's model list. The 16K Agent output
# default is our policy, not the provider's 4K default answer length.
# https://console.volcengine.com/ark/region:cn-beijing/docs/model-list
ARK_PROFILES = {
    "doubao-seed-2-1-pro-260915": ModelProfile(1048576, 262144, 16384),
}


class ContextPolicy(ContractModel):
    version: Literal["auto_v1", "legacy_v0"] = "auto_v1"
    context_window_tokens: int | None = Field(default=None, ge=1)
    window_source: Literal["preset", "override", "unknown"] = "unknown"
    default_output_tokens: int = Field(ge=1, le=131072)
    safety_margin_tokens: int | None = Field(default=None, ge=0)


def resolve_context_policy(model: ModelConfig) -> ContextPolicy:
    host = urlsplit(model.base_url).hostname or ""
    profile = (
        ARK_PROFILES.get(model.model)
        if host.startswith("ark.")
        and host.endswith(".volces.com")
        and model.protocol in {"openai_chat", "openai_responses"}
        else None
    )
    window = model.context_window_tokens
    source = "override" if window is not None else "unknown"
    if window is None and profile is not None:
        window, source = profile.context_window_tokens, "preset"
    # Unknown providers retain a bounded 8K application default. With a known
    # smaller window, cap the automatic output reserve at 1/8 of that window.
    output = profile.agent_output_tokens if profile else 8192
    if profile:
        output = min(output, profile.max_output_tokens)
    if window is not None:
        output = min(output, max(1, window // 8))
    if model.default_max_output_tokens is not None:
        output = model.default_max_output_tokens
    return ContextPolicy(
        context_window_tokens=window,
        window_source=source,
        default_output_tokens=output,
        # A proportional buffer for a heuristic estimate, not an upper-bound
        # guarantee. No fictitious safety/capacity values for unknown windows.
        safety_margin_tokens=(window + 19) // 20 if window is not None else None,
    )


def policy_from_snapshot(snapshot: dict, options: dict) -> ContextPolicy:
    if "context_policy" in snapshot:
        return ContextPolicy.model_validate(snapshot["context_policy"])
    model = snapshot["model_config"]
    window = model.get("context_window_tokens")
    # Pre-policy Runs keep their saved capacity and resolved output. Never infer
    # new provider capabilities or replace an old output limit while resuming.
    return ContextPolicy(
        version="legacy_v0",
        context_window_tokens=window,
        window_source="override" if window is not None else "unknown",
        default_output_tokens=options["max_output_tokens"],
        safety_margin_tokens=model.get("context_safety_margin_tokens", 1024)
        if window is not None
        else None,
    )
