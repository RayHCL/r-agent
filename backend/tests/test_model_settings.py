"""Browser-managed model configuration and credential boundaries."""

import asyncio
import json
import os
from contextlib import asynccontextmanager

import httpx
import pytest
from model_helpers import model_config, model_stream

from app.config import Settings
from app.main import create_app
from app.model_settings import UpdateModelConfiguration

SECRET = "local-test-secret-do-not-return"


@asynccontextmanager
async def client_for(tmp_path, *, models=None, handler=None):
    app = create_app(
        settings=Settings(database_path=tmp_path / "models.sqlite3"),
        models=models if models is not None else [],
        http_transport=httpx.MockTransport(handler or (lambda _: model_stream({"content": "OK"}))),
    )
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            yield client, app


def data(response, status=200):
    assert response.status_code == status, response.text
    assert response.headers["cache-control"] == "no-store"
    payload = response.json()
    assert payload["request_id"] == response.headers["x-request-id"]
    assert SECRET not in response.text
    return payload["data"]


def body(**changes):
    return {
        "id": "my-model",
        "model": "upstream-model",
        "protocol": "openai_chat",
        "base_url": "https://provider.test/v1/",
        "api_key": SECRET,
        **changes,
    }


async def chat(client, model="my-model"):
    return await client.post(
        "/api/chat",
        json={
            "model": model,
            "messages": [{"role": "user", "content": [{"type": "text", "text": "hello"}]}],
            "stream": True,
        },
    )


async def submit(client, model="my-model"):
    session = data(await client.post("/api/sessions", json={}), 201)
    return await client.post(
        f"/api/sessions/{session['id']}/runs",
        headers={"Idempotency-Key": "model-settings-submission"},
        json={
            "model": model,
            "input": {"role": "user", "content": [{"type": "text", "text": "hello"}]},
            "expected_last_message_sequence": 0,
            "tools": [],
        },
    )


async def test_create_is_immediately_usable_and_credentials_never_serialize(tmp_path):
    requests = []

    def provider(request):
        requests.append(request)
        return model_stream({"content": "OK"})

    async with client_for(tmp_path, handler=provider) as (client, app):
        assert data(await client.get("/api/model-configs")) == []
        result = data(await client.post("/api/model-configs", json=body()), 201)
        assert result["api_key_configured"] is True
        assert result["auth_mode"] == "api_key"
        assert result["base_url"] == "https://provider.test/v1"
        assert "api_key" not in result
        assert "api_key_env" not in result
        assert data(await client.get("/api/model-configs")) == [result]
        assert (await client.get("/api/models")).json()["data"][0]["available"] is True
        response = await chat(client)
        assert response.status_code == 200
        assert requests[0].headers["authorization"] == f"Bearer {SECRET}"
        assert str(requests[0].url) == "https://provider.test/v1/chat/completions"
        assert SECRET not in response.text
        config = app.state.service.models["my-model"]
        assert SECRET not in repr(config)
        assert SECRET not in config.model_dump_json()
        assert "api_key" not in config.model_dump()
        run = data(await submit(client), 202)
        _, snapshot = await app.state.repository.load_run(run["id"])
        assert SECRET not in json.dumps(snapshot)
        assert "api_key" not in snapshot["model_config"]
        events = await client.get(f"/api/runs/{run['id']}/events")
        assert SECRET not in events.text
        assert "agent.completed" in events.text
    assert os.stat(tmp_path / "models.sqlite3").st_mode & 0o777 == 0o600


async def test_restart_preserves_override_and_deleted_bootstrap_model_stays_deleted(tmp_path):
    base = model_config(id="my-model")
    async with client_for(tmp_path, models=[base]) as (client, _):
        before = data(await client.get("/api/model-configs"))[0]
        assert before["auth_mode"] == "none"
        saved = data(
            await client.patch(
                "/api/model-configs/my-model",
                json={"model": "changed", "auth_mode": "api_key", "api_key": SECRET},
            )
        )
        assert saved["model"] == "changed"
    async with client_for(tmp_path, models=[base]) as (client, app):
        assert data(await client.get("/api/model-configs")) == [saved]
        assert app.state.service.models["my-model"].credential() == SECRET
        assert data(await client.delete("/api/model-configs/my-model")) == {
            "id": "my-model",
            "deleted": True,
        }
        assert (await client.get("/api/models")).json()["data"] == []
    async with client_for(tmp_path, models=[base]) as (client, _):
        assert data(await client.get("/api/model-configs")) == []
        restored = data(await client.post("/api/model-configs", json=body()), 201)
        assert restored["api_key_configured"] is True


