"""File management preserves ownership, quota, history and crash recovery."""

import asyncio
import json
import threading

import httpx
import pytest
from test_attachment_runs import api as run_api
from test_attachment_runs import attachment_body
from test_attachments import api, file_url, upload
from test_session_api import (
    BlockingModelStream,
    create_body,
    data,
    error,
    session,
    submit,
    wait_terminal,
)

from app import attachments, persistence
from app.persistence import PersistenceError


def delete_url(sid, file_id):
    return f"/api/sessions/{sid}/files/{file_id}"


async def test_usage_delete_isolation_and_reclaimed_quota(tmp_path, monkeypatch):
    monkeypatch.setattr(persistence, "MAX_SESSION_FILE_BYTES", 5)
    async with api(tmp_path) as (client, app):
        sid = (await session(client))["id"]
        other_sid = (await session(client))["id"]
        file = data(await upload(client, sid), 201)
        other = data(await upload(client, other_sid), 201)
        inventory = data(await client.get(f"/api/sessions/{sid}/files"))
        assert inventory["usage"] == {
            "used_bytes": 5,
            "file_count": 1,
            "max_bytes": 5,
            "max_files": 100,
        }
        error(await upload(client, sid, b"x"), 413, "file_quota_exceeded")
        error(await client.delete(delete_url(other_sid, file["id"])), 404, "file_not_found")
        error(
            await client.delete(
                delete_url(sid, file["id"]), headers={"Origin": "https://attacker.invalid"}
            ),
            403,
            "origin_not_allowed",
        )
        with pytest.raises(PersistenceError, match="not found"):
            await app.state.attachments.delete("other-owner", sid, file["id"])
        result = data(await client.delete(delete_url(sid, file["id"])))
        assert result["items"] == [] and result["deleting_ids"] == []
        assert result["usage"]["used_bytes"] == result["usage"]["file_count"] == 0
        assert not (app.state.workspaces.path_for("local", sid) / file["path"]).exists()
        error(await client.get(file_url(sid, file["id"])), 404, "file_not_found")
        error(await client.delete(delete_url(sid, file["id"])), 404, "file_not_found")
        assert (await client.get(file_url(other_sid, other["id"]))).content == b"hello"
        data(await upload(client, sid), 201)


async def test_delete_rejects_active_and_archived_sessions(tmp_path):
    stream = BlockingModelStream()
    async with api(
        tmp_path,
        lambda _: httpx.Response(200, stream=stream, headers={"content-type": "text/event-stream"}),
    ) as (client, _):
        sid = (await session(client))["id"]
        file = data(await upload(client, sid), 201)
        url = delete_url(sid, file["id"])
        data(await client.patch(f"/api/sessions/{sid}", json={"status": "archived"}))
        error(await client.delete(url), 409, "session_archived")
        assert (await client.get(file_url(sid, file["id"]))).content == b"hello"
        data(await client.patch(f"/api/sessions/{sid}", json={"status": "active"}))
        run = data(await submit(client, sid), 202)
        await asyncio.wait_for(stream.entered.wait(), 2)
        error(await client.delete(url), 409, "session_busy")
        await client.post(f"/api/runs/{run['id']}/cancel")
        await wait_terminal(client, run["id"])
        data(await client.delete(url))


@pytest.mark.parametrize("restart", [False, True])
async def test_failed_unlink_retains_quota_blocks_runs_and_can_recover(
    tmp_path, monkeypatch, restart
):
    original = attachments._unlink_file

    def denied(*args):
        raise PermissionError("private/path/must/not/leak")

    async with api(tmp_path) as (client, app):
        sid = (await session(client))["id"]
        file = data(await upload(client, sid), 201)
        monkeypatch.setattr(attachments, "_unlink_file", denied)
        failure = await client.delete(delete_url(sid, file["id"]))
        error(failure, 503, "file_delete_failed")
        assert "private/path" not in failure.text
        inventory = data(await client.get(f"/api/sessions/{sid}/files"))
        assert inventory["deleting_ids"] == [file["id"]]
        assert inventory["usage"]["used_bytes"] == 5
        error(await client.get(file_url(sid, file["id"])), 404, "file_not_found")
        error(await submit(client, sid), 409, "session_files_pending_deletion")
        monkeypatch.setattr(attachments, "_unlink_file", original)
        if not restart:
            data(await client.delete(delete_url(sid, file["id"])))
            assert not await app.state.repository.pending_file_deletions()
    if restart:
        async with api(tmp_path) as (client, app):
            assert data(await client.get(f"/api/sessions/{sid}/files"))["items"] == []
            assert not await app.state.repository.pending_file_deletions()
            run = data(await submit(client, sid), 202)
            assert (await wait_terminal(client, run["id"]))["status"] == "completed"


