"""Session context estimates use full eligible history and frozen running settings."""

import asyncio

import httpx
import pytest
from model_helpers import model_config, model_stream, tool_call
from test_model_settings import body as model_body
from test_model_settings import client_for
from test_session_api import (
    BlockingModelStream,
    api,
    create_body,
    data,
    session,
    submit,
    wait_terminal,
)
from test_skill_execution import import_skill, provider_response

from app.context_usage import estimate_tokens


async def usage(client, sid, **overrides):
    return data(
        await client.post(
            f"/api/sessions/{sid}/context-usage",
            json={"model": "test", "tools": [], **overrides},
        )
    )


def test_estimator_weights_unicode_and_large_tool_payloads():
    assert estimate_tokens("中文" * 100) > estimate_tokens("ab" * 100)
    assert estimate_tokens({"content": "log " * 10000}) > 9000


@pytest.mark.parametrize("protocol", ["openai_chat", "openai_responses", "anthropic_messages"])
async def test_full_history_is_not_paginated_or_accumulated_usage(tmp_path, protocol):
    async with api(
        tmp_path,
        lambda _: provider_response(protocol),
        model=model_config(protocol=protocol, context_window_tokens=128000),
    ) as (client, _):
        created = await session(client)
        before = await usage(client, created["id"])
        assert before["message_count"] == 0
        assert before["context_window_tokens"] == 128000
        for index in range(2):
            current = data(await client.get(f"/api/sessions/{created['id']}"))
            run = data(
                await submit(
                    client,
                    created["id"],
                    key=f"context-run-{index}",
                    body=create_body(
                        expected_last_message_sequence=current["last_message_sequence"],
                        input={
                            "role": "user",
                            "content": [{"type": "text", "text": "中文上下文 " * 100}],
                        },
                    ),
                ),
                202,
            )
            final = await wait_terminal(client, run["id"])
            assert final["status"] == "completed"
        result = await usage(client, created["id"], tools=["echo"])
        page = data(await client.get(f"/api/sessions/{created['id']}/messages?limit=1"))
        assert len(page["items"]) == 1
        assert result["message_count"] == 4
        assert result["active_run_id"] is None
        assert result["estimated"] is True
        assert result["input_tokens"] > before["input_tokens"] + 1000
        assert result["breakdown"]["tool_definitions"] > 0
        assert result["input_tokens"] == sum(result["breakdown"].values())
        assert result["output_reserved_tokens"] == 8192
        await client.patch(f"/api/sessions/{created['id']}", json={"status": "archived"})
        assert (await usage(client, created["id"], tools=["echo"])) == result


async def test_tool_results_are_counted_but_billed_usage_is_not(tmp_path):
    calls = 0

    def handler(_):
        nonlocal calls
        calls += 1
        if calls == 1:
            return model_stream(
                {"tool_calls": [tool_call(arguments={"text": "large result " * 500})]},
                finish="tool_calls",
            )
        return model_stream(
            {"content": "Done"},
            usage={"prompt_tokens": 900000, "completion_tokens": 300, "total_tokens": 900300},
        )

    async with api(tmp_path, handler) as (client, _):
        created = await session(client)
        run = data(await submit(client, created["id"]), 202)
        final = await wait_terminal(client, run["id"])
        assert final["status"] == "completed"
        result = await usage(client, created["id"])
        assert result["message_count"] == 4
        assert result["breakdown"]["tool_results"] > 1000
        assert result["input_tokens"] < 10000


async def test_active_snapshot_ignores_next_model_and_tools_and_excludes_streaming_draft(tmp_path):
    blocked = BlockingModelStream()
    async with api(
        tmp_path,
        lambda _: httpx.Response(
            200,
            stream=blocked,
            headers={"content-type": "text/event-stream"},
        ),
        model=model_config(context_window_tokens=32000),
    ) as (client, _):
        created = await session(client)
        run = data(
            await submit(
                client, created["id"], body=create_body(options={"max_output_tokens": 2048})
            ),
            202,
        )
        await asyncio.wait_for(blocked.entered.wait(), 2)
        result = await usage(
            client, created["id"], model="not-the-active-model", tools=["not-an-active-tool"]
        )
        assert result["model"] == "test"
        assert result["active_run_id"] == run["id"]
        assert result["context_window_tokens"] == 32000
        assert result["output_reserved_tokens"] == 2048
        assert result["budget"]["input_limit_tokens"] == 32000 - 2048 - 1600
        locked = await client.patch(
            "/api/model-configs/test", json={"default_max_output_tokens": 10000}
        )
        assert locked.status_code == 409
        assert locked.json()["error"]["code"] == "model_in_use"
        assert result["message_count"] == 1
        assert result["breakdown"]["tool_definitions"] > 0
        await client.post(f"/api/runs/{run['id']}/cancel")
        await wait_terminal(client, run["id"])
        after = await usage(client, created["id"], tools=["echo"])
        assert after["message_count"] == 1
        assert after["input_tokens"] == result["input_tokens"]


async def test_skill_catalog_is_counted_without_loading_skill_body(tmp_path):
    async with api(tmp_path) as (client, _):
        skill = await import_skill(client, text="lengthy private guidance " * 1000)
        created = await session(client)
        before = await usage(client, created["id"])
        data(
            await client.patch(f"/api/sessions/{created['id']}", json={"skill_ids": [skill["id"]]})
        )
        after = await usage(client, created["id"])
        assert after["breakdown"]["instructions"] > before["breakdown"]["instructions"]
        assert after["breakdown"]["tool_definitions"] > before["breakdown"]["tool_definitions"]
        assert after["input_tokens"] < 2000