async def test_omit_replace_clear_and_no_auth_have_distinct_meaning(tmp_path, monkeypatch):
    monkeypatch.setenv("INITIAL_KEY", SECRET)
    base = model_config(id="my-model", api_key_env="INITIAL_KEY")
    headers = []

    def provider(request):
        headers.append(dict(request.headers))
        return model_stream({"content": "OK"})

    async with client_for(tmp_path, models=[base], handler=provider) as (client, app):
        data(await client.patch("/api/model-configs/my-model", json={"model": "updated"}))
        assert (await chat(client)).status_code == 200
        assert headers[-1]["authorization"] == f"Bearer {SECRET}"
        data(await client.patch("/api/model-configs/my-model", json={"api_key": "replacement"}))
        assert (await chat(client)).status_code == 200
        assert headers[-1]["authorization"] == "Bearer replacement"
        assert app.state.service.models["my-model"].api_key_env is None
        cleared = data(await client.patch("/api/model-configs/my-model", json={"api_key": None}))
        assert cleared["api_key_configured"] is False
        assert cleared["auth_mode"] == "api_key"
        assert (await client.get("/api/models")).json()["data"][0]["available"] is False
        assert (await chat(client)).status_code == 503
        no_auth = data(
            await client.patch(
                "/api/model-configs/my-model", json={"auth_mode": "none", "api_key": "discarded"}
            )
        )
        assert no_auth["api_key_configured"] is False
        assert (await chat(client)).status_code == 200
        assert "authorization" not in headers[-1]
        assert app.state.service.models["my-model"].api_key is None
        data(await client.patch("/api/model-configs/my-model", json={"auth_mode": "api_key"}))
        assert (await chat(client)).status_code == 503
    async with client_for(tmp_path, models=[base]) as (client, _):
        assert data(await client.get("/api/model-configs"))[0]["api_key_configured"] is False
        assert (await chat(client)).status_code == 503


async def test_new_model_can_be_saved_without_key_but_cannot_be_used(tmp_path):
    async with client_for(tmp_path) as (client, _):
        config = body()
        config.pop("api_key")
        assert (
            data(await client.post("/api/model-configs", json=config), 201)["api_key_configured"]
            is False
        )
        assert (await chat(client)).status_code == 503


@pytest.mark.parametrize("protocol", ["openai_chat", "openai_responses", "anthropic_messages"])
async def test_protocol_headers_and_adapter_are_hot_updated(tmp_path, protocol):
    async with client_for(tmp_path) as (client, app):
        data(await client.post("/api/model-configs", json=body(protocol=protocol)), 201)
        config = app.state.service.models["my-model"]
        headers = app.state.service.transport.headers(config)
        if protocol == "anthropic_messages":
            assert headers["x-api-key"] == SECRET
            assert "authorization" not in headers
        else:
            assert headers["authorization"] == f"Bearer {SECRET}"


@pytest.mark.parametrize(
    "patch",
    [
        {"api_key": ""},
        {"api_key": "\r\nsecret"},
        {"api_key": 12},
        {"id": "renamed"},
        {"base_url": "https://user:secret@provider.test/v1"},
        {"base_url": "https://provider.test/v1?key=secret"},
        {"base_url": "https://provider.test:99999/v1"},
        {"base_url": "https://provider.test:0/v1"},
        {"base_url": "https://@provider.test/v1"},
        {"base_url": "https://provider.test\\path/v1"},
        {"base_url": "https://bad host.test/v1"},
        {"base_url": "file:///tmp/model"},
        {"protocol": "unknown"},
        {"supports_tools": "yes"},
        {"supports_tools": None},
        {"model": " "},
        {"supported_options": []},
        {"supported_options": ["max_output_tokens", "max_output_tokens"]},
    ],
)
async def test_invalid_settings_do_not_change_catalog_or_echo_input(tmp_path, patch):
    async with client_for(tmp_path) as (client, _):
        before = data(await client.post("/api/model-configs", json=body()), 201)
        response = await client.patch("/api/model-configs/my-model", json=patch)
        assert response.status_code == 422
        assert "secret" not in response.text.lower()
        assert "input" not in response.json()["error"]
        assert data(await client.get("/api/model-configs")) == [before]


async def test_duplicate_and_unknown_model_errors(tmp_path):
    async with client_for(tmp_path) as (client, _):
        data(await client.post("/api/model-configs", json=body()), 201)
        assert (await client.post("/api/model-configs", json=body())).status_code == 409
        assert (
            await client.patch("/api/model-configs/missing", json={"model": "x"})
        ).status_code == 404
        assert (await client.delete("/api/model-configs/missing")).status_code == 404


