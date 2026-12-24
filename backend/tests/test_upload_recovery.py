"""Kill the uploader at real persistence boundaries; recovery must be repeatable."""

import asyncio
import hashlib
import subprocess
import sys
from uuid import uuid4

import pytest
from test_attachments import api, file_url, upload
from test_session_api import data, error, session, submit, wait_terminal

from app import attachments


def record(sid, raw=b"hello"):
    fid = f"file_{uuid4().hex}"
    return dict(
        id=fid,
        session_id=sid,
        name="notes.txt",
        path=f"uploads/{fid}/notes.txt",
        size_bytes=len(raw),
        content_type="text/plain",
        sha256=hashlib.sha256(raw).hexdigest(),
        readable_text=True,
        created_at="2026-10-29T00:00:00Z",
    )


CRASH = """
import asyncio, json, os, sys
from pathlib import Path
from app.config import Settings
from app.main import create_app
from app import attachments
async def main():
    root, phase = Path(sys.argv[1]).resolve(), sys.argv[2]
    settings=Settings(database_path=root/'runs.sqlite3', workspace_root=root/'workspace')
    app=create_app(settings=settings, models=[])
    async with app.router.lifespan_context(app):
        session=await app.state.repository.create_session('local','crash')
        (root/'session-id').write_text(session['id'])
        if phase == 'reserved':
            attachments._write_file=lambda *args: os._exit(91)
        elif phase == 'partial':
            write=attachments.os.write
            def interrupted(fd, raw):
                write(fd, raw[:2]); os._exit(91)
            attachments.os.write=interrupted
        else:
            original=app.state.repository.add_session_file
            async def interrupted(*args):
                if phase == 'published': await original(*args)
                os._exit(91)
            app.state.repository.add_session_file=interrupted
        await app.state.attachments.upload('local',session['id'],'notes.txt',b'hello','text/plain')
asyncio.run(main())
"""


@pytest.mark.parametrize("phase", ["reserved", "partial", "landed", "published"])
async def test_process_exit_recovers_upload_without_untracked_bytes(tmp_path, phase):
    result = await asyncio.to_thread(
        subprocess.run,
        [sys.executable, "-c", CRASH, str(tmp_path), phase],
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert result.returncode == 91, result.stderr
    sid = (tmp_path / "session-id").read_text()
    for _ in range(2):
        async with api(tmp_path) as (client, app):
            inventory = data(await client.get(f"/api/sessions/{sid}/files"))
            complete = phase in {"landed", "published"}
            assert inventory["usage"]["used_bytes"] == (5 if complete else 0)
            assert len(inventory["items"]) == (1 if complete else 0)
            assert inventory["uploading_ids"] == inventory["deleting_ids"] == []
            assert inventory["unmanaged_files"] == []
            assert not await app.state.repository.pending_file_uploads()
            root = app.state.workspaces.path_for("local", sid)
            assert sum(p.stat().st_size for p in root.rglob("*") if p.is_file()) == (
                5 if complete else 0
            )
            if complete:
                assert (
                    await client.get(file_url(sid, inventory["items"][0]["id"]))
                ).content == b"hello"


async def test_pending_upload_reserves_quota_blocks_access_and_cleanup_can_retry(
    tmp_path, monkeypatch
):
    from app import persistence

    monkeypatch.setattr(persistence, "MAX_SESSION_FILE_BYTES", 5)
    async with api(tmp_path) as (client, app):
        sid = (await session(client))["id"]
        value = record(sid)
        await app.state.repository.reserve_session_file("local", sid, value)
        root = app.state.workspaces.path_for("local", sid)
        created = attachments._write_file(root, value["id"], value["name"], b"wrong")
        created.finish(keep=True)
        error(await submit(client, sid), 409, "session_files_pending_upload")
        error(await upload(client, sid), 413, "file_quota_exceeded")
        error(await client.get(file_url(sid, value["id"])), 404, "file_not_found")
        original = attachments._unlink_file

        def denied(*args, **kwargs):
            raise PermissionError("private path")

        monkeypatch.setattr(attachments, "_unlink_file", denied)
        await app.state.attachments.recover_uploads()
        inventory = data(await client.get(f"/api/sessions/{sid}/files"))
        assert inventory["uploading_ids"] == inventory["deleting_ids"] == [value["id"]]
        assert inventory["usage"]["used_bytes"] == 5
        assert await app.state.repository.has_message_attachments("local", sid, 100) is False
        monkeypatch.setattr(attachments, "_unlink_file", original)
        data(await client.delete(f"/api/sessions/{sid}/files/{value['id']}"))
        assert not (root / value["path"]).exists()
        assert not await app.state.repository.pending_file_uploads()
        run = data(await submit(client, sid), 202)
        assert (await wait_terminal(client, run["id"]))["status"] == "completed"


async def test_recovery_keeps_reserved_cleanup_inside_its_directory(tmp_path):
    async with api(tmp_path) as (client, app):
        sid = (await session(client))["id"]
        value = record(sid)
        await app.state.repository.reserve_session_file("local", sid, value)
        root = app.state.workspaces.path_for("local", sid)
        (root / "uploads").mkdir()
        external = tmp_path / "outside"
        external.mkdir()
        (external / "notes.txt").write_text("keep")
        (root / "uploads" / value["id"]).symlink_to(external, target_is_directory=True)
        await app.state.attachments.recover_uploads()
        assert (external / "notes.txt").read_text() == "keep"
        inventory = data(await client.get(f"/api/sessions/{sid}/files"))
        assert inventory["uploading_ids"] == [value["id"]]
        assert inventory["usage"]["used_bytes"] == 5


async def test_legacy_unknown_files_reported_without_automatic_deletion(tmp_path):
    async with api(tmp_path) as (client, app):
        sid = (await session(client))["id"]
        value = record(sid)
        root = app.state.workspaces.path_for("local", sid)
        created = attachments._write_file(root, value["id"], value["name"], b"legacy")
        created.finish(keep=True)
        (root / "manual.txt").write_text("manual workspace data")
    async with api(tmp_path) as (client, app):
        inventory = data(await client.get(f"/api/sessions/{sid}/files"))
        assert inventory["unmanaged_files"] == [{"path": value["path"], "size_bytes": 6}]
        assert inventory["unmanaged_scan_incomplete"] is False
        assert (root / value["path"]).read_bytes() == b"legacy"
        assert (root / "manual.txt").read_text() == "manual workspace data"
        assert not await app.state.repository.pending_file_uploads()


async def test_failure_after_publish_never_removes_confirmed_file(tmp_path, monkeypatch):
    async with api(tmp_path) as (client, app):
        sid = (await session(client))["id"]
        original = app.state.repository.add_session_file

        async def commit_then_fail(*args):
            await original(*args)
            raise OSError("lost acknowledgement")

        monkeypatch.setattr(app.state.repository, "add_session_file", commit_then_fail)
        error(await upload(client, sid), 503, "file_storage_error")
        inventory = data(await client.get(f"/api/sessions/{sid}/files"))
        assert inventory["uploading_ids"] == []
        assert len(inventory["items"]) == 1
        assert (await client.get(file_url(sid, inventory["items"][0]["id"]))).content == b"hello"
