"""Session uploads are bounded, persistent, isolated, and safe to download."""

import asyncio
import hashlib
import io
from contextlib import asynccontextmanager
from urllib.parse import quote

import httpx
import pytest
from model_helpers import model_config, model_stream
from starlette.datastructures import Headers
from starlette.requests import Request
from test_session_api import (
    BlockingModelStream,
    create_body,
    data,
    error,
    session,
    submit,
    wait_terminal,
)

from app import attachments
from app.attachments import MAX_FILE_BYTES, MAX_MULTIPART_BYTES, read_upload, safe_name
from app.config import Settings
from app.errors import GatewayError
from app.main import create_app
from app.persistence import PersistenceError


@asynccontextmanager
async def api(tmp_path, handler=None):
    app = create_app(
        settings=Settings(
            database_path=tmp_path / "runs.sqlite3", workspace_root=tmp_path / "workspace"
        ),
        models=[model_config()],
        http_transport=httpx.MockTransport(
            handler or (lambda _: model_stream({"content": "Done"}))
        ),
    )
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            yield client, app


async def upload(client, sid, raw=b"hello", name="notes.txt", mime="text/plain", **kwargs):
    return await client.post(
        f"/api/sessions/{sid}/files", files={"file": (name, raw, mime)}, **kwargs
    )


def multipart(name="notes.txt", raw=b"hello"):
    return (
        b"--upload-boundary\r\n"
        + f'Content-Disposition: form-data; name="file"; filename="{name}"\r\n'.encode()
        + b"Content-Type: text/plain\r\n\r\n"
        + raw
        + b"\r\n--upload-boundary--\r\n"
    )


def file_url(sid, file_id):
    return f"/api/sessions/{sid}/files/{file_id}/content"


async def test_text_upload_metadata_download_and_restart_persistence(tmp_path):
    raw = "# 项目笔记\n一起完成文件上传。\n".encode()
    name = "项目笔记.md"
    async with api(tmp_path) as (client, app):
        sid = (await session(client))["id"]
        record = data(await upload(client, sid, raw, name, "text/markdown"), 201)
        assert record == {
            "id": record["id"],
            "session_id": sid,
            "name": name,
            "path": f"uploads/{record['id']}/{name}",
            "size_bytes": len(raw),
            "content_type": "text/markdown",
            "sha256": hashlib.sha256(raw).hexdigest(),
            "readable_text": True,
            "created_at": record["created_at"],
        }
        location = app.state.workspaces.path_for("local", sid) / record["path"]
        assert location.read_bytes() == raw
        assert location.stat().st_mode & 0o777 == 0o600
        assert data(await client.get(f"/api/sessions/{sid}/files"))["items"] == [record]
        result = await client.get(file_url(sid, record["id"]))
        assert result.content == raw
        assert result.headers["content-type"] == "application/octet-stream"
        assert result.headers["content-disposition"] == (
            f"attachment; filename*=UTF-8''{quote(name, safe='')}"
        )
        assert result.headers["x-content-type-options"] == "nosniff"
        assert result.headers["cache-control"] == "no-store"
    async with api(tmp_path) as (client, _):
        assert data(await client.get(f"/api/sessions/{sid}/files"))["items"] == [record]
        assert (await client.get(file_url(sid, record["id"]))).content == raw


async def test_duplicate_names_and_other_sessions_never_overwrite(tmp_path):
    async with api(tmp_path) as (client, app):
        first, second = (await session(client))["id"], (await session(client))["id"]
        one = data(await upload(client, first, b"one"), 201)
        two = data(await upload(client, first, b"two"), 201)
        other = data(await upload(client, second, b"other"), 201)
        assert len({one["path"], two["path"], other["path"]}) == 3
        assert len({one["id"], two["id"], other["id"]}) == 3
        assert (await client.get(file_url(first, one["id"]))).content == b"one"
        assert (await client.get(file_url(first, two["id"]))).content == b"two"
        assert (await client.get(file_url(second, other["id"]))).content == b"other"
        error(await client.get(file_url(second, one["id"])), 404, "file_not_found")
        error(await client.get(file_url(first, "file_" + "0" * 32)), 404, "file_not_found")
        with pytest.raises(PersistenceError) as denied:
            await app.state.repository.get_session_files("different-owner", first, [one["id"]])
        assert denied.value.code == "session_not_found"


