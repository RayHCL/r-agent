import asyncio
import json
import sqlite3
from time import monotonic

import httpx
import pytest
from model_helpers import model_config
from pydantic import SecretStr
from test_model_settings import SECRET, body, client_for, data

from app import model_discovery


def connection(**changes):
    return {"base_url": "https://provider.test/v1", "api_key": SECRET, **changes}


def catalog(*models, **metadata):
    return httpx.Response(
        200,
        json={
            "data": [{"id": item} if isinstance(item, str) else item for item in models],
            **metadata,
        },
    )


async def discover(client, **changes):
    return data(await client.post("/api/model-discovery", json=connection(**changes)))


async def import_models(client, preview, ids):
    return await client.post(
        "/api/model-discovery/import",
        json={
            "discovery_id": preview["discovery_id"],
            "model_ids": ids,
        },
    )


async def test_discovery_reads_without_writes_and_import_is_atomic_and_idempotent(tmp_path):
    calls = []

    def provider(request):
        calls.append(request)
        assert request.method == "GET"
        assert request.headers["authorization"] == f"Bearer {SECRET}"
        assert str(request.url) == "https://provider.test/v1/models"
        return catalog("qwen-small", "org/model", "qwen-small")

    async with client_for(tmp_path, handler=provider) as (client, app):
        preview = await discover(client, base_url=" https://provider.test/v1/ ")
        assert [item["id"] for item in preview["models"]] == ["org/model", "qwen-small"]
        assert data(await client.get("/api/model-configs")) == []
        assert len(calls) == 1
        responses = await asyncio.gather(
            *[
                import_models(client, preview, ["qwen-small", "org/model", "org/model"])
                for _ in range(2)
            ]
        )
        first, second = map(data, responses)
        assert len(first["added"]) + len(second["added"]) == 2
        assert len(first["skipped"]) + len(second["skipped"]) == 2
        saved = data(await client.get("/api/model-configs"))
        assert len(saved) == 2
        assert next(item for item in saved if item["model"] == "org/model")["id"].startswith(
            "org-model-"
        )
        assert all(item["supports_tools"] is False for item in saved)
        assert all(item["api_key_configured"] for item in saved)
        assert all(config.credential() == SECRET for config in app.state.service.models.values())
        assert len(calls) == 1
        with sqlite3.connect(tmp_path / "models.sqlite3") as db:
            assert db.execute("SELECT count(*) FROM messages").fetchone()[0] == 0
    async with client_for(tmp_path) as (client, _):
        restored = data(await client.get("/api/model-configs"))
        assert sorted(restored, key=lambda item: item["id"]) == sorted(
            saved, key=lambda item: item["id"]
        )


async def test_ark_metadata_filters_nonchat_and_retired_models(tmp_path):
    response = catalog(
        {
            "id": "doubao-mini",
            "task_type": ["TextGeneration", "VisualQuestionAnswering"],
            "features": {"tools": {"function_calling": True}},
            "token_limits": {"context_window": 262144},
        },
        {"id": "embedding", "task_type": ["TextEmbedding"]},
        {"id": "retired", "task_type": ["TextGeneration"], "status": "Retired"},
        {"id": "image", "task_type": ["TextToImage"]},
    )
    async with client_for(tmp_path, handler=lambda _: response) as (client, _):
        preview = await discover(client)
        metadata = next(item for item in preview["models"] if item["id"] == "doubao-mini")
        assert metadata["supports_tools"] is True
        assert metadata["context_window_tokens"] == 262144
        assert [item["id"] for item in preview["models"] if item["chat_supported"] is False] == [
            "embedding",
            "image",
            "retired",
        ]
        assert (await import_models(client, preview, ["doubao-mini", "image"])).status_code == 422
        assert data(await client.get("/api/model-configs")) == []
        assert data(await import_models(client, preview, ["doubao-mini"]))["added"] == [
            "doubao-mini"
        ]
        saved = data(await client.get("/api/model-configs"))[0]
        assert saved["supports_tools"] is True and saved["context_window_tokens"] == 262144
        assert saved["default_max_output_tokens"] is None


async def test_saved_key_reuse_requires_same_destination_and_protocol(tmp_path):
    calls = []

    def provider(request):
        calls.append(request)
        return catalog("found")

    model = model_config(api_key=SecretStr(SECRET), auth_mode="api_key")
    async with client_for(tmp_path, models=[model], handler=provider) as (client, _):
        payload = {"base_url": model.base_url, "saved_model_id": model.id}
        data(await client.post("/api/model-discovery", json=payload))
        assert calls[-1].headers["authorization"] == f"Bearer {SECRET}"
        for changed in (
            {"base_url": "https://other.test/v1"},
            {"protocol": "anthropic_messages"},
            {"api_key": None},
        ):
            response = await client.post("/api/model-discovery", json=payload | changed)
            assert response.status_code == 422
        assert len(calls) == 1
        data(
            await client.post(
                "/api/model-discovery",
                json=payload | {"base_url": "https://other.test/v1", "api_key": "new-key"},
            )
        )
        assert calls[-1].headers["authorization"] == "Bearer new-key"
        data(
            await client.post(
                "/api/model-discovery",
                json=payload | {"base_url": "http://localhost:1234/v1", "auth_mode": "none"},
            )
        )
        assert "authorization" not in calls[-1].headers


