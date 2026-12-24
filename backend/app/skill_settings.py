"""Local Skill catalog, immutable run snapshots, and import/management API."""

from __future__ import annotations

import asyncio
from copy import deepcopy
from datetime import UTC, datetime
from typing import Literal

from fastapi import APIRouter, Depends, Request
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser

from app.contracts import ApiResponse, ContractModel, ErrorResponse, JsonValue
from app.errors import GatewayError
from app.persistence import Repository
from app.request_security import check_origin
from app.service import ModelService
from app.skill_archive import (
    MAX_INSTRUCTION_BYTES,
    MAX_SELECTED_SKILLS,
    MAX_UPLOAD_BYTES,
    invalid_skill,
    parse_upload,
    skill_too_large,
    validate_path,
)

MAX_MULTIPART_BYTES = 2 * 1024 * 1024


class SkillFileInfo(ContractModel):
    path: str
    kind: Literal["text", "binary"]
    size: int


class SkillSummary(ContractModel):
    id: str
    name: str
    description: str
    enabled: bool
    created_at: str
    updated_at: str
    files: list[SkillFileInfo]
    digest: str


class SkillDetail(SkillSummary):
    content: str
    instructions: str
    metadata: dict[str, JsonValue]


class SkillFileView(SkillFileInfo):
    content: str | None
    base64: str | None


class UpdateSkill(ContractModel):
    enabled: bool


class DeletedSkill(ContractModel):
    id: str
    deleted: Literal[True] = True


class SkillStore:
    def __init__(self, repository: Repository, service: ModelService):
        self.repository = repository
        self.service = service
        self.skills: dict[str, dict] = {}

    async def load(self) -> None:
        records = await self.repository.skill_configurations()
        self.skills = {record["id"]: deepcopy(record) for record in records}

    def get(self, skill_id: str) -> dict:
        if skill_id not in self.skills:
            raise GatewayError("skill_not_found", "The Skill does not exist.", 404)
        return deepcopy(self.skills[skill_id])

    @staticmethod
    def view(record: dict, *, detail: bool = False) -> SkillSummary | SkillDetail:
        fields = {
            key: record[key]
            for key in (
                "id",
                "name",
                "description",
                "enabled",
                "created_at",
                "updated_at",
                "digest",
            )
        }
        fields["files"] = [
            SkillFileInfo(path=path, kind=file["kind"], size=file["size"])
            for path, file in sorted(record["files"].items())
        ]
        if detail:
            fields.update({key: record[key] for key in ("content", "instructions", "metadata")})
            return SkillDetail(**fields)
        return SkillSummary(**fields)

    def list(self) -> list[SkillSummary]:
        return [self.view(record) for _, record in sorted(self.skills.items())]

    def snapshots(self, skill_ids: list[str]) -> list[dict]:
        if len(skill_ids) > MAX_SELECTED_SKILLS or len(skill_ids) != len(set(skill_ids)):
            raise invalid_skill("Select at most eight distinct Skills.")
        snapshots = []
        total = 0
        for skill_id in skill_ids:
            record = self.get(skill_id)
            if not record["enabled"]:
                raise GatewayError("skill_disabled", "A selected Skill is disabled.", 409)
            total += len(record["instructions"].encode("utf-8"))
            if total > MAX_INSTRUCTION_BYTES:
                raise skill_too_large()
            snapshots.append(
                {
                    key: record[key]
                    for key in (
                        "id",
                        "name",
                        "description",
                        "instructions",
                        "content",
                        "files",
                        "digest",
                    )
                }
            )
        return snapshots

    async def _commit(self, skill_id: str, record: dict | None) -> None:
        async def commit():
            await self.repository.save_skill_configuration(skill_id, record)
            updated = dict(self.skills)
            if record is None:
                updated.pop(skill_id, None)
            else:
                updated[skill_id] = deepcopy(record)
            self.skills = updated

        # Persistence and the live catalog are one cancellation-safe operation, with
        # configuration_lock held until both sides reflect the same committed state.
        task = asyncio.create_task(commit())
        cancelled = False
        while True:
            try:
                await asyncio.shield(task)
                break
            except asyncio.CancelledError:
                cancelled = True
                if task.done():
                    task.result()
                    break
        if cancelled:
            raise asyncio.CancelledError

    async def import_file(self, filename: str, upload: bytes, enabled: bool = False) -> SkillDetail:
        record = await asyncio.to_thread(parse_upload, filename, upload)
        async with self.service.configuration_lock:
            if record["id"] in self.skills:
                raise GatewayError("skill_exists", "A Skill with this name already exists.", 409)
            now = datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
            record.update(enabled=enabled, created_at=now, updated_at=now)
            await self._commit(record["id"], record)
            return self.view(record, detail=True)

    async def update(self, skill_id: str, body: UpdateSkill) -> SkillSummary:
        async with self.service.configuration_lock:
            record = self.get(skill_id)
            record["enabled"] = body.enabled
            record["updated_at"] = (
                datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
            )
            await self._commit(skill_id, record)
            return self.view(record)

    async def delete(self, skill_id: str) -> DeletedSkill:
        async with self.service.configuration_lock:
            self.get(skill_id)
            await self._commit(skill_id, None)
            return DeletedSkill(id=skill_id)

    def file(self, skill_id: str, path: str) -> SkillFileView:
        record = self.get(skill_id)
        validate_path(path)
        if path not in record["files"]:
            raise GatewayError("skill_file_not_found", "The Skill file does not exist.", 404)
        return SkillFileView(path=path, **record["files"][path])