@pytest.mark.parametrize(
    ("name", "mime", "raw", "readable"),
    [
        ("empty.txt", "text/plain", b"", True),
        ("script.html", "text/html", b"<script>alert(1)</script>", True),
        ("document.pdf", "application/pdf", b"%PDF-1.7\nplain ASCII PDF", False),
        ("document", "application/pdf", b"%PDF-1.7", False),
        ("icon.svg", "image/svg+xml", b"<svg />", False),
        ("image.png", "image/png", b"\x89PNG\r\n\x00", False),
        ("unknown.bin", "application/octet-stream", b"\xff\xfe", False),
        ("with-nul.txt", "text/plain", b"before\x00after", False),
        ("legacy.txt", "text/plain", "中文".encode("gbk"), False),
    ],
)
async def test_binary_storage_and_truthful_text_capability(tmp_path, name, mime, raw, readable):
    async with api(tmp_path) as (client, _):
        sid = (await session(client))["id"]
        record = data(await upload(client, sid, raw, name, mime), 201)
        assert record["readable_text"] is readable
        result = await client.get(file_url(sid, record["id"]))
        assert result.content == raw
        assert result.headers["content-type"] == "application/octet-stream"
        assert result.headers["content-disposition"].startswith("attachment;")


@pytest.mark.parametrize("name", ["../secret", "/secret", "x/y", "x\\y", "x:y", ".", "..", " "])
async def test_path_names_rejected_without_creating_files(tmp_path, name):
    async with api(tmp_path) as (client, app):
        sid = (await session(client))["id"]
        # httpx sanitizes some file names itself; send the raw multipart header.
        result = await client.post(
            f"/api/sessions/{sid}/files",
            content=multipart(name),
            headers={"content-type": "multipart/form-data; boundary=upload-boundary"},
        )
        error(result, 422, "invalid_file_upload")
        assert data(await client.get(f"/api/sessions/{sid}/files"))["items"] == []
        assert list(app.state.workspaces.path_for("local", sid).iterdir()) == []


@pytest.mark.parametrize("name", ["x\x00y", "x\ny", "x\ry", "x\ud800y", "x\u202ey", "x" * 201])
def test_invalid_unicode_and_control_names_rejected(name):
    with pytest.raises(GatewayError) as result:
        safe_name(name)
    assert result.value.detail.code == "invalid_file_upload"


async def test_unicode_normalization_and_invalid_mime_are_safe(tmp_path):
    async with api(tmp_path) as (client, _):
        sid = (await session(client))["id"]
        record = data(await upload(client, sid, name="cafe\u0301.txt", mime="a/" + "b" * 260), 201)
        assert record["name"] == "café.txt"
        assert record["content_type"] == "application/octet-stream"


async def test_size_limits_check_header_stream_and_individual_file(tmp_path):
    async with api(tmp_path) as (client, _):
        sid = (await session(client))["id"]
        path = f"/api/sessions/{sid}/files"
        headers = {"content-type": "multipart/form-data; boundary=upload-boundary"}
        error(
            await client.post(
                path,
                content=b"",
                headers={
                    **headers,
                    "content-length": str(MAX_MULTIPART_BYTES + 1),
                },
            ),
            413,
            "file_too_large",
        )

        async def excessive():
            yield b"x" * MAX_MULTIPART_BYTES
            yield b"x"

        error(await client.post(path, content=excessive(), headers=headers), 413, "file_too_large")
        error(await upload(client, sid, b"a" * (MAX_FILE_BYTES + 1)), 413, "file_too_large")
        exact = data(await upload(client, sid, b"a" * MAX_FILE_BYTES), 201)
        assert exact["size_bytes"] == MAX_FILE_BYTES
        assert len(data(await client.get(path))["items"]) == 1