@pytest.mark.parametrize(
    "base",
    [
        "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "https://dashscope-intl.aliyuncs.com/compatible-mode/v1",
        "https://workspace.cn-beijing.maas.aliyuncs.com/compatible-mode/v1",
    ],
)
async def test_bailian_native_fallback_paginates_on_the_same_host(tmp_path, base):
    calls = []

    def provider(request):
        calls.append(request)
        assert request.url.host == httpx.URL(base).host
        if request.url.path.startswith("/compatible-mode/"):
            return httpx.Response(404)
        page = int(request.url.params["page_no"])
        return httpx.Response(
            200,
            json={
                "success": True,
                "output": {
                    "total": 2,
                    "page_no": page,
                    "models": [
                        {
                            "model": f"qwen-{page}",
                            "features": ["function-calling"],
                            "capabilities": ["TG"],
                            "model_info": {"context_window": 128000},
                        }
                    ],
                },
            },
        )

    async with client_for(tmp_path, handler=provider) as (client, _):
        preview = await discover(client, base_url=base)
        assert len(preview["models"]) == 2 and len(calls) == 3
        data(await import_models(client, preview, ["qwen-1", "qwen-2"]))
        assert all(
            item["base_url"] == base and item["chat_max_tokens_field"] == "max_tokens"
            for item in data(await client.get("/api/model-configs"))
        )


@pytest.mark.parametrize(
    "protocol,cursor", [("openai_chat", "after"), ("anthropic_messages", "after_id")]
)
async def test_cursor_pagination_and_protocol_headers(tmp_path, protocol, cursor):
    calls = []

    def provider(request):
        calls.append(request)
        if protocol == "anthropic_messages":
            assert request.headers["x-api-key"] == SECRET
            assert request.headers["anthropic-version"] == "2023-06-01"
            assert "authorization" not in request.headers
        if len(calls) == 1:
            return catalog("first", has_more=True, last_id="first")
        assert request.url.params[cursor] == "first"
        return catalog("second", has_more=False)

    async with client_for(tmp_path, handler=provider) as (client, _):
        assert len((await discover(client, protocol=protocol))["models"]) == 2


async def test_import_preserves_existing_configuration_and_resolves_alias_collisions(tmp_path):
    models = [model_config(id="same", model="same", base_url="https://other.test/v1")]
    async with client_for(
        tmp_path, models=models, handler=lambda _: catalog("same", "existing")
    ) as (client, _):
        saved = data(
            await client.post(
                "/api/model-configs", json=body(id="custom", model="existing", supports_tools=True)
            ),
            201,
        )
        preview = await discover(client)
        assert (
            next(item for item in preview["models"] if item["id"] == "existing")[
                "already_configured"
            ]
            is True
        )
        result = data(await import_models(client, preview, ["same", "existing"]))
        assert result["skipped"] == ["custom"] and result["added"][0].startswith("same-")
        assert saved in data(await client.get("/api/model-configs"))


async def test_import_rolls_back_entire_batch_when_storage_fails(tmp_path):
    async with client_for(tmp_path, handler=lambda _: catalog("first", "second")) as (client, app):
        preview = await discover(client)
        await app.state.repository._call(
            lambda: app.state.repository._db.execute(
                "CREATE TRIGGER reject_second BEFORE INSERT ON model_configurations "
                "WHEN NEW.id='second' BEGIN SELECT RAISE(ABORT, 'reject'); END"
            )
        )
        assert (await import_models(client, preview, ["first", "second"])).status_code == 503
        assert data(await client.get("/api/model-configs")) == []
        assert await app.state.repository.model_configurations() == []


