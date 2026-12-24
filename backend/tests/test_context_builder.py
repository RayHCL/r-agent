"""Context composition, budget boundaries and provider-call guards."""

import json

import pytest
from model_helpers import model_config, model_stream, tool_call
from pydantic import ValidationError
from test_context_usage import usage
from test_session_api import api, create_body, data, error, events, session, submit, wait_terminal
from test_skill_execution import provider_response

from app.context_builder import ContextBuilder
from app.context_policy import ContextPolicy, policy_from_snapshot, resolve_context_policy
from app.context_usage import estimate_tokens
from app.contracts import GenerationOptions, ToolDefinition
from app.errors import GatewayError
from app.prompt_security import base_messages, protect_history


def text_message(role="user", text="Keep this instruction"):
    return {"role": role, "content": [{"type": "text", "text": text}]}


def build(*, model=None, history=None, options=None, definitions=None, policy=None):
    return ContextBuilder().build(
        session_id="session",
        model=model or model_config(),
        history=history if history is not None else [text_message()],
        skills=[],
        definitions=definitions or [],
        options=options or GenerationOptions(),
        policy=policy,
    )


def test_model_default_applies_only_when_output_option_is_omitted():
    model = model_config(default_max_output_tokens=8192, context_window_tokens=16384)
    plan = build(model=model, options=GenerationOptions(temperature=0.5))
    assert plan.request().options.max_output_tokens == 8192
    assert plan.options.temperature == 0.5
    assert plan.usage.output_reserved_tokens == 8192
    assert plan.usage.budget.input_limit_tokens == 7372
    assert plan.usage.budget.safety_margin_tokens == 820
    explicit = build(model=model, options=GenerationOptions(max_output_tokens=1024))
    assert explicit.request().options.max_output_tokens == 1024
    # A saved Run's resolved options must survive changes to model defaults.
    restored = build(
        model=model_config(default_max_output_tokens=16384),
        options=GenerationOptions.model_validate(plan.options.model_dump(mode="json")),
    )
    assert restored.options.max_output_tokens == 8192


def test_unknown_window_has_no_invented_limit_and_preserves_history():
    history = [text_message(), text_message("assistant", "A retained answer"), text_message()]
    plan = build(history=history)
    assert plan.usage.budget.status == "unknown"
    assert plan.usage.context_window_tokens is None
    assert plan.usage.budget.input_limit_tokens is None
    assert plan.usage.budget.remaining_tokens is None
    assert plan.usage.budget.warning_threshold_tokens is None
    assert plan.usage.budget.safety_margin_tokens is None
    assert plan.options.max_output_tokens == 8192
    assert [
        message.model_dump(mode="json") for message in plan.request().messages
    ] == base_messages() + history


def test_seed_profile_uses_real_model_and_provider_not_alias():
    model = model_config(
        model="doubao-seed-2-1-pro-260915", base_url="https://ark.cn-beijing.volces.com/api/v3"
    )
    policy = resolve_context_policy(model)
    assert policy.context_window_tokens == 1048576
    assert policy.window_source == "preset"
    assert policy.default_output_tokens == 16384
    assert policy.safety_margin_tokens == 52429
    plan = build(model=model, history=[text_message(text="abcd" * 160000)])
    assert plan.usage.input_tokens > 131072
    assert plan.usage.budget.status == "within_budget"
    assert plan.usage.budget.input_limit_tokens == 979763
    assert plan.usage.compaction == "disabled"
    plan.request()
    # Endpoint IDs and proxy aliases don't prove a model's actual capacity.
    assert resolve_context_policy(model_config(id=model.model)).context_window_tokens is None
    assert (
        resolve_context_policy(
            model.model_copy(update={"base_url": "https://proxy.test/v1"})
        ).context_window_tokens
        is None
    )
    overridden = resolve_context_policy(
        model.model_copy(update={"context_window_tokens": 32000, "default_max_output_tokens": 4096})
    )
    assert overridden.context_window_tokens == 32000
    assert overridden.window_source == "override"
    assert overridden.default_output_tokens == 4096


def test_automatic_output_scales_down_for_small_windows():
    plan = build(model=model_config(context_window_tokens=1024))
    assert plan.options.max_output_tokens == 128
    assert plan.usage.budget.safety_margin_tokens == 52
    assert plan.usage.budget.status == "within_budget"
    plan.request()


