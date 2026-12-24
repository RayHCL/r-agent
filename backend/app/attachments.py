"""Bounded uploads into isolated Session workspaces; binary data is never executed."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
import stat
import unicodedata
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import quote
from uuid import uuid4

from fastapi import APIRouter, Depends, Request, Response
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser
from starlette.requests import ClientDisconnect

from app.contracts import ApiResponse, ErrorResponse
from app.errors import GatewayError
from app.persistence import PersistenceError, Repository
from app.request_security import check_origin
from app.session_contracts import SessionFileRecord, SessionFiles
from app.workspaces import DIRECTORY_FLAGS, SessionWorkspaces

MAX_FILE_BYTES = 10 * 1024 * 1024
MAX_MULTIPART_BYTES = MAX_FILE_BYTES + 64 * 1024
UPLOAD_TIMEOUT_SECONDS = 60
FILE_ID = re.compile(r"file_[0-9a-f]{32}\Z")
logger = logging.getLogger(__name__)


def invalid_upload(message: str = "Upload one file using the file field.") -> GatewayError:
    return GatewayError("invalid_file_upload", message, 422)


def too_large() -> GatewayError:
    return GatewayError("file_too_large", "Each uploaded file must be at most 10 MiB.", 413)


def safe_name(value: str) -> str:
    name = unicodedata.normalize("NFC", value)
    try:
        valid_size = 0 < len(name.encode("utf-8")) <= 200
    except UnicodeError:
        valid_size = False
    if (
        not valid_size
        or not name.strip()
        or name in {".", ".."}
        or any(char in name for char in ("/", "\\", ":"))
        or any(unicodedata.category(char).startswith("C") for char in name)
    ):
        raise invalid_upload("Use a file name without directory paths or control characters.")
    return name


def readable_text(raw: bytes, name: str, content_type: str) -> bool:
    # Plain-ASCII PDFs/SVG images are still documents/images, not supported text
    # extraction. The capability flag describes current file tools honestly.
    if (
        content_type.startswith(("image/", "audio/", "video/"))
        or content_type in {"application/pdf", "application/zip", "application/gzip"}
        or Path(name).suffix.casefold()
        in {
            ".pdf",
            ".doc",
            ".docx",
            ".xls",
            ".xlsx",
            ".ppt",
            ".pptx",
            ".zip",
            ".gz",
            ".tar",
            ".png",
            ".jpg",
            ".jpeg",
            ".gif",
            ".webp",
            ".svg",
            ".mp3",
            ".mp4",
            ".wav",
        }
    ):
        return False
    if b"\x00" in raw:
        return False
    try:
        raw.decode("utf-8")
    except UnicodeError:
        return False
    return True


async def _drain(task: asyncio.Task):
    while True:
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            if task.done():
                return task.result()


class _UploadParser(MultiPartParser):
    complete = False

    def on_end(self) -> None:
        self.complete = True

    async def parse(self):
        try:
            form = await super().parse()
            if not self.complete:
                raise MultiPartException("Incomplete multipart body")
            return form
        except BaseException:
            # Includes incomplete bodies detected after parsing and cancellation;
            # release every temporary file before returning an upload error.
            for temporary in self._files_to_close_on_error:
                temporary.close()
            raise


async def read_upload(request: Request) -> tuple[str, bytes, str]:
    declared = request.headers.get("content-length")
    if declared is not None:
        try:
            length = int(declared)
            if length < 0:
                raise ValueError
        except ValueError:
            raise invalid_upload("Invalid upload length.") from None
        if length > MAX_MULTIPART_BYTES:
            raise too_large()
    body = bytearray()
    try:
        async with asyncio.timeout(UPLOAD_TIMEOUT_SECONDS):
            async for chunk in request.stream():
                if len(body) + len(chunk) > MAX_MULTIPART_BYTES:
                    raise too_large()
                body.extend(chunk)

            async def stream():
                yield bytes(body)

            try:
                form = await _UploadParser(
                    request.headers, stream(), max_files=1, max_fields=0, max_part_size=1024
                ).parse()
            except (MultiPartException, ValueError):
                raise invalid_upload() from None
            try:
                fields = form.multi_items()
                if len(fields) != 1 or fields[0][0] != "file":
                    raise invalid_upload()
                uploaded = fields[0][1]
                if not isinstance(uploaded, UploadFile) or not uploaded.filename:
                    raise invalid_upload()
                name = safe_name(uploaded.filename)
                raw = await uploaded.read(MAX_FILE_BYTES + 1)
                if len(raw) > MAX_FILE_BYTES:
                    raise too_large()
                mime = uploaded.content_type or "application/octet-stream"
                if len(mime) > 255 or not re.fullmatch(
                    r"[A-Za-z0-9!#$&^_.+-]+/[A-Za-z0-9!#$&^_.+-]+", mime
                ):
                    mime = "application/octet-stream"
                return name, raw, mime.lower()
            finally:
                closing = asyncio.create_task(form.close())
                try:
                    await asyncio.shield(closing)
                except asyncio.CancelledError:
                    await _drain(closing)
                    raise
    except TimeoutError:
        raise GatewayError(
            "file_upload_timeout", "The file upload timed out. Try again.", 408
        ) from None
    except ClientDisconnect:
        raise GatewayError(
            "file_upload_interrupted", "The file upload was interrupted.", 400
        ) from None


def _open_directory(path: Path) -> int:
    descriptor = os.open("/", DIRECTORY_FLAGS)
    try:
        for part in path.parts[1:]:
            child = os.open(part, DIRECTORY_FLAGS, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = child
        return descriptor
    except BaseException:
        os.close(descriptor)
        raise


@dataclass
class _CreatedFile:
    parent: int
    directory: int
    file_id: str
    name: str

    def finish(self, *, keep: bool):
        try:
            if not keep:
                for name in (self.name, ".upload"):
                    try:
                        os.unlink(name, dir_fd=self.directory)
                    except FileNotFoundError:
                        pass
                os.rmdir(self.file_id, dir_fd=self.parent)
        finally:
            os.close(self.directory)
            os.close(self.parent)


def _write_file(root: Path, file_id: str, name: str, raw: bytes) -> _CreatedFile:
    root_fd = _open_directory(root)
    uploads = leaf = descriptor = None
    try:
        try:
            os.mkdir("uploads", mode=0o700, dir_fd=root_fd)
            os.fsync(root_fd)
        except FileExistsError:
            pass
        uploads = os.open("uploads", DIRECTORY_FLAGS, dir_fd=root_fd)
        # Every upload owns a fresh server-generated directory. No replacement
        # operation ever targets an existing upload, even for duplicate names.
        os.mkdir(file_id, mode=0o700, dir_fd=uploads)
        leaf = os.open(file_id, DIRECTORY_FLAGS, dir_fd=uploads)
        descriptor = os.open(
            ".upload",
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o600,
            dir_fd=leaf,
        )
        remaining = memoryview(raw)
        while remaining:
            count = os.write(descriptor, remaining[: 256 * 1024])
            if count <= 0:
                raise OSError("Unable to write upload")
            remaining = remaining[count:]
        os.fsync(descriptor)
        os.close(descriptor)
        descriptor = None
        os.rename(".upload", name, src_dir_fd=leaf, dst_dir_fd=leaf)
        os.fsync(leaf)
        os.fsync(uploads)
        return _CreatedFile(uploads, leaf, file_id, name)
    except BaseException:
        if descriptor is not None:
            os.close(descriptor)
        if leaf is not None:
            _CreatedFile(uploads, leaf, file_id, name).finish(keep=False)
        elif uploads is not None:
            os.close(uploads)
        raise
    finally:
        os.close(root_fd)


def _read_file(root: Path, record: dict) -> bytes:
    file_id, name = record["id"], safe_name(record["name"])
    if not FILE_ID.fullmatch(file_id) or record["path"] != f"uploads/{file_id}/{name}":
        raise GatewayError("file_not_found", "The uploaded file was not found.", 404)
    descriptor = _open_directory(root)
    try:
        for part in ("uploads", file_id):
            child = os.open(part, DIRECTORY_FLAGS, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = child
        child = os.open(
            name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK, dir_fd=descriptor
        )
        os.close(descriptor)
        descriptor = child
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_FILE_BYTES:
            raise GatewayError("file_not_found", "The uploaded file was not found.", 404)
        chunks: list[bytes] = []
        size = 0
        while size <= MAX_FILE_BYTES:
            chunk = os.read(descriptor, min(256 * 1024, MAX_FILE_BYTES + 1 - size))
            if not chunk:
                break
            chunks.append(chunk)
            size += len(chunk)
        raw = b"".join(chunks)
        if len(raw) != record["size_bytes"] or hashlib.sha256(raw).hexdigest() != record["sha256"]:
            raise GatewayError("file_changed", "The uploaded file has changed on disk.", 409)
        return raw
    finally:
        os.close(descriptor)


def _unlink_file(root: Path, record: dict, *, temporary: bool = False) -> None:
    """Delete exactly one upload without following workspace or upload symlinks."""
    file_id, name = record["id"], safe_name(record["name"])
    if not FILE_ID.fullmatch(file_id) or record["path"] != f"uploads/{file_id}/{name}":
        raise OSError("Invalid stored upload path")
    descriptors = []
    try:
        descriptor = _open_directory(root)
        descriptors.append(descriptor)
        for part in ("uploads", file_id):
            descriptor = os.open(part, DIRECTORY_FLAGS, dir_fd=descriptor)
            descriptors.append(descriptor)
        for target in dict.fromkeys((name, ".upload") if temporary else (name,)):
            try:
                os.unlink(target, dir_fd=descriptor)
            except FileNotFoundError:
                pass  # A previous attempt may have unlinked before its DB commit.
        os.fsync(descriptor)
        # Keep unexpected run-created siblings; never recursively delete a directory.
        if not os.listdir(descriptor):
            os.rmdir(file_id, dir_fd=descriptors[-2])
            os.fsync(descriptors[-2])
    except FileNotFoundError:
        pass  # The upload or one of its parent directories is already gone.
    finally:
        for descriptor in reversed(descriptors):
            os.close(descriptor)


def _unmanaged_uploads(root: Path, known: set[str]) -> tuple[list[dict], bool]:
    """Bounded, read-only discovery; unknown files never become cleanup targets."""
    found: list[dict] = []
    scanned = 0
    root_fd = uploads = None
    incomplete = False
    try:
        root_fd = _open_directory(root)
        uploads = os.open("uploads", DIRECTORY_FLAGS, dir_fd=root_fd)
        with os.scandir(uploads) as directories:
            for directory in directories:
                scanned += 1
                if scanned > 5000 or len(found) >= 200:
                    return found, True
                if not FILE_ID.fullmatch(directory.name) or not directory.is_dir(
                    follow_symlinks=False
                ):
                    continue
                child = None
                try:
                    child = os.open(directory.name, DIRECTORY_FLAGS, dir_fd=uploads)
                    with os.scandir(child) as files:
                        for file in files:
                            scanned += 1
                            if scanned > 5000 or len(found) >= 200:
                                return found, True
                            path = f"uploads/{directory.name}/{file.name}"
                            if path in known or not file.is_file(follow_symlinks=False):
                                continue
                            safe_name(file.name)
                            info = file.stat(follow_symlinks=False)
                            found.append({"path": path, "size_bytes": info.st_size})
                except (OSError, GatewayError):
                    incomplete = True
                finally:
                    if child is not None:
                        os.close(child)
    except FileNotFoundError:
        pass
    except OSError:
        incomplete = True
    finally:
        if uploads is not None:
            os.close(uploads)
        if root_fd is not None:
            os.close(root_fd)
    return sorted(found, key=lambda entry: entry["path"]), incomplete


class AttachmentStore:
    def __init__(
        self,
        repository: Repository,
        workspaces: SessionWorkspaces,
        configuration_lock: asyncio.Lock,
    ):
        self.repository = repository
        self.workspaces = workspaces
        self.configuration_lock = configuration_lock

    async def writable_session(self, owner: str, session_id: str) -> dict:
        session = await self.repository.get_session(owner, session_id)
        if session["status"] != "active":
            raise PersistenceError("session_archived", "The session is archived.", 409)
        if session["active_run_id"] is not None:
            raise PersistenceError(
                "session_busy", "Wait for the current run before changing session files.", 409
            )
        return session

    async def upload(self, owner: str, session_id: str, name: str, raw: bytes, mime: str) -> dict:
        name = safe_name(name)
        if len(raw) > MAX_FILE_BYTES:
            raise too_large()
        record = {
            "id": f"file_{uuid4().hex}",
            "session_id": session_id,
            "name": name,
            "size_bytes": len(raw),
            "content_type": mime,
            "sha256": hashlib.sha256(raw).hexdigest(),
            "readable_text": readable_text(raw, name, mime),
            "created_at": datetime.now(UTC)
            .isoformat(timespec="milliseconds")
            .replace("+00:00", "Z"),
        }
        record["path"] = f"uploads/{record['id']}/{name}"
        async with self.configuration_lock:
            await self.writable_session(owner, session_id)
            root = self.workspaces.ensure(owner, session_id)

            async def commit():
                created = None
                await self.repository.reserve_session_file(owner, session_id, record)
                try:
                    created = await asyncio.to_thread(_write_file, root, record["id"], name, raw)
                    await self.repository.add_session_file(owner, session_id, record)
                    return record
                except Exception as exc:
                    # Cleanup itself is durable. If storage is unavailable, retain
                    # the reservation so restart can determine the committed state.
                    try:
                        await self._cleanup_upload(owner, record)
                    except (OSError, GatewayError, PersistenceError):
                        logger.warning("An incomplete upload needs recovery.")
                    if isinstance(exc, OSError):
                        raise GatewayError(
                            "file_storage_error",
                            "The file could not be saved to the session workspace.",
                            503,
                        ) from None
                    raise
                finally:
                    if created is not None:
                        # Descriptors close here; deletion is owned by the journal.
                        await asyncio.to_thread(created.finish, keep=True)

            task = asyncio.create_task(commit())
            try:
                return await asyncio.shield(task)
            except asyncio.CancelledError:
                # Repository commits are durable: finish determining the result
                # before releasing the Run submission lock or cleaning any file.
                try:
                    await _drain(task)
                except Exception:
                    pass
                raise

    async def _finish_deletion(self, owner: str, record: dict) -> None:
        try:
            await asyncio.to_thread(
                _unlink_file,
                self.workspaces.path_for(owner, record["session_id"]),
                record,
                **({"temporary": True} if record.get("_pending_upload") else {}),
            )
        except OSError:
            raise GatewayError(
                "file_delete_failed", "File deletion is incomplete. Retry from session files.", 503
            ) from None
        await self.repository.finish_file_deletion(record["id"])

    async def _cleanup_upload(self, owner: str, record: dict) -> None:
        pending = await self.repository.begin_upload_cleanup(
            owner, record["session_id"], record["id"]
        )
        if pending is not None:
            await self._finish_deletion(owner, pending)

    async def recover_uploads(self) -> None:
        for owner, record, status in await self.repository.pending_file_uploads():
            try:
                if status == "writing":
                    try:
                        await asyncio.to_thread(
                            _read_file,
                            self.workspaces.path_for(owner, record["session_id"]),
                            record,
                        )
                    except (OSError, GatewayError):
                        pass
                    else:
                        await self.repository.add_session_file(owner, record["session_id"], record)
                        continue
                await self._cleanup_upload(owner, record)
            except (GatewayError, PersistenceError):
                logger.warning("An incomplete upload needs recovery from session files.")

    async def recover_deletions(self) -> None:
        for owner, record in await self.repository.pending_file_deletions():
            try:
                await self._finish_deletion(owner, record)
            except (GatewayError, PersistenceError):
                logger.warning("An incomplete session file deletion needs retry.")

    async def delete(self, owner: str, session_id: str, file_id: str) -> None:
        async with self.configuration_lock:

            async def commit():
                record = await self.repository.begin_file_deletion(owner, session_id, file_id)
                await self._finish_deletion(owner, record)

            task = asyncio.create_task(commit())
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                try:
                    await _drain(task)
                except Exception:
                    pass
                raise

    async def inventory(self, owner: str, session_id: str) -> dict:
        async with self.configuration_lock:
            inventory = await self.repository.session_file_inventory(owner, session_id)
            known = {record["path"] for record in inventory["items"]}
            known.update(f"uploads/{file_id}/.upload" for file_id in inventory["uploading_ids"])
            unknown, incomplete = await asyncio.to_thread(
                _unmanaged_uploads, self.workspaces.path_for(owner, session_id), known
            )
            return {
                **inventory,
                "unmanaged_files": unknown,
                "unmanaged_scan_incomplete": incomplete,
            }

    async def content(self, owner: str, session_id: str, file_id: str) -> tuple[dict, bytes]:
        records = await self.repository.get_session_files(owner, session_id, [file_id])
        record = records[0]
        root = self.workspaces.path_for(owner, session_id)
        try:
            raw = await asyncio.to_thread(_read_file, root, record)
        except OSError:
            raise GatewayError("file_not_found", "The uploaded file was not found.", 404) from None
        return record, raw


async def check_request(request: Request) -> None:
    check_origin(request)
    if request.method == "POST":
        media_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if media_type != "multipart/form-data":
            raise GatewayError(
                "unsupported_media_type", "File uploads require multipart/form-data.", 415
            )


router = APIRouter(
    prefix="/api/sessions", tags=["Session files"], dependencies=[Depends(check_request)]
)
errors = {
    status: {"model": ErrorResponse} for status in (400, 403, 404, 408, 409, 413, 415, 422, 503)
}


@router.post(
    "/{session_id}/files",
    status_code=201,
    response_model=ApiResponse[SessionFileRecord],
    responses=errors,
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "multipart/form-data": {
                    "schema": {
                        "type": "object",
                        "required": ["file"],
                        "properties": {
                            "file": {"type": "string", "format": "binary"},
                        },
                    },
                }
            },
        }
    },
)
async def upload_file(session_id: str, request: Request):
    store: AttachmentStore = request.app.state.attachments
    await store.writable_session("local", session_id)
    name, raw, mime = await read_upload(request)
    value = await store.upload("local", session_id, name, raw, mime)
    return {"request_id": request.state.request_id, "data": value}


@router.get("/{session_id}/files", response_model=ApiResponse[SessionFiles], responses=errors)
async def list_files(session_id: str, request: Request):
    values = await request.app.state.attachments.inventory("local", session_id)
    return {"request_id": request.state.request_id, "data": values}


@router.delete(
    "/{session_id}/files/{file_id}", response_model=ApiResponse[SessionFiles], responses=errors
)
async def delete_file(session_id: str, file_id: str, request: Request):
    await request.app.state.attachments.delete("local", session_id, file_id)
    return await list_files(session_id, request)


@router.get(
    "/{session_id}/files/{file_id}/content",
    response_class=Response,
    responses={
        **errors,
        200: {
            "content": {
                "application/octet-stream": {
                    "schema": {
                        "type": "string",
                        "format": "binary",
                    }
                }
            }
        },
    },
)
async def download_file(session_id: str, file_id: str, request: Request):
    record, raw = await request.app.state.attachments.content("local", session_id, file_id)
    return Response(
        raw,
        media_type="application/octet-stream",
        headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{quote(record['name'], safe='')}",
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "no-store",
        },
    )