async def check_skill_request(request: Request) -> None:
    check_origin(request)
    if request.method in {"POST", "PATCH"}:
        expected = "multipart/form-data" if request.method == "POST" else "application/json"
        if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != expected:
            raise GatewayError(
                "unsupported_media_type", "Unsupported Skill request content type.", 415
            )


async def read_upload(request: Request) -> tuple[str, bytes, bool]:
    # Read a bounded body before allowing Starlette's multipart spooler to run.
    # Its per-part size limit applies to fields, not uploaded files.
    declared = request.headers.get("content-length")
    if declared is not None:
        try:
            length = int(declared)
            if length < 0:
                raise ValueError
        except ValueError:
            raise invalid_skill("Invalid upload length.") from None
        if length > MAX_MULTIPART_BYTES:
            raise skill_too_large()
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > MAX_MULTIPART_BYTES:
            raise skill_too_large()
        body.extend(chunk)

    async def stream():
        yield bytes(body)

    try:
        form = await MultiPartParser(
            request.headers, stream(), max_files=1, max_fields=1, max_part_size=1024
        ).parse()
    except (MultiPartException, ValueError):
        raise invalid_skill("Upload one file and an optional enabled field.") from None
    try:
        fields = form.multi_items()
        if any(key not in {"file", "enabled"} for key, _ in fields):
            raise invalid_skill("Unexpected Skill import field.")
        if len({key for key, _ in fields}) != len(fields):
            raise invalid_skill("Duplicate Skill import field.")
        uploaded = form.get("file")
        enabled = form.get("enabled", "false")
        if not isinstance(uploaded, UploadFile) or not uploaded.filename:
            raise invalid_skill("A SKILL.md file or ZIP archive is required.")
        if enabled not in {"true", "false"}:
            raise invalid_skill("The enabled field must be true or false.")
        raw = await uploaded.read(MAX_UPLOAD_BYTES + 1)
        if len(raw) > MAX_UPLOAD_BYTES:
            raise skill_too_large()
        return uploaded.filename, raw, enabled == "true"
    finally:
        await form.close()


router = APIRouter(
    prefix="/api/skills", tags=["Skill management"], dependencies=[Depends(check_skill_request)]
)
errors = {status: {"model": ErrorResponse} for status in (403, 404, 409, 413, 415, 422, 500)}


def store(request: Request) -> SkillStore:
    return request.app.state.skills


def envelope(request: Request, value):
    return {"request_id": request.state.request_id, "data": value}


@router.get("", response_model=ApiResponse[list[SkillSummary]], responses=errors)
async def list_skills(request: Request):
    return envelope(request, store(request).list())


@router.post(
    "/import",
    status_code=201,
    response_model=ApiResponse[SkillDetail],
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
                            "enabled": {
                                "type": "string",
                                "enum": ["true", "false"],
                                "default": "false",
                            },
                        },
                    }
                }
            },
        }
    },
)
async def import_skill(request: Request):
    filename, upload, enabled = await read_upload(request)
    return envelope(request, await store(request).import_file(filename, upload, enabled))


@router.get("/{skill_id}", response_model=ApiResponse[SkillDetail], responses=errors)
async def get_skill(skill_id: str, request: Request):
    return envelope(request, store(request).view(store(request).get(skill_id), detail=True))


@router.patch("/{skill_id}", response_model=ApiResponse[SkillSummary], responses=errors)
async def update_skill(skill_id: str, body: UpdateSkill, request: Request):
    return envelope(request, await store(request).update(skill_id, body))


@router.delete("/{skill_id}", response_model=ApiResponse[DeletedSkill], responses=errors)
async def delete_skill(skill_id: str, request: Request):
    return envelope(request, await store(request).delete(skill_id))


@router.get("/{skill_id}/files", response_model=ApiResponse[SkillFileView], responses=errors)
async def get_skill_file(skill_id: str, path: str, request: Request):
    return envelope(request, store(request).file(skill_id, path))
