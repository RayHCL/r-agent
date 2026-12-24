import asyncio
import json
from contextlib import asynccontextmanager

import httpx
import pytest
from model_helpers import model_config, model_stream
from test_session_api import create_body, data, submit, wait_terminal

from app.config import Settings
from app.main import create_app
from app.session_contracts import CreateRun
from app.session_titles import clean_title


@asynccontextmanager
async def client_for(tmp_path, handler=None, *, stream=True, **settings):
    app = create_app(
        settings=Settings(
            database_path=tmp_path / "titles.sqlite3",
            workspace_root=tmp_path / "workspace",
            **settings,
        ),
        models=[
            model_config(),
            model_config(id="small", model="small-model", supports_streaming=stream),
            model_config(id="unavailable", api_key_env="R_AGENT_MISSING_TEST_KEY"),
        ],
        http_transport=httpx.MockTransport(
            handler or (lambda _: model_stream({"content": "Done"}))
        ),
    )
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            yield client, app


async def new_session(client, **values):
    return data(await client.post("/api/sessions", json=values), 201)


async def title_ready(client, sid):
    async with asyncio.timeout(3):
        while True:
            session = data(await client.get(f"/api/sessions/{sid}"))
            if session["title_status"] not in {"pending", "default"}:
                return session
            await asyncio.sleep(0.005)


@pytest.mark.parametrize("stream", [True, False])
async def test_small_model_runs_independently_and_title_survives_restart(tmp_path, stream):
    started, release = asyncio.Event(), asyncio.Event()
    title_requests = []

    async def provider(request):
        body = json.loads(request.content)
        if body["model"] != "small-model":
            return model_stream({"content": "Main answer"})
        title_requests.append(body)
        started.set()
        await release.wait()
        if stream:
            return model_stream({"content": "“Python 排序方法”"})
        return httpx.Response(
            200,
            json={
                "id": "title-response",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "“Python 排序方法”"},
                        "finish_reason": "stop",
                    }
                ],
            },
        )

    async with client_for(tmp_path, provider, stream=stream, title_model="small") as (client, app):
        session = await new_session(client)
        sid = session["id"]
        body = create_body(
            input={
                "role": "user",
                "content": [
                    {
                        "type": "text",
                        "text": "请介绍 Python 列表排序的几种方式",
                    }
                ],
            },
            tools=[],
        )
        run = data(await submit(client, sid, body=body), 202)
        await asyncio.wait_for(started.wait(), 1)
        assert (await wait_terminal(client, run["id"]))["status"] == "completed"
        pending = data(await client.get(f"/api/sessions/{sid}"))
        assert pending["title_status"] == "pending"
        assert pending["title"].startswith("请介绍 Python")
        assert data(await submit(client, sid, body=body))["id"] == run["id"]
        assert len(title_requests) == 1
        assert title_requests[0]["messages"][-1]["content"] == body["input"]["content"][0]["text"]
        assert title_requests[0]["max_completion_tokens"] == 128
        assert not title_requests[0].get("tools")
        release.set()
        named = await title_ready(client, sid)
        assert named["title"] == "Python 排序方法"
        assert named["title_status"] == "generated"
        assert named["updated_at"] == pending["updated_at"]
        messages = data(await client.get(f"/api/sessions/{sid}/messages"))["items"]
        assert len(messages) == 2
        assert all("排序方法" not in json.dumps(item, ensure_ascii=False) for item in messages)

    async with client_for(tmp_path) as (client, _):
        assert data(await client.get(f"/api/sessions/{sid}"))["title"] == "Python 排序方法"


@pytest.mark.parametrize("manual", ["我的标题", "Say hello", "新会话"])
async def test_manual_rename_wins_over_inflight_generation(tmp_path, manual):
    started, release = asyncio.Event(), asyncio.Event()

    async def provider(request):
        if json.loads(request.content)["model"] == "small-model":
            started.set()
            await release.wait()
            return model_stream({"content": "Automatic title"})
        return model_stream({"content": "Done"})

    async with client_for(tmp_path, provider, title_model="small") as (client, app):
        sid = (await new_session(client))["id"]
        data(await submit(client, sid), 202)
        await asyncio.wait_for(started.wait(), 1)
        data(await client.patch(f"/api/sessions/{sid}", json={"title": manual}))
        release.set()
        await asyncio.gather(*list(app.state.session_titles.tasks.values()))
        saved = data(await client.get(f"/api/sessions/{sid}"))
        assert (saved["title"], saved["title_status"]) == (manual, "manual")