@pytest.mark.parametrize("origin", ["https://evil.test", "null", "http://127.0.0.1:9999"])
async def test_foreign_origin_mutations_are_rejected(tmp_path, origin):
    async with client_for(tmp_path) as (client, _):
        data(await client.post("/api/model-configs", json=body()), 201)
        for method, kwargs in [
            ("post", {"json": body(id="other")}),
            ("patch", {"json": {"model": "changed"}}),
            ("delete", {}),
        ]:
            path = "/api/model-configs" + ("" if method == "post" else "/my-model")
            response = await getattr(client, method)(path, headers={"Origin": origin}, **kwargs)
            assert response.status_code == 403
            assert response.json()["error"]["code"] == "origin_not_allowed"


@pytest.mark.parametrize(
    "origin", ["http://test", "http://localhost:5173", "http://127.0.0.1:5173"]
)
async def test_same_origin_and_configured_frontend_can_save(tmp_path, origin):
    async with client_for(tmp_path) as (client, _):
        data(await client.post("/api/model-configs", json=body(), headers={"Origin": origin}), 201)


async def test_form_requests_are_not_a_configuration_write_channel(tmp_path):
    async with client_for(tmp_path) as (client, _):
        response = await client.post(
            "/api/model-configs",
            content=json.dumps(body()),
            headers={
                "Content-Type": "text/plain",
                "Origin": "http://test",
            },
        )
        assert response.status_code == 415
        assert data(await client.get("/api/model-configs")) == []


class BlockingStream(httpx.AsyncByteStream):
    def __init__(self):
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def __aiter__(self):
        self.started.set()
        await self.release.wait()
        response = model_stream({"content": "OK"})
        yield response.content


async def test_active_run_blocks_update_delete_but_not_unrelated_model(tmp_path):
    stream = BlockingStream()
    async with client_for(
        tmp_path,
        handler=lambda _: httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=stream,
        ),
    ) as (client, _):
        data(await client.post("/api/model-configs", json=body()), 201)
        run = data(await submit(client), 202)
        await asyncio.wait_for(stream.started.wait(), 2)
        for response in [
            await client.patch("/api/model-configs/my-model", json={"api_key": "new-secret"}),
            await client.delete("/api/model-configs/my-model"),
        ]:
            assert response.status_code == 409
            assert response.json()["error"]["code"] == "model_in_use"
        data(await client.post("/api/model-configs", json=body(id="other-model")), 201)
        stream.release.set()
        assert "agent.completed" in (await client.get(f"/api/runs/{run['id']}/events")).text
        data(await client.patch("/api/model-configs/my-model", json={"model": "after-finish"}))


async def test_submit_and_configuration_save_have_a_shared_race_boundary(tmp_path, monkeypatch):
    stream = BlockingStream()
    async with client_for(
        tmp_path,
        handler=lambda _: httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=stream,
        ),
    ) as (client, app):
        data(await client.post("/api/model-configs", json=body()), 201)
        entered = asyncio.Event()
        release = asyncio.Event()
        original = app.state.repository.create_run

        async def pause_creation(*args, **kwargs):
            entered.set()
            await release.wait()
            return await original(*args, **kwargs)

        monkeypatch.setattr(app.state.repository, "create_run", pause_creation)
        creating = asyncio.create_task(submit(client))
        await asyncio.wait_for(entered.wait(), 2)
        updating = asyncio.create_task(
            client.patch(
                "/api/model-configs/my-model",
                json={"base_url": "https://changed.test/v1", "api_key": "replacement"},
            )
        )
        await asyncio.sleep(0.01)
        assert not updating.done()
        release.set()
        data(await creating, 202)
        assert (await updating).status_code == 409
        stream.release.set()


async def test_cancelled_save_still_keeps_durable_and_live_config_consistent(tmp_path, monkeypatch):
    async with client_for(tmp_path) as (client, app):
        data(await client.post("/api/model-configs", json=body()), 201)
        committed = asyncio.Event()
        release = asyncio.Event()
        original = app.state.repository.save_model_configuration

        async def save_then_wait(*args, **kwargs):
            await original(*args, **kwargs)
            committed.set()
            await release.wait()

        monkeypatch.setattr(app.state.repository, "save_model_configuration", save_then_wait)
        task = asyncio.create_task(
            app.state.model_configurations.update(
                "my-model", UpdateModelConfiguration(model="committed-change")
            )
        )
        await asyncio.wait_for(committed.wait(), 2)
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert app.state.service.models["my-model"].model == "committed-change"
    async with client_for(tmp_path) as (client, _):
        assert data(await client.get("/api/model-configs"))[0]["model"] == "committed-change"