async def test_recovery_after_unlink_before_database_commit(tmp_path, monkeypatch):
    async with api(tmp_path) as (client, app):
        sid = (await session(client))["id"]
        file = data(await upload(client, sid), 201)

        async def failed_commit(*args):
            raise PersistenceError("storage_unavailable", "Unavailable", 503)

        monkeypatch.setattr(app.state.repository, "finish_file_deletion", failed_commit)
        error(await client.delete(delete_url(sid, file["id"])), 503, "storage_unavailable")
        assert not (app.state.workspaces.path_for("local", sid) / file["path"]).exists()
    async with api(tmp_path) as (client, _):
        assert data(await client.get(f"/api/sessions/{sid}/files"))["items"] == []


async def test_cancelled_delete_holds_submission_lock_until_finished(tmp_path, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    original = attachments._unlink_file

    def slow_unlink(*args):
        entered.set()
        assert release.wait(5)
        original(*args)

    async with api(tmp_path) as (client, app):
        sid = (await session(client))["id"]
        file = data(await upload(client, sid), 201)
        monkeypatch.setattr(attachments, "_unlink_file", slow_unlink)
        task = asyncio.create_task(app.state.attachments.delete("local", sid, file["id"]))
        try:
            assert await asyncio.to_thread(entered.wait, 3)
            task.cancel()
            await asyncio.sleep(0)
            assert app.state.service.configuration_lock.locked()
            assert not task.done()
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not app.state.service.configuration_lock.locked()
        assert data(await client.get(f"/api/sessions/{sid}/files"))["items"] == []


@pytest.mark.parametrize("replace_directory", [False, True])
async def test_delete_never_follows_symlinks_or_deletes_siblings(tmp_path, replace_directory):
    async with api(tmp_path) as (client, app):
        sid = (await session(client))["id"]
        file = data(await upload(client, sid), 201)
        path = app.state.workspaces.path_for("local", sid) / file["path"]
        outside = tmp_path / "outside"
        outside.mkdir()
        protected = outside / file["name"]
        protected.write_text("preserve")
        path.unlink()
        if replace_directory:
            path.parent.rmdir()
            path.parent.symlink_to(outside, target_is_directory=True)
            error(await client.delete(delete_url(sid, file["id"])), 503, "file_delete_failed")
        else:
            path.symlink_to(protected)
            sibling = path.parent / "run-output.txt"
            sibling.write_text("keep run output")
            data(await client.delete(delete_url(sid, file["id"])))
            assert sibling.read_text() == "keep run output"
            assert not path.is_symlink()
        assert protected.read_text() == "preserve"


async def test_deleted_attachments_leave_history_but_no_read_capability(tmp_path):
    async with run_api(tmp_path) as (client, app, _):
        sid = (await session(client))["id"]
        file = data(await upload(client, sid), 201)
        run = data(await submit(client, sid, body=attachment_body([file["id"]])), 202)
        await wait_terminal(client, run["id"])
        history_url, events_url = f"/api/sessions/{sid}/messages", f"/api/runs/{run['id']}/events"
        before_messages = data(await client.get(history_url))
        before_events = (await client.get(events_url)).text
        assert await app.state.repository.has_message_attachments("local", sid, 100)
        data(await client.delete(delete_url(sid, file["id"])))
        assert data(await client.get(history_url)) == before_messages
        # Request IDs in SSE are persisted, not rewritten by deletion.
        assert (await client.get(events_url)).text == before_events
        assert not await app.state.repository.has_message_attachments("local", sid, 100)
        context = await app.state.repository.context("local", sid)
        catalog = json.loads(context[0]["content"][-1]["text"].split("\n")[-1])
        assert catalog[0]["available"] is False
        assert catalog[0]["read_format"] is None and catalog[0]["ocr_candidate"] is False
        current = data(await client.get(f"/api/sessions/{sid}"))
        next_run = data(
            await submit(
                client,
                sid,
                key="after-delete",
                body=create_body(
                    expected_last_message_sequence=current["last_message_sequence"], tools=[]
                ),
            ),
            202,
        )
        assert not next_run["config"]["tools"]
        assert (await wait_terminal(client, next_run["id"]))["status"] == "completed"