@pytest.mark.parametrize("failure", ["timeout", "http", "empty", "length"])
async def test_title_failures_do_not_fail_chat(tmp_path, failure):
    async def provider(request):
        if json.loads(request.content)["model"] != "small-model":
            return model_stream({"content": "Main answer"})
        if failure == "timeout":
            await asyncio.Event().wait()
        if failure == "http":
            return httpx.Response(500)
        return model_stream(
            {"content": "" if failure == "empty" else "partial"},
            finish="length" if failure == "length" else "stop",
        )

    async with client_for(tmp_path, provider, title_model="small", title_timeout_seconds=0.05) as (
        client,
        _,
    ):
        sid = (await new_session(client))["id"]
        run = data(await submit(client, sid), 202)
        assert (await wait_terminal(client, run["id"]))["status"] == "completed"
        saved = await title_ready(client, sid)
        assert (saved["title"], saved["title_status"]) == ("Say hello", "fallback")


async def test_config_save_backfills_existing_sessions_and_persists(tmp_path):
    calls = []

    def provider(request):
        body = json.loads(request.content)
        calls.append(body)
        return model_stream({"content": "问候与交流" if body["model"] == "small-model" else "Done"})

    async with client_for(tmp_path, provider) as (client, app):
        assert data(await client.get("/api/title-config"))["model"] is None
        sid = (await new_session(client))["id"]
        manual = (await new_session(client, title="手动名称"))["id"]
        for target in [sid, manual]:
            run = data(await submit(client, target), 202)
            await wait_terminal(client, run["id"])
        assert len(calls) == 2
        assert (await title_ready(client, sid))["title"] == "Say hello"
        config = {"model": "small", "max_output_tokens": 80, "timeout_seconds": 3}
        assert data(await client.patch("/api/title-config", json=config)) == config
        await asyncio.gather(*list(app.state.session_titles.tasks.values()))
        assert (await title_ready(client, sid))["title"] == "问候与交流"
        assert data(await client.get(f"/api/sessions/{manual}"))["title"] == "手动名称"
        assert len(calls) == 3 and calls[-1]["max_completion_tokens"] == 80

    async with client_for(tmp_path, provider) as (client, _):
        assert data(await client.get("/api/title-config")) == config
        assert len(calls) == 3
        assert data(await client.patch("/api/title-config", json={"model": None}))["model"] is None


async def test_restart_backfills_legacy_default_titles_and_preserves_custom_names(tmp_path):
    async with client_for(tmp_path) as (client, app):
        sid = (await new_session(client))["id"]
        run = data(await submit(client, sid), 202)
        await wait_terminal(client, run["id"])
        # Simulate a database created before title metadata was introduced.
        await app.state.repository._call(
            lambda: app.state.repository._db.execute(
                "UPDATE sessions SET title='新会话' WHERE id=?", (sid,)
            )
        )
        await app.state.repository._call(
            lambda: app.state.repository._db.execute(
                "DELETE FROM session_titles WHERE session_id=?", (sid,)
            )
        )
    async with client_for(tmp_path, title_model="small") as (client, _):
        saved = await title_ready(client, sid)
        assert (saved["title"], saved["title_status"]) == ("Done", "generated")


@pytest.mark.parametrize(
    "body,status",
    [
        ({"model": "missing"}, 404),
        ({"model": "unavailable"}, 422),
        ({"model": ""}, 422),
        ({"model": "small", "max_output_tokens": 0}, 422),
        ({"model": "small", "timeout_seconds": 0}, 422),
        ({"api_key": "secret"}, 422),
    ],
)
async def test_invalid_configuration_cannot_replace_saved_settings(tmp_path, body, status):
    async with client_for(tmp_path) as (client, _):
        response = await client.patch("/api/title-config", json=body)
        assert response.status_code == status
        assert data(await client.get("/api/title-config"))["model"] is None


async def test_configuration_origin_and_content_type(tmp_path):
    async with client_for(tmp_path) as (client, _):
        response = await client.patch(
            "/api/title-config",
            json={"model": "small"},
            headers={"Origin": "https://untrusted.example"},
        )
        assert response.status_code == 403
        assert (await client.patch("/api/title-config", content="{}")).status_code == 415


async def test_executor_recovers_naming_after_submission_disconnect(tmp_path, monkeypatch):
    async with client_for(tmp_path, title_model="small") as (client, app):
        sid = (await new_session(client))["id"]
        create = app.state.repository.create_run
        committed = []

        async def disconnect(*args, **kwargs):
            result = await create(*args, **kwargs)
            committed.append(result[0])
            raise asyncio.CancelledError

        monkeypatch.setattr(app.state.repository, "create_run", disconnect)
        with pytest.raises(asyncio.CancelledError):
            await app.state.run_manager.submit(
                sid, CreateRun.model_validate(create_body()), "disconnect-key", "request", "local"
            )
        assert (await wait_terminal(client, committed[0]["id"]))["status"] == "completed"
        assert (await title_ready(client, sid))["title_status"] == "generated"


def test_title_normalization_and_unicode_boundaries():
    assert clean_title("标题：“排序方法”\n更多解释") == "排序方法"
    assert clean_title("<think>reasoning</think>\n标题") == "标题"
    assert clean_title("<think>unfinished") is None
    assert clean_title('"' + "a" * 23 + '😀after"') == "a" * 23 + "😀"