async def test_prepared_request_retains_credential_when_settings_are_replaced(tmp_path):
    from app.contracts import ChatRequest

    async with client_for(tmp_path) as (client, app):
        data(await client.post("/api/model-configs", json=body()), 201)
        request = ChatRequest.model_validate(
            {
                "model": "my-model",
                "messages": [{"role": "user", "content": [{"type": "text", "text": "hello"}]}],
            }
        )
        adapter = app.state.service.prepare(request)
        data(await client.patch("/api/model-configs/my-model", json={"api_key": "rotated"}))
        assert (
            app.state.service.transport.headers(adapter.config)["authorization"]
            == f"Bearer {SECRET}"
        )
        current = app.state.service.prepare(request)
        assert (
            app.state.service.transport.headers(current.config)["authorization"] == "Bearer rotated"
        )


async def test_queued_run_also_blocks_model_changes(tmp_path):
    stream = BlockingStream()
    async with client_for(
        tmp_path,
        handler=lambda _: httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=stream,
        ),
    ) as (client, app):
        app.state.run_manager.max_concurrent_runs = 1
        data(await client.post("/api/model-configs", json=body()), 201)
        data(await client.post("/api/model-configs", json=body(id="waiting-model")), 201)
        data(await submit(client), 202)
        await asyncio.wait_for(stream.started.wait(), 2)
        queued = data(await submit(client, model="waiting-model"), 202)
        assert data(await client.get(f"/api/runs/{queued['id']}"))["status"] == "queued"
        response = await client.patch("/api/model-configs/waiting-model", json={"api_key": None})
        assert response.status_code == 409
        assert response.json()["error"]["code"] == "model_in_use"
        stream.release.set()
        assert "agent.completed" in (await client.get(f"/api/runs/{queued['id']}/events")).text


async def test_cancelling_run_blocks_configuration_until_cleanup_finishes(tmp_path):
    class CleanupStream(BlockingStream):
        async def __aiter__(self):
            self.started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                await self.release.wait()
                raise
            yield b""  # This is an async stream even though it never completes normally.

    stream = CleanupStream()
    async with client_for(
        tmp_path,
        handler=lambda _: httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=stream,
        ),
    ) as (client, _):
        data(await client.post("/api/model-configs", json=body()), 201)
        run = data(await submit(client), 202)
        await asyncio.wait_for(stream.started.wait(), 2)
        try:
            cancelled = data(await client.post(f"/api/runs/{run['id']}/cancel"), 202)
            assert cancelled["status"] == "cancelling"
            response = await client.delete("/api/model-configs/my-model")
            assert response.status_code == 409
            assert response.json()["error"]["code"] == "model_in_use"
        finally:
            stream.release.set()
        assert "agent.cancelled" in (await client.get(f"/api/runs/{run['id']}/events")).text


@pytest.mark.parametrize("source", ["database", "env", "unset"])
@pytest.mark.parametrize(
    "change", [{"base_url": "https://changed.test/v1"}, {"protocol": "openai_responses"}]
)
async def test_patch_rejects_moving_saved_credentials(tmp_path, monkeypatch, source, change):
    monkeypatch.delenv("INITIAL_KEY", raising=False)
    if source == "env":
        monkeypatch.setenv("INITIAL_KEY", SECRET)
    models = (
        [] if source == "database" else [model_config(id="my-model", api_key_env="INITIAL_KEY")]
    )
    async with client_for(tmp_path, models=models) as (client, app):
        if not models:
            data(await client.post("/api/model-configs", json=body()), 201)
        old = app.state.service.models["my-model"]
        before = await app.state.repository.model_configurations()
        url = "/api/model-configs/my-model"
        response = await client.patch(url, json=change)
        assert response.status_code == 422
        assert SECRET not in response.text
        assert app.state.service.models["my-model"] is old
        assert await app.state.repository.model_configurations() == before
        updated = data(await client.patch(url, json=change | {"api_key": None}))
        assert not updated["api_key_configured"]
        assert app.state.service.models["my-model"].api_key_env is None
        data(
            await client.patch(url, json={"api_key": "replacement", "base_url": "https://new.test"})
        )
        assert app.state.service.models["my-model"].credential() == "replacement"


async def test_env_model_keeps_its_configuration_snapshot_without_secret(tmp_path, monkeypatch):
    monkeypatch.setenv("INITIAL_KEY", SECRET)
    model = model_config(id="my-model", api_key_env="INITIAL_KEY")
    async with client_for(tmp_path, models=[model]) as (client, app):
        run = data(await submit(client), 202)
        events = await client.get(f"/api/runs/{run['id']}/events")
        assert "agent.completed" in events.text
        _, snapshot = await app.state.repository.load_run(run["id"])
        assert snapshot["model_config"]["api_key_env"] == "INITIAL_KEY"
        assert SECRET not in events.text and SECRET not in json.dumps(snapshot)