@pytest.mark.parametrize("length", ["-1", "bad"])
async def test_invalid_content_length(tmp_path, length):
    async with api(tmp_path) as (client, _):
        sid = (await session(client))["id"]
        result = await client.post(
            f"/api/sessions/{sid}/files",
            content=multipart(),
            headers={
                "content-type": "multipart/form-data; boundary=upload-boundary",
                "content-length": length,
            },
        )
        error(result, 422, "invalid_file_upload")


@pytest.mark.parametrize(
    "files",
    [
        [("other", ("one.txt", b"one"))],
        [("file", ("one.txt", b"one")), ("file", ("two.txt", b"two"))],
        [("file", (None, "not a file"))],
        [("file", ("one.txt", b"one")), ("field", (None, "extra"))],
    ],
)
async def test_upload_must_have_exactly_one_file(tmp_path, files):
    async with api(tmp_path) as (client, _):
        sid = (await session(client))["id"]
        result = await client.post(f"/api/sessions/{sid}/files", files=files)
        error(result, 422, "invalid_file_upload")


async def test_incomplete_multipart_and_disconnect_release_temporaries(tmp_path, monkeypatch):
    async with api(tmp_path) as (client, _):
        sid = (await session(client))["id"]
        error(
            await client.post(
                f"/api/sessions/{sid}/files",
                content=multipart().split(b"\r\n--upload-boundary--")[0],
                headers={"content-type": "multipart/form-data; boundary=upload-boundary"},
            ),
            422,
            "invalid_file_upload",
        )

    async def disconnected():
        return {"type": "http.disconnect"}

    request = Request({"type": "http", "headers": []}, disconnected)
    with pytest.raises(GatewayError) as interrupted:
        await read_upload(request)
    assert interrupted.value.detail.code == "file_upload_interrupted"

    temporary = io.BytesIO()
    entered = asyncio.Event()

    async def interrupted_parse(parser):
        parser._files_to_close_on_error.append(temporary)
        entered.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(attachments.MultiPartParser, "parse", interrupted_parse)

    async def stream():
        yield b"unused"

    parser = attachments._UploadParser(Headers({"content-type": "multipart/form-data"}), stream())
    task = asyncio.create_task(parser.parse())
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert temporary.closed


async def test_upload_timeout_before_file_commit(monkeypatch):
    monkeypatch.setattr(attachments, "UPLOAD_TIMEOUT_SECONDS", 0.01)

    async def blocked_receive():
        await asyncio.Event().wait()

    request = Request({"type": "http", "headers": []}, blocked_receive)
    with pytest.raises(GatewayError) as timed_out:
        await read_upload(request)
    assert timed_out.value.status_code == 408
    assert timed_out.value.detail.code == "file_upload_timeout"


async def test_origin_content_type_and_unknown_session(tmp_path):
    async with api(tmp_path) as (client, _):
        sid = (await session(client))["id"]
        path = f"/api/sessions/{sid}/files"
        error(await client.post(path, json={"file": "hello"}), 415, "unsupported_media_type")
        error(
            await upload(client, sid, headers={"Origin": "https://attacker.invalid"}),
            403,
            "origin_not_allowed",
        )
        data(await upload(client, sid, headers={"Origin": "http://127.0.0.1:5173"}), 201)
        error(
            await client.get(path, headers={"Origin": "https://attacker.invalid"}),
            403,
            "origin_not_allowed",
        )
        error(await upload(client, "ses_absent"), 404, "session_not_found")
        error(await client.get("/api/sessions/ses_absent/files"), 404, "session_not_found")


async def test_archived_and_active_runs_reject_uploads(tmp_path):
    stream = BlockingModelStream()
    async with api(
        tmp_path,
        lambda _: httpx.Response(200, stream=stream, headers={"content-type": "text/event-stream"}),
    ) as (client, _):
        sid = (await session(client))["id"]
        data(await client.patch(f"/api/sessions/{sid}", json={"status": "archived"}))
        error(await upload(client, sid), 409, "session_archived")
        data(await client.patch(f"/api/sessions/{sid}", json={"status": "active"}))
        run = data(await submit(client, sid, body=create_body()), 202)
        await asyncio.wait_for(stream.entered.wait(), 2)
        error(await upload(client, sid), 409, "session_busy")
        await client.post(f"/api/runs/{run['id']}/cancel")
        await wait_terminal(client, run["id"])
        data(await upload(client, sid), 201)