@pytest.mark.parametrize(
    "status,code",
    [
        (401, "upstream_auth_error"),
        (403, "upstream_auth_error"),
        (404, "model_discovery_unsupported"),
        (429, "upstream_rate_limited"),
        (500, "upstream_unavailable"),
        (302, "upstream_rejected"),
    ],
)
async def test_provider_errors_are_sanitized_and_redirects_not_followed(tmp_path, status, code):
    calls = []

    def provider(request):
        calls.append(request)
        return httpx.Response(
            status, text=SECRET, headers={"Location": "https://attacker.test/models"}
        )

    async with client_for(tmp_path, handler=provider) as (client, _):
        response = await client.post("/api/model-discovery", json=connection())
        assert response.json()["error"]["code"] == code
        assert SECRET not in response.text and "attacker" not in response.text
        assert len(calls) == 1


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"data": "bad"},
        {"data": [{}]},
        {"data": [{"id": SECRET}]},
        {"data": [{"id": "a", "name": SECRET}]},
        {"data": [], "has_more": True, "last_id": "a"},
        {"data": [{"id": "a"}], "has_more": True},
    ],
)
async def test_malformed_catalogs_are_rejected(tmp_path, payload):
    async with client_for(tmp_path, handler=lambda _: httpx.Response(200, json=payload)) as (
        client,
        _,
    ):
        response = await client.post("/api/model-discovery", json=connection())
        assert response.json()["error"]["code"] == "invalid_model_catalog"
        assert SECRET not in response.text


async def test_timeout_size_limit_and_expired_previews(tmp_path, monkeypatch):
    async def slow(_):
        await asyncio.sleep(1)
        return catalog("one")

    async with client_for(tmp_path, handler=slow) as (client, app):
        app.state.settings.model_test_timeout_seconds = 0.01
        response = await client.post("/api/model-discovery", json=connection())
        assert response.json()["error"]["code"] == "model_discovery_timeout"
    async with client_for(tmp_path, handler=lambda _: catalog("one")) as (client, app):
        preview = await discover(client)
        app.state.model_discovery.previews[preview["discovery_id"]].expires_at = monotonic() - 1
        assert (await import_models(client, preview, ["one"])).json()["error"][
            "code"
        ] == "model_discovery_expired"
        monkeypatch.setattr(model_discovery, "MAX_BYTES", 5)
        response = await client.post("/api/model-discovery", json=connection())
        assert response.json()["error"]["code"] == "model_catalog_too_large"


async def test_request_validation_and_origin_boundary(tmp_path):
    async with client_for(tmp_path) as (client, _):
        for patch in (
            {"base_url": "file:///tmp/models"},
            {"base_url": "https://provider.test/v1?key=secret"},
            {"api_key": "bad\nkey"},
            {"protocol": "unknown"},
        ):
            assert (
                await client.post("/api/model-discovery", json=connection(**patch))
            ).status_code == 422
        assert (
            await client.post(
                "/api/model-discovery", json=connection(), headers={"Origin": "https://evil.test"}
            )
        ).status_code == 403
        assert (await client.post("/api/model-discovery", content="{}")).status_code == 415


@pytest.mark.parametrize("action", ["rotate", "delete", "expire"])
async def test_stale_preview_cannot_import_saved_credentials(tmp_path, monkeypatch, action):
    monkeypatch.setenv("TEST_DISCOVERY_KEY", SECRET)
    model = model_config(api_key_env="TEST_DISCOVERY_KEY")
    async with client_for(tmp_path, models=[model], handler=lambda _: catalog("found")) as (
        client,
        app,
    ):
        payload = {"base_url": model.base_url, "saved_model_id": model.id}
        preview = data(await client.post("/api/model-discovery", json=payload))
        if action == "delete":
            data(await client.delete(f"/api/model-configs/{model.id}"))
        elif action == "rotate":
            monkeypatch.setenv("TEST_DISCOVERY_KEY", "replacement")
        before = await app.state.repository.model_configurations()
        async with app.state.service.configuration_lock:
            importing = asyncio.create_task(import_models(client, preview, ["found"]))
            await asyncio.sleep(0.02)
            if action == "expire":
                monkeypatch.setattr("app.model_settings.monotonic", lambda: float("inf"))
        response = await importing
        assert response.status_code == 409
        assert response.json()["error"]["code"] == "model_discovery_expired"
        assert "found" not in app.state.service.models
        assert await app.state.repository.model_configurations() == before


async def test_discovery_preserves_environment_reference_without_copying_secret(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("TEST_DISCOVERY_KEY", SECRET)
    model = model_config(api_key_env="TEST_DISCOVERY_KEY")
    async with client_for(tmp_path, models=[model], handler=lambda _: catalog("found")) as (
        client,
        app,
    ):
        payload = {"base_url": model.base_url, "saved_model_id": model.id}
        preview = data(await client.post("/api/model-discovery", json=payload))
        assert data(await import_models(client, preview, ["found"]))["added"] == ["found"]
        rows = await app.state.repository.model_configurations()
        assert len(rows) == 1 and rows[0]["api_key"] is None
        assert SECRET not in json.dumps(rows)
        monkeypatch.setenv("TEST_DISCOVERY_KEY", "replacement")
        assert app.state.service.models["found"].credential() == "replacement"