def test_warning_threshold_tracks_available_model_input():
    model = model_config(context_window_tokens=20000, default_max_output_tokens=1024)
    before = build(model=model, history=[text_message(text="abcd" * 14000)])
    after = build(model=model, history=[text_message(text="abcd" * 16000)])
    assert before.usage.budget.status == "within_budget"
    assert after.usage.budget.status == "near_limit"
    assert after.usage.budget.warning_threshold_tokens == 15280
    after.request()


@pytest.mark.parametrize("headroom,allowed", [(1, True), (0, True), (-1, False)])
def test_window_guard_reserves_output_and_margin_at_exact_boundary(headroom, allowed):
    tokens = build().usage.input_tokens
    policy = ContextPolicy(
        context_window_tokens=tokens + 8192 + 256 + headroom,
        default_output_tokens=8192,
        safety_margin_tokens=256,
    )
    plan = build(policy=policy)
    if allowed:
        assert plan.request().messages[-1].content[0].text == "Keep this instruction"
    else:
        with pytest.raises(GatewayError) as caught:
            plan.request()
        assert caught.value.detail.code == "context_window_exceeded"
        assert caught.value.detail.details["estimated_input_tokens"] == tokens
        assert plan.usage.budget.remaining_tokens == 0


def test_output_and_margin_can_exhaust_window_without_negative_capacity():
    plan = build(model=model_config(context_window_tokens=1024, default_max_output_tokens=1024))
    assert plan.usage.budget.input_limit_tokens == 0
    assert plan.usage.budget.status == "window_exceeded"
    with pytest.raises(GatewayError):
        plan.request()


def test_complete_tool_groups_are_preserved_and_estimate_counts_exact_canonical_request():
    history = [
        text_message(),
        {
            "role": "assistant",
            "content": [
                {
                    "type": "tool_call",
                    "id": "call_1",
                    "name": "echo",
                    "arguments": {"text": "中文"},
                }
            ],
        },
        {
            "role": "tool",
            "content": [
                {
                    "type": "tool_result",
                    "tool_call_id": "call_1",
                    "content": "中文",
                    "is_error": False,
                }
            ],
        },
        text_message(text="Keep going"),
    ]
    plan = build(history=history, definitions=[ToolDefinition(name="echo")])
    request = plan.request().model_dump(mode="json")
    assert request["messages"] == base_messages() + protect_history(history)
    assert plan.usage.input_tokens == sum(
        estimate_tokens(message) + 6 for message in request["messages"]
    ) + estimate_tokens(request["tools"])
    # Partial groups are displayable during execution, but cannot reach a provider.
    pending = build(history=history[:2])
    assert pending.usage.message_count == 2
    with pytest.raises(ValidationError, match="All tool calls need results"):
        pending.request()


@pytest.mark.parametrize("protocol", ["openai_chat", "openai_responses", "anthropic_messages"])
async def test_active_preview_and_provider_share_plan_and_resolved_output(
    tmp_path, monkeypatch, protocol
):
    plans = []
    original = ContextBuilder.build

    def record(self, **kwargs):
        plan = original(self, **kwargs)
        plans.append(plan)
        return plan

    monkeypatch.setattr(ContextBuilder, "build", record)
    calls = []

    async def handler(request):
        payload = json.loads(request.content)
        calls.append(payload)
        execution_plan = plans[-1]
        preview = await usage(client, created["id"], model="ignored", tools=["ignored"])
        assert preview == execution_plan.usage.model_dump(mode="json")
        assert preview["output_reserved_tokens"] == 8192
        assert preview["budget"]["input_limit_tokens"] == 52608
        assert preview["budget"]["safety_margin_tokens"] == 3200
        output_field = {
            "openai_chat": "max_completion_tokens",
            "openai_responses": "max_output_tokens",
            "anthropic_messages": "max_tokens",
        }[protocol]
        assert payload[output_field] == 8192
        return provider_response(protocol)

    async with api(
        tmp_path,
        handler,
        model=model_config(
            protocol=protocol,
            default_max_output_tokens=8192,
            context_window_tokens=64000,
        ),
    ) as (client, _):
        created = await session(client)
        run = data(await submit(client, created["id"]), 202)
        assert run["config"]["options"]["max_output_tokens"] == 8192
        final = await wait_terminal(client, run["id"])
        assert final["status"] == "completed", final["error"]
        assert len(calls) == 1


