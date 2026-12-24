"""Search, pinning and exports across pagination, owners and conversation versions."""

import json
from urllib.parse import unquote

import pytest
from test_persistence import CONFIG
from test_session_api import api, create_body, data, error, session, submit, wait_terminal

from app.persistence import PersistenceError, Repository
from app.session_library import search_snippet


async def test_pins_survive_restart_and_preserve_chronology(tmp_path, monkeypatch):
    path = tmp_path / "pins.sqlite3"
    repo = Repository(path)
    await repo.open()
    try:
        # The repository stores milliseconds. Give the chronology case distinct times.
        with monkeypatch.context() as clock:
            ticks = iter(f"2026-01-01T00:00:00.{i:03d}Z" for i in range(3))
            clock.setattr("app.persistence._now", lambda: next(ticks))
            first = await repo.create_session("local", "First")
            second = await repo.create_session("local", "Second")
            third = await repo.create_session("local", "Third")
        pinned = await repo.update_session("local", first["id"], {"pinned": True})
        assert pinned["pinned"] and pinned["updated_at"] == first["updated_at"]
        page = await repo.list_sessions("local", "active", None, 1)
        assert page["items"][0]["id"] == first["id"]
        next_page = await repo.list_sessions("local", "active", page["next_cursor"], 1)
        assert next_page["items"][0]["id"] == third["id"]
        last_page = await repo.list_sessions("local", "active", next_page["next_cursor"], 1)
        assert last_page["items"][0]["id"] == second["id"]
        assert last_page["next_cursor"] is None
        await repo.close()
        await repo.open()
        assert (await repo.get_session("local", first["id"]))["pinned"]
        await repo.update_session("local", first["id"], {"status": "archived"})
        assert (await repo.list_sessions("local", "archived", None, 10))["items"][0]["pinned"]
        await repo.update_session("local", first["id"], {"status": "active", "pinned": False})
        assert not (await repo.get_session("local", first["id"]))["pinned"]
        with pytest.raises(PersistenceError):
            await repo.update_session("other", first["id"], {"pinned": True})
    finally:
        await repo.close()


async def test_session_cursor_breaks_timestamp_ties_by_descending_id(tmp_path, monkeypatch):
    repo = Repository(tmp_path / "ties.sqlite3")
    await repo.open()
    try:
        monkeypatch.setattr("app.persistence._now", lambda: "2026-01-01T00:00:00.000Z")
        ids = iter(["ses_b", "ses_c", "ses_a"])
        monkeypatch.setattr("app.persistence._id", lambda _: next(ids))
        for title in ("First", "Second", "Third"):
            await repo.create_session("local", title)
        first = await repo.list_sessions("local", "active", None, 2)
        assert [item["id"] for item in first["items"]] == ["ses_c", "ses_b"]
        assert first["next_cursor"]
        second = await repo.list_sessions("local", "active", first["next_cursor"], 2)
        assert [item["id"] for item in second["items"]] == ["ses_a"]
        assert second["next_cursor"] is None
    finally:
        await repo.close()


async def test_search_all_history_literal_unicode_pagination_and_scope(tmp_path):
    async with api(tmp_path) as (client, app):
        old = await session(client, "无关的旧标题")
        run = data(
            await submit(
                client,
                old["id"],
                body=create_body(
                    input={
                        "role": "user",
                        "content": [
                            {"type": "text", "text": "消息正文：上海项目 100%_done Straße"}
                        ],
                    }
                ),
            ),
            202,
        )
        await wait_terminal(client, run["id"])
        for index in range(52):
            await session(client, f"日常记录 {index}")
        assert old["id"] not in {s["id"] for s in data(await client.get("/api/sessions"))["items"]}
        for query in ("上海项目", "100%_done", "STRASSE"):
            results = data(await client.get("/api/sessions/search", params={"q": query}))
            assert len(results["items"]) == 1
            hit = results["items"][0]
            assert hit["session"]["id"] == old["id"]
            assert hit["message_id"] == run["input_message_id"]
            assert "上海项目" in hit["snippet"]
        assert not data(await client.get("/api/sessions/search", params={"q": "%xyz"}))[
            "items"
        ]
        # IDs, tool metadata and credentials are not searchable conversation text.
        assert not data(await client.get("/api/sessions/search", params={"q": "context_eligible"}))[
            "items"
        ]
        await app.state.repository.create_session("other", "上海项目 私人")
        assert (
            len(data(await client.get("/api/sessions/search", params={"q": "上海项目"}))["items"])
            == 1
        )
        page = data(await client.get("/api/sessions/search", params={"q": "日常", "limit": 1}))
        next_page = data(
            await client.get(
                "/api/sessions/search",
                params={"q": "日常", "limit": 1, "cursor": page["next_cursor"]},
            )
        )
        assert page["items"][0]["session"]["id"] != next_page["items"][0]["session"]["id"]
        for params in ({"q": "不同"}, {"q": "日常", "status": "archived"}):
            error(
                await client.get(
                    "/api/sessions/search", params={**params, "cursor": page["next_cursor"]}
                ),
                422,
                "invalid_request",
            )
        await client.patch(f"/api/sessions/{old['id']}", json={"status": "archived"})
        assert not data(await client.get("/api/sessions/search", params={"q": "上海项目"}))["items"]
        assert data(
            await client.get("/api/sessions/search", params={"q": "上海项目", "status": "archived"})
        )["items"]
        for query in ("", "   ", "x" * 201):
            error(
                await client.get("/api/sessions/search", params={"q": query}),
                422,
                "invalid_request",
            )