async def test_session_becoming_archived_while_uploading_is_rechecked(tmp_path):
    async with api(tmp_path) as (client, app):
        sid = (await session(client))["id"]
        entered, release = asyncio.Event(), asyncio.Event()

        async def slow_body():
            entered.set()
            await release.wait()
            yield multipart()

        pending = asyncio.create_task(
            client.post(
                f"/api/sessions/{sid}/files",
                content=slow_body(),
                headers={"content-type": "multipart/form-data; boundary=upload-boundary"},
            )
        )
        await entered.wait()
        data(await client.patch(f"/api/sessions/{sid}", json={"status": "archived"}))
        release.set()
        error(await pending, 409, "session_archived")
        assert list(app.state.workspaces.path_for("local", sid).iterdir()) == []


async def test_upload_symlink_cannot_write_outside_workspace(tmp_path):
    async with api(tmp_path) as (client, app):
        sid = (await session(client))["id"]
        root = app.state.workspaces.ensure("local", sid)
        outside = tmp_path / "outside"
        outside.mkdir()
        (root / "uploads").symlink_to(outside, target_is_directory=True)
        error(await upload(client, sid), 503, "file_storage_error")
        assert list(outside.iterdir()) == []
        inventory = data(await client.get(f"/api/sessions/{sid}/files"))
        assert len(inventory["uploading_ids"]) == 1
        assert inventory["usage"]["used_bytes"] == 5


@pytest.mark.parametrize("level", ["uploads", "directory", "file"])
async def test_download_never_follows_replaced_symlinks(tmp_path, level):
    async with api(tmp_path) as (client, app):
        sid = (await session(client))["id"]
        record = data(await upload(client, sid), 201)
        root = app.state.workspaces.path_for("local", sid)
        location = root / record["path"]
        target = {"uploads": root / "uploads", "directory": location.parent, "file": location}[
            level
        ]
        moved = target.with_name(target.name + ".moved")
        target.rename(moved)
        target.symlink_to(moved, target_is_directory=level != "file")
        error(await client.get(file_url(sid, record["id"])), 404, "file_not_found")


async def test_download_detects_changed_file(tmp_path):
    async with api(tmp_path) as (client, app):
        sid = (await session(client))["id"]
        record = data(await upload(client, sid), 201)
        path = app.state.workspaces.path_for("local", sid) / record["path"]
        path.write_bytes(b"world")  # Same size, a different digest.
        error(await client.get(file_url(sid, record["id"])), 409, "file_changed")


async def test_failed_database_commit_removes_file(tmp_path, monkeypatch):
    async with api(tmp_path) as (client, app):
        sid = (await session(client))["id"]

        async def reject(*_):
            raise PersistenceError("file_quota_exceeded", "Quota reached.", 413)

        monkeypatch.setattr(app.state.repository, "add_session_file", reject)
        error(await upload(client, sid), 413, "file_quota_exceeded")
        root = app.state.workspaces.path_for("local", sid)
        assert not (root / "uploads").exists() or list((root / "uploads").iterdir()) == []
        assert await app.state.repository.list_session_files("local", sid) == []


@pytest.mark.parametrize("limit", ["count", "total_bytes"])
async def test_session_quota_refuses_more_uploads_and_rolls_back_disk(tmp_path, limit):
    async with api(tmp_path) as (client, app):
        sid = (await session(client))["id"]
        # Seed valid metadata to exercise the transactional quota without writing
        # 100 MiB of fixture content. Only the rejected upload touches disk here.
        count, size = (100, 0) if limit == "count" else (10, MAX_FILE_BYTES)
        for index in range(count):
            file_id = f"file_{index:032x}"
            await app.state.repository.add_session_file(
                "local",
                sid,
                {
                    "id": file_id,
                    "session_id": sid,
                    "name": "fixture.txt",
                    "path": f"uploads/{file_id}/fixture.txt",
                    "size_bytes": size,
                    "content_type": "text/plain",
                    "sha256": hashlib.sha256(b"").hexdigest(),
                    "readable_text": True,
                    "created_at": "2026-01-01T00:00:00Z",
                },
            )
        error(await upload(client, sid, b"x"), 413, "file_quota_exceeded")
        assert len(await app.state.repository.list_session_files("local", sid)) == count
        root = app.state.workspaces.path_for("local", sid)
        assert not (root / "uploads").exists() or list((root / "uploads").iterdir()) == []