async def test_oversized_submission_does_not_write_history_or_call_provider(tmp_path):
    calls = []
    async with api(
        tmp_path,
        lambda request: calls.append(request),
        model=model_config(
            context_window_tokens=4096,
            default_max_output_tokens=1024,
        ),
    ) as (client, _):
        created = await session(client)
        failure = error(
            await submit(
                client,
                created["id"],
                body=create_body(
                    input=text_message(text="large " * 5000),
                ),
            ),
            422,
            "context_window_exceeded",
        )
        assert failure["details"]["estimated_input_tokens"] > 4096
        assert calls == []
        unchanged = data(await client.get(f"/api/sessions/{created['id']}"))
        assert unchanged["active_run_id"] is None
        assert unchanged["last_message_sequence"] == 0
        assert data(await client.get(f"/api/sessions/{created['id']}/messages"))["items"] == []
        assert data(await client.get(f"/api/sessions/{created['id']}/runs"))["items"] == []


async def test_tool_result_overflow_stops_before_next_provider_call_and_preserves_replay(tmp_path):
    calls = []

    def handler(request):
        calls.append(request)
        return model_stream(
            {"tool_calls": [tool_call(arguments={"text": "result " * 2500})]}, finish="tool_calls"
        )

    async with api(
        tmp_path,
        handler,
        model=model_config(
            context_window_tokens=4096,
            default_max_output_tokens=128,
        ),
    ) as (client, _):
        created = await session(client)
        run = data(await submit(client, created["id"]), 202)
        final = await wait_terminal(client, run["id"])
        assert final["status"] == "failed"
        assert final["error"]["code"] == "context_window_exceeded"
        assert final["steps"] == 1
        assert final["tool_calls"] == 1
        history = data(await client.get(f"/api/sessions/{created['id']}/messages"))["items"]
        assert [message["role"] for message in history] == ["user", "assistant", "tool"]
        assert history[-1]["content"][0]["content"] == "result " * 2500
        replay = events(await client.get(f"/api/runs/{run['id']}/events"))
        assert replay[-1]["event"]["error"]["code"] == "context_window_exceeded"
        assert len(calls) == 1
        assert (await usage(client, created["id"]))["budget"]["status"] == "window_exceeded"


async def test_legacy_working_budget_does_not_limit_new_runs(tmp_path):
    async with api(
        tmp_path,
        model=model_config(
            working_context_tokens=1,
            context_window_tokens=32000,
        ),
    ) as (client, _):
        created = await session(client)
        run = data(await submit(client, created["id"]), 202)
        assert (await wait_terminal(client, run["id"]))["status"] == "completed"
        assert (await usage(client, created["id"]))["budget"]["status"] == "within_budget"


async def test_resolved_policy_is_frozen_and_old_runs_keep_saved_limits(tmp_path):
    async with api(tmp_path, model=model_config(context_window_tokens=32000)) as (client, app):
        created = await session(client)
        run = data(await submit(client, created["id"]), 202)
        await wait_terminal(client, run["id"])
        saved, snapshot = await app.state.repository.load_run(run["id"])
        policy = policy_from_snapshot(snapshot, saved["config"]["options"])
        assert policy.default_output_tokens == 4000
        assert policy.safety_margin_tokens == 1600
        await client.patch(
            "/api/model-configs/test",
            json={"context_window_tokens": 64000, "default_max_output_tokens": 16384},
        )
        app.state.run_manager._validate_snapshot(saved, snapshot)
        restored = build(
            model=app.state.run_manager.service.models["test"],
            policy=policy,
            options=GenerationOptions.model_validate(saved["config"]["options"]),
        )
        assert restored.usage.context_window_tokens == 32000
        assert restored.usage.output_reserved_tokens == 4000
        assert restored.usage.budget.safety_margin_tokens == 1600
        snapshot.pop("context_policy")
        snapshot["model_config"]["context_safety_margin_tokens"] = 512
        legacy = policy_from_snapshot(snapshot, {"max_output_tokens": 1024})
        assert legacy.version == "legacy_v0"
        assert legacy.default_output_tokens == 1024
        assert legacy.safety_margin_tokens == 512
        assert legacy.context_window_tokens == 32000