async def test_export_versions_and_full_snapshot_without_server_credentials(tmp_path):
    async with api(tmp_path) as (client, app):
        current = await session(client, '研究/记录\n"中文')
        original = data(await submit(client, current["id"]), 202)
        await wait_terminal(client, original["id"])
        sequence = data(await client.get(f"/api/sessions/{current['id']}"))["last_message_sequence"]
        revision = data(
            await submit(
                client,
                current["id"],
                key="revision-request",
                body=create_body(
                    expected_last_message_sequence=sequence,
                    revision_of=original["id"],
                    input={"role": "user", "content": [{"type": "text", "text": "修订的问题"}]},
                ),
            ),
            202,
        )
        await wait_terminal(client, revision["id"])
        await app.state.repository._call(
            lambda: app.state.repository._db.execute(
                "UPDATE run_snapshots SET data=?",
                (json.dumps({"api_key": "test-private-snapshot-value"}),),
            )
        )
        result = await client.get(
            f"/api/sessions/{current['id']}/export", params={"format": "json"}
        )
        assert result.status_code == 200
        assert result.headers["content-type"] == "application/json"
        assert result.headers["cache-control"] == "no-store"
        assert result.headers["x-content-type-options"] == "nosniff"
        assert "中文.json" in unquote(result.headers["content-disposition"])
        snapshot = result.json()
        assert snapshot["format"] == "r-agent.conversation" and snapshot["version"] == 1
        assert len(snapshot["messages"]) == 4 and len(snapshot["runs"]) == 2
        assert snapshot["runs"][1]["revision_of"] == original["id"]
        assert "test-private-snapshot-value" not in result.text
        assert "snapshot" not in snapshot and "owner_id" not in snapshot["session"]
        markdown = await client.get(f"/api/sessions/{current['id']}/export")
        assert markdown.headers["content-type"].startswith("text/markdown")
        assert "Say hello" in markdown.text and "修订的问题" in markdown.text
        assert "编辑 / 重新生成自" in markdown.text
        assert "原文件需单独下载" in markdown.text
        foreign = await app.state.repository.create_session("other", "Other")
        error(await client.get(f"/api/sessions/{foreign['id']}/export"), 404, "session_not_found")
        error(
            await client.get(f"/api/sessions/{current['id']}/export", params={"format": "zip"}),
            422,
            "invalid_request",
        )
        for patch in ({"pinned": None}, {"pinned": "true"}):
            error(
                await client.patch(f"/api/sessions/{current['id']}", json=patch),
                422,
                "invalid_request",
            )


async def test_search_and_export_live_partial_message_without_executing(tmp_path):
    repo = Repository(tmp_path / "live.sqlite3")
    await repo.open()
    try:
        current = await repo.create_session("local", "Streaming")
        run, _ = await repo.create_run(
            "local",
            current["id"],
            "live-request",
            "fp",
            "req",
            0,
            CONFIG,
            {},
            {"role": "user", "content": [{"type": "text", "text": "User input"}]},
        )
        await repo.claim(run["id"])
        _, mid = await repo.begin_step(run["id"])
        await repo.append_delta(
            run["id"], mid, {"type": "text.delta", "index": 0, "delta": "正在输出上海内容"}
        )
        hit = (await repo.search_sessions("local", "active", "上海", None, 50))["items"][0]
        assert hit["message_id"] == mid
        snapshot = await repo.export_session("local", current["id"])
        assert snapshot["session"]["active_run_id"] == run["id"]
        assert snapshot["messages"][-1]["draft"]["text_blocks"][0]["text"] == "正在输出上海内容"
        assert (await repo.get_session("local", current["id"]))["active_run_id"] == run["id"]
    finally:
        await repo.close()


def test_search_snippet_handles_unicode_expansions():
    text = "ß" * 80 + "目标" + "后文" * 100
    assert "目标" in search_snippet(text, "目标")
    assert search_snippet(text, "目标").startswith("…")