async def test_unknown_window_and_owner_boundary(tmp_path):
    async with api(tmp_path) as (client, app):
        created = await session(client)
        assert (await usage(client, created["id"]))["context_window_tokens"] is None
        private = await app.state.repository.create_session("another-owner", "private")
        for sid in (private["id"], "missing-session"):
            response = await client.post(
                f"/api/sessions/{sid}/context-usage", json={"model": "test"}
            )
            assert response.status_code == 404
        response = await client.post(
            f"/api/sessions/{created['id']}/context-usage", json={"model": "missing"}
        )
        assert response.status_code == 404


async def test_window_setting_persists_and_can_be_cleared(tmp_path):
    async with client_for(tmp_path) as (client, _):
        created = data(
            await client.post("/api/model-configs", json=model_body(context_window_tokens=128000)),
            201,
        )
        assert created["context_window_tokens"] == 128000
        assert (await client.get("/api/models")).json()["data"][0][
            "context_window_tokens"
        ] == 128000
    async with client_for(tmp_path) as (client, _):
        assert data(await client.get("/api/model-configs"))[0]["context_window_tokens"] == 128000
        cleared = data(
            await client.patch("/api/model-configs/my-model", json={"context_window_tokens": None})
        )
        assert cleared["context_window_tokens"] is None
        for value in (0, -1, 1.5, True, 100000001):
            response = await client.patch(
                "/api/model-configs/my-model", json={"context_window_tokens": value}
            )
            assert response.status_code == 422


async def test_attachment_metadata_and_auto_file_tools_without_counting_unread_bytes(tmp_path):
    async with api(tmp_path) as (client, _):
        created = await session(client)
        before = await usage(client, created["id"])
        file = data(
            await client.post(
                f"/api/sessions/{created['id']}/files",
                files={"file": ("large.txt", b"unread source " * 50000, "text/plain")},
            ),
            201,
        )
        # Uploading alone has not put anything into the conversation yet.
        assert await usage(client, created["id"]) == before
        run = data(
            await submit(
                client,
                created["id"],
                body=create_body(
                    attachments=[file["id"]],
                    tools=[],
                ),
            ),
            202,
        )
        assert (await wait_terminal(client, run["id"]))["status"] == "completed"
        after = await usage(client, created["id"])
        assert after["breakdown"]["tool_definitions"] > before["breakdown"]["tool_definitions"]
        assert 0 < after["breakdown"]["messages"] < 4000


async def test_old_run_snapshots_without_window_metadata_remain_valid(tmp_path):
    async with api(tmp_path) as (client, app):
        created = await session(client)
        run = data(await submit(client, created["id"]), 202)
        await wait_terminal(client, run["id"])
        saved, snapshot = await app.state.repository.load_run(run["id"])
        snapshot["model_config"].pop("context_window_tokens")
        for field in (
            "working_context_tokens",
            "default_max_output_tokens",
            "context_safety_margin_tokens",
        ):
            snapshot["model_config"].pop(field, None)
        app.state.run_manager._validate_snapshot(saved, snapshot)


async def test_output_override_persists_and_null_restores_automatic_default(tmp_path):
    async with client_for(tmp_path) as (client, _):
        created = data(await client.post("/api/model-configs", json=model_body()), 201)
        assert created["default_max_output_tokens"] is None
        public = (await client.get("/api/models")).json()["data"][0]
        assert public["default_max_output_tokens"] == 8192
        assert "working_context_tokens" not in created
        assert "context_safety_margin_tokens" not in created
        updated = data(
            await client.patch(
                "/api/model-configs/my-model", json={"default_max_output_tokens": 16384}
            )
        )
        assert updated["default_max_output_tokens"] == 16384
    async with client_for(tmp_path) as (client, _):
        saved = data(await client.get("/api/model-configs"))[0]
        assert saved["default_max_output_tokens"] == 16384
        for value in (-1, 0, 1.5, True, "1024", 131073):
            response = await client.patch(
                "/api/model-configs/my-model", json={"default_max_output_tokens": value}
            )
            assert response.status_code == 422
        for field in ("working_context_tokens", "context_safety_margin_tokens"):
            assert (
                await client.patch("/api/model-configs/my-model", json={field: 1024})
            ).status_code == 422
        cleared = data(
            await client.patch(
                "/api/model-configs/my-model", json={"default_max_output_tokens": None}
            )
        )
        assert cleared["default_max_output_tokens"] is None
        assert (await client.get("/api/models")).json()["data"][0][
            "default_max_output_tokens"
        ] == 8192


async def test_preset_window_and_request_output_override_in_idle_preview(tmp_path):
    model = model_config(
        model="doubao-seed-2-1-pro-260915", base_url="https://ark.cn-beijing.volces.com/api/v3"
    )
    async with api(tmp_path, model=model) as (client, _):
        created = await session(client)
        preview = await usage(client, created["id"])
        assert preview["context_window_tokens"] == 1048576
        assert preview["window_source"] == "preset"
        assert preview["output_reserved_tokens"] == 16384
        override = await usage(client, created["id"], options={"max_output_tokens": 4096})
        assert override["output_reserved_tokens"] == 4096
        assert override["budget"]["input_limit_tokens"] == 992051
        assert (await client.get("/api/models")).json()["data"][0][
            "context_window_tokens"
        ] == 1048576