async def test_run_starting_while_receiving_upload_prevents_commit(tmp_path):
    stream = BlockingModelStream()
    async with api(
        tmp_path,
        lambda _: httpx.Response(200, stream=stream, headers={"content-type": "text/event-stream"}),
    ) as (client, app):
        sid = (await session(client))["id"]
        entered, release = asyncio.Event(), asyncio.Event()

        async def slow_body():
            entered.set()
            await release.wait()
            yield multipart()

        pending = asyncio.create_task(
            client.post(
                f"/api/sessions/{sid}/files",
                content=slow_body(),
                headers={"content-type": "multipart/form-data; boundary=upload-boundary"},
            )
        )
        await entered.wait()
        run = data(await submit(client, sid), 202)
        await asyncio.wait_for(stream.entered.wait(), 2)
        release.set()
        error(await pending, 409, "session_busy")
        assert await app.state.repository.list_session_files("local", sid) == []
        assert not (app.state.workspaces.path_for("local", sid) / "uploads").exists()
        await client.post(f"/api/runs/{run['id']}/cancel")
        await wait_terminal(client, run["id"])


async def test_partial_disk_write_failure_leaves_no_orphan(tmp_path, monkeypatch):
    async with api(tmp_path) as (client, app):
        sid = (await session(client))["id"]
        original = attachments.os.write
        writes = 0

        def partial_then_error(fd, raw):
            nonlocal writes
            writes += 1
            if writes > 1:
                raise OSError("Private storage failure detail")
            return original(fd, raw[:3])

        monkeypatch.setattr(attachments.os, "write", partial_then_error)
        response = await upload(client, sid)
        error(response, 503, "file_storage_error")
        assert "Private storage" not in response.text
        assert await app.state.repository.list_session_files("local", sid) == []
        root = app.state.workspaces.path_for("local", sid)
        assert not (root / "uploads").exists() or list((root / "uploads").iterdir()) == []


async def test_cancellation_during_commit_keeps_record_and_file_consistent(tmp_path, monkeypatch):
    async with api(tmp_path) as (client, app):
        sid = (await session(client))["id"]
        entered, release = asyncio.Event(), asyncio.Event()
        original = app.state.repository.add_session_file

        async def delayed_commit(*args):
            result = await original(*args)
            entered.set()
            await release.wait()
            return result

        monkeypatch.setattr(app.state.repository, "add_session_file", delayed_commit)
        task = asyncio.create_task(
            app.state.attachments.upload(
                "local", sid, "notes.txt", b"committed content", "text/plain"
            )
        )
        await asyncio.wait_for(entered.wait(), 2)
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        assert app.state.service.configuration_lock.locked()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        records = await app.state.repository.list_session_files("local", sid)
        assert len(records) == 1
        assert (await client.get(file_url(sid, records[0]["id"]))).content == b"committed content"
        assert not app.state.service.configuration_lock.locked()


async def test_cancel_before_configuration_lock_creates_no_files(tmp_path):
    async with api(tmp_path) as (client, app):
        sid = (await session(client))["id"]
        async with app.state.service.configuration_lock:
            task = asyncio.create_task(
                app.state.attachments.upload(
                    "local", sid, "notes.txt", b"cancelled content", "text/plain"
                )
            )
            await asyncio.sleep(0)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert list(app.state.workspaces.path_for("local", sid).iterdir()) == []
        assert await app.state.repository.list_session_files("local", sid) == []
