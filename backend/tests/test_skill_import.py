"""Skill import limits, safe parsing, durable management and snapshot isolation."""

import asyncio
import base64
import io
import stat
import warnings
import zipfile
from copy import deepcopy
from types import SimpleNamespace

import pytest
from test_session_api import api, data, error

from app.errors import GatewayError
from app.skill_archive import (
    MAX_FILE_BYTES,
    MAX_SKILL_BYTES,
    MAX_UPLOAD_BYTES,
    parse_upload,
)
from app.skill_settings import SkillStore, UpdateSkill


def document(name="example-skill", body="Follow these instructions.", extra=""):
    return f"---\nname: {name}\ndescription: A useful test Skill.\n{extra}---\n{body}".encode()


def archive(files, *, compression=zipfile.ZIP_DEFLATED):
    buffer = io.BytesIO()
    with warnings.catch_warnings(), zipfile.ZipFile(buffer, "w", compression=compression) as bundle:
        warnings.simplefilter("ignore", UserWarning)
        for path, content in files:
            bundle.writestr(path, content)
    return buffer.getvalue()


async def upload(client, *, raw=None, filename="SKILL.md", enabled=None):
    return await client.post(
        "/api/skills/import",
        files={
            "file": (filename, raw if raw is not None else document(), "application/octet-stream")
        },
        data={"enabled": enabled} if enabled is not None else {},
    )


def test_standard_skill_metadata_and_original_document_are_preserved():
    raw = document(
        body="请先读 references/guide.md。\n\nThen act.",
        extra=(
            "license: MIT\ncompatibility: Python 3\nallowed-tools: echo\n"
            "metadata:\n  author: Example\n  version: '1.2'\n"
            "custom-field:\n  flags: [true, null, 3]\n"
        ),
    )
    parsed = parse_upload("SKILL.md", raw)
    assert parsed["id"] == "example-skill"
    assert parsed["content"] == raw.decode()
    assert parsed["instructions"] == "请先读 references/guide.md。\n\nThen act."
    assert parsed["metadata"]["metadata"] == {"author": "Example", "version": "1.2"}
    assert parsed["metadata"]["custom-field"] == {"flags": [True, None, 3]}
    assert parsed["files"]["SKILL.md"]["size"] == len(raw)
    assert len(parsed["digest"]) == 64


def test_markdown_indentation_and_hard_breaks_are_preserved():
    body = "\n    indented code\n\nline with hard break  \n"
    parsed = parse_upload("SKILL.md", document(body=body))
    assert parsed["instructions"] == body.strip("\n")


@pytest.mark.parametrize("prefix", ["", "example-skill/"])
def test_zip_preserves_text_and_binary_resources_without_running_scripts(prefix, tmp_path):
    marker = tmp_path / "must-not-exist"
    script = f"from pathlib import Path\nPath({str(marker)!r}).touch()\n".encode()
    binary = b"\x00\xff\x01PNG"
    parsed = parse_upload(
        "example.zip",
        archive(
            [
                (f"{prefix}SKILL.md", document()),
                (f"{prefix}references/guide.md", "参考资料".encode()),
                (f"{prefix}scripts/run.py", script),
                (f"{prefix}assets/image.png", binary),
            ]
        ),
    )
    assert set(parsed["files"]) == {
        "SKILL.md",
        "references/guide.md",
        "scripts/run.py",
        "assets/image.png",
    }
    assert parsed["files"]["references/guide.md"]["content"] == "参考资料"
    assert parsed["files"]["scripts/run.py"]["content"] == script.decode()
    assert parsed["files"]["assets/image.png"] == {
        "kind": "binary",
        "content": None,
        "base64": base64.b64encode(binary).decode(),
        "size": len(binary),
    }
    assert not marker.exists()


def test_digest_covers_resource_content_and_is_independent_of_zip_order_or_root():
    files = [("SKILL.md", document()), ("references/a.md", b"version one")]
    first = parse_upload("one.zip", archive(files))
    reordered = parse_upload("two.zip", archive(list(reversed(files))))
    rooted = parse_upload("three.zip", archive([(f"example-skill/{p}", c) for p, c in files]))
    changed = parse_upload("four.zip", archive([files[0], (files[1][0], b"version two")]))
    assert first["digest"] == reordered["digest"] == rooted["digest"]
    assert first["digest"] != changed["digest"]


@pytest.mark.parametrize(
    "name", ["", "UPPER", "two words", "two--hyphens", "-start", "end-", "a" * 65, "中文", "a_b"]
)
def test_invalid_names_are_rejected(name):
    with pytest.raises(GatewayError) as failure:
        parse_upload("SKILL.md", document(name=name))
    assert failure.value.detail.code == "invalid_skill"


@pytest.mark.parametrize(
    "raw",
    [
        b"No frontmatter",
        b"---\nname: skill\n",
        b"---\nname: skill\n---\nDescription missing",
        b"---\nname: skill\ndescription: ''\n---\n",
        b"---\nname: skill\ndescription: [wrong]\n---\n",
        b"---\nname: skill\ndescription: 42\n---\n",
        b"---\nname: skill\ndescription: x\nname: other\n---\n",
        b"---\nname: skill\ndescription: x\nextra: {a: 1, a: 2}\n---\n",
        b"---\nname: skill\ndescription: x\nextra: {42: value}\n---\n",
        b"---\nname: skill\ndescription: x\nextra: &x value\ncopy: *x\n---\n",
        b"---\nname: skill\ndescription: x\nextra: !custom value\n---\n",
        b"---\nname: skill\ndescription: x\nextra: !!python/object:os.system []\n---\n",
        b"---\nname: skill\ndescription: x\nextra: 2020-01-01\n---\n",
        b"---\nname: skill\ndescription: x\nextra: .nan\n---\n",
        b"---\nname: skill\ndescription: x\nextra: .inf\n---\n",
        b"---\nname: skill\ndescription: x\nmetadata: {version: 3}\n---\n",
        b"---\nname: skill\ndescription: x\ncompatibility: ''\n---\n",
        b"---\nname: skill\ndescription: x\nallowed-tools: [shell]\n---\n",
        b"---\nname: skill\ndescription: x\nlicense: 12\n---\n",
        b"---\nname: skill\ndescription: x\n---\n\xff",
        b"---\nname: skill\ndescription: x\n---\n\x00",
        b'---\nname: skill\ndescription: "\\uD800"\n---\nbody',
    ],
)
def test_malformed_or_unsafe_yaml_is_rejected(raw):
    with pytest.raises(GatewayError) as failure:
        parse_upload("SKILL.md", raw)
    assert failure.value.detail.code == "invalid_skill"
    assert failure.value.status_code == 422


@pytest.mark.parametrize(
    "extra",
    ["nest: " + "[" * 50 + "1" + "]" * 50 + "\n", "nodes: [" + ",".join(["0"] * 5000) + "]\n"],
)
def test_yaml_complexity_limits(extra):
    with pytest.raises(GatewayError) as failure:
        parse_upload("SKILL.md", document(extra=extra))
    assert failure.value.detail.code == "invalid_skill"


@pytest.mark.parametrize("kind", ["description", "compatibility"])
def test_frontmatter_field_length_limits(kind):
    raw = document(extra=f"{kind}: {'x' * (1025 if kind == 'description' else 501)}\n")
    with pytest.raises(GatewayError):
        parse_upload("SKILL.md", raw)


@pytest.mark.parametrize(
    "path",
    [
        "../outside.md",
        "/absolute.md",
        "C:/drive.md",
        "C:drive.md",
        "dir\\file.md",
        "./file.md",
        "dir/../file.md",
        "dir//file.md",
        "dir/./file.md",
        "a\x00bad.md",
        "a\nname.md",
        "dir/cafe\u0301.md",
        "dir/" * 17 + "file.md",
    ],
)
def test_unsafe_archive_paths_are_rejected(path):
    # A local ZIP header containing NUL is built separately because ZipInfo truncates on write.
    if "\x00" in path:
        raw = archive([("SKILL.md", document()), ("a_bad.md", b"content")])
        raw = raw.replace(b"a_bad.md", b"a\x00bad.md")
    else:
        raw = archive([("SKILL.md", document()), (path, b"content")])
    with pytest.raises(GatewayError) as failure:
        parse_upload("skill.zip", raw)
    assert failure.value.detail.code == "invalid_skill"


@pytest.mark.parametrize(
    "paths",
    [
        ["same.md", "same.md"],
        ["Guide.md", "guide.md"],
        ["K.md", "\u212a.md"],
        ["dir", "dir/file.md"],
        ["dir/file.md", "dir"],
    ],
)
def test_duplicate_ambiguous_and_conflicting_paths_are_rejected(paths):
    raw = archive([("SKILL.md", document()), *[(p, b"content") for p in paths]])
    with pytest.raises(GatewayError) as failure:
        parse_upload("skill.zip", raw)
    assert failure.value.detail.code == "invalid_skill"


@pytest.mark.parametrize("mode", [stat.S_IFLNK, stat.S_IFIFO, stat.S_IFCHR, stat.S_IFSOCK])
def test_links_and_non_regular_archive_entries_are_rejected(mode):
    entry = zipfile.ZipInfo("references/link")
    entry.create_system = 3
    entry.external_attr = (mode | 0o777) << 16
    raw = archive([("SKILL.md", document()), (entry, b"../../outside")])
    with pytest.raises(GatewayError) as failure:
        parse_upload("skill.zip", raw)
    assert failure.value.detail.code == "invalid_skill"


@pytest.mark.parametrize("tag,length", [(0x000D, 12), (0x756E, 14)])
def test_unix_extra_link_targets_are_rejected(tag, length):
    entry = zipfile.ZipInfo("link")
    payload = b"\x00" * length + b"outside"
    entry.extra = tag.to_bytes(2, "little") + len(payload).to_bytes(2, "little") + payload
    with pytest.raises(GatewayError):
        parse_upload("skill.zip", archive([("SKILL.md", document()), (entry, b"")]))


@pytest.mark.parametrize(
    "files",
    [
        [("README.md", b"missing")],
        [("wrong-name/SKILL.md", document())],
        [("example-skill/SKILL.md", document()), ("other/resource.md", b"outside")],
        [("example-skill/SKILL.md", document()), ("other/", b"")],
        [("SKILL.md", document()), ("nested/SKILL.md", document("other"))],
        [("SKILL.MD", document())],
        [],
    ],
)
def test_archive_must_contain_one_skill_and_match_its_root_name(files):
    with pytest.raises(GatewayError) as failure:
        parse_upload("skill.zip", archive(files))
    assert failure.value.detail.code == "invalid_skill"


@pytest.mark.parametrize("filename", ["README.md", "skill.md", "file.tar.gz", "dir/file.zip"])
def test_unsupported_upload_format(filename):
    with pytest.raises(GatewayError):
        parse_upload(filename, document())


@pytest.mark.parametrize("raw", [b"not zip", b"PK\x03\x04", b""])
def test_invalid_zip_is_sanitized(raw):
    with pytest.raises(GatewayError) as failure:
        parse_upload("skill.zip", raw)
    assert failure.value.detail.code == "invalid_skill"


def test_invalid_deflate_data_is_sanitized():
    raw = bytearray(archive([("SKILL.md", document())]))
    # A deflate block with reserved block type 3 must raise a decompression error.
    data_offset = 30 + len("SKILL.md")
    raw[data_offset] = 7
    with pytest.raises(GatewayError) as failure:
        parse_upload("skill.zip", bytes(raw))
    assert failure.value.detail.code == "invalid_skill"


@pytest.mark.parametrize("kind", ["upload", "skill", "resource", "total", "count"])
def test_import_size_and_file_count_limits(kind):
    filename = "bundle.zip"
    if kind == "upload":
        raw = b"x" * (MAX_UPLOAD_BYTES + 1)
    elif kind == "skill":
        filename, raw = "SKILL.md", document(body="x" * MAX_SKILL_BYTES)
    elif kind == "resource":
        raw = archive([("SKILL.md", document()), ("references/large", b"x" * (MAX_FILE_BYTES + 1))])
    elif kind == "total":
        raw = archive(
            [("SKILL.md", document()), *[(f"assets/{i}", b"x" * MAX_FILE_BYTES) for i in range(16)]]
        )
    else:
        raw = archive([("SKILL.md", document()), *[(f"assets/{i}", b"") for i in range(128)]])
    with pytest.raises(GatewayError) as failure:
        parse_upload(filename, raw)
    assert failure.value.detail.code == "skill_too_large"
    assert failure.value.status_code == 413


async def test_import_manage_inspect_and_restart_persist_the_catalog(tmp_path):
    raw = archive(
        [
            ("example-skill/SKILL.md", document()),
            ("example-skill/references/guide.md", b"Read this guide."),
            ("example-skill/assets/picture.bin", b"\x00\xff"),
        ]
    )
    async with api(tmp_path) as (client, _):
        assert data(await client.get("/api/skills")) == []
        saved = data(await upload(client, raw=raw, filename="skill.zip"), 201)
        assert saved["id"] == "example-skill" and saved["enabled"] is False
        assert saved["content"] == document().decode()
        assert saved["metadata"]["name"] == saved["name"]
        assert saved["created_at"].endswith("Z")
        summary = data(await client.get("/api/skills"))[0]
        assert "content" not in summary and "instructions" not in summary
        assert len(summary["files"]) == 3
        assert data(await client.get("/api/skills/example-skill")) == saved
        text = data(
            await client.get(
                "/api/skills/example-skill/files", params={"path": "references/guide.md"}
            )
        )
        assert text == {
            "path": "references/guide.md",
            "kind": "text",
            "content": "Read this guide.",
            "base64": None,
            "size": 16,
        }
        binary = data(
            await client.get(
                "/api/skills/example-skill/files", params={"path": "assets/picture.bin"}
            )
        )
        assert binary["kind"] == "binary" and binary["content"] is None
        assert base64.b64decode(binary["base64"]) == b"\x00\xff"
        updated = data(await client.patch("/api/skills/example-skill", json={"enabled": True}))
        assert updated["enabled"] is True
        assert updated["digest"] == saved["digest"]
    async with api(tmp_path) as (client, _):
        persisted = data(await client.get("/api/skills/example-skill"))
        assert persisted["enabled"] is True and persisted["content"] == saved["content"]
        assert persisted["digest"] == saved["digest"]
        assert data(await client.delete("/api/skills/example-skill")) == {
            "id": "example-skill",
            "deleted": True,
        }
        error(await client.get("/api/skills/example-skill"), 404, "skill_not_found")
        assert data(await client.get("/api/skills")) == []
    async with api(tmp_path) as (client, _):
        assert data(await client.get("/api/skills")) == []


async def test_duplicate_import_is_conflict_and_does_not_overwrite(tmp_path):
    async with api(tmp_path) as (client, _):
        original = data(await upload(client), 201)
        error(
            await upload(client, raw=document(body="Changed body"), enabled="true"),
            409,
            "skill_exists",
        )
        assert data(await client.get("/api/skills/example-skill")) == original


async def test_concurrent_duplicate_import_commits_only_once(tmp_path):
    async with api(tmp_path) as (client, _):
        responses = await asyncio.gather(upload(client), upload(client))
        assert sorted(response.status_code for response in responses) == [201, 409]
        assert len(data(await client.get("/api/skills"))) == 1


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"enabled": None},
        {"enabled": "true"},
        {"enabled": 1},
        {"enabled": True, "content": "overwrite"},
    ],
)
async def test_update_requires_only_a_boolean_enabled_field(tmp_path, body):
    async with api(tmp_path) as (client, _):
        original = data(await upload(client), 201)
        assert (await client.patch("/api/skills/example-skill", json=body)).status_code == 422
        assert data(await client.get("/api/skills/example-skill")) == original


async def test_missing_files_and_unsafe_read_paths(tmp_path):
    async with api(tmp_path) as (client, _):
        data(await upload(client), 201)
        error(
            await client.get("/api/skills/example-skill/files", params={"path": "absent.md"}),
            404,
            "skill_file_not_found",
        )
        for path in ("../outside", "/etc/passwd", "dir\\file"):
            error(
                await client.get("/api/skills/example-skill/files", params={"path": path}),
                422,
                "invalid_skill",
            )
        error(
            await client.patch("/api/skills/absent", json={"enabled": True}), 404, "skill_not_found"
        )
        error(await client.delete("/api/skills/absent"), 404, "skill_not_found")


@pytest.mark.parametrize("enabled", ["yes", "1", "TRUE", "", "null"])
async def test_invalid_multipart_enabled_field(tmp_path, enabled):
    async with api(tmp_path) as (client, _):
        error(await upload(client, enabled=enabled), 422, "invalid_skill")


async def test_upload_form_fields_and_size_are_bounded(tmp_path):
    async with api(tmp_path) as (client, _):
        error(
            await client.post("/api/skills/import", json={"url": "https://example.test"}),
            415,
            "unsupported_media_type",
        )
        error(
            await client.post("/api/skills/import", files={"other": ("SKILL.md", document())}),
            422,
            "invalid_skill",
        )
        error(
            await client.post(
                "/api/skills/import",
                files=[("file", ("SKILL.md", document())), ("file", ("SKILL.md", document()))],
            ),
            422,
            "invalid_skill",
        )
        error(await upload(client, raw=b"x" * (MAX_UPLOAD_BYTES + 1)), 413, "skill_too_large")
        error(
            await client.post(
                "/api/skills/import",
                content=b"x",
                headers={
                    "Content-Type": "multipart/form-data",
                    "Content-Length": str(3 * MAX_UPLOAD_BYTES),
                },
            ),
            413,
            "skill_too_large",
        )
        error(
            await client.post(
                "/api/skills/import", content=b"x", headers={"Content-Type": "multipart/form-data"}
            ),
            422,
            "invalid_skill",
        )
        assert data(await client.get("/api/skills")) == []


async def test_chunked_upload_without_declared_size_is_bounded_before_parsing(tmp_path):
    async def chunks():
        for _ in range(4):
            yield b"x" * MAX_UPLOAD_BYTES

    async with api(tmp_path) as (client, _):
        response = await client.post(
            "/api/skills/import",
            content=chunks(),
            headers={"Content-Type": "multipart/form-data; boundary=test"},
        )
        error(response, 413, "skill_too_large")


async def test_foreign_browser_origin_and_untrusted_host_cannot_manage_skills(tmp_path):
    async with api(tmp_path) as (client, _):
        for headers in (
            {"Origin": "https://evil.example"},
            {"Origin": "https://evil.example", "Host": "evil.example"},
            {"Origin": "null"},
        ):
            error(await client.get("/api/skills", headers=headers), 403, "origin_not_allowed")
            error(
                await client.post(
                    "/api/skills/import", files={"file": ("SKILL.md", document())}, headers=headers
                ),
                403,
                "origin_not_allowed",
            )
        assert (
            data(await client.get("/api/skills", headers={"Origin": "http://localhost:5173"})) == []
        )


async def test_parse_errors_do_not_echo_private_file_content(tmp_path):
    marker = "PRIVATE-SKILL-FILE-CONTENT"
    async with api(tmp_path) as (client, _):
        response = await upload(client, raw=document(extra=f"secret: !invalid {marker}\n"))
        error(response, 422, "invalid_skill")
        assert marker not in response.text


class MemoryRepository:
    def __init__(self):
        self.saved = {}
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.release.set()
        self.fail = False

    async def skill_configurations(self):
        return deepcopy(list(self.saved.values()))

    async def save_skill_configuration(self, skill_id, value):
        self.started.set()
        await self.release.wait()
        if self.fail:
            raise RuntimeError("Simulated persistence failure")
        if value is None:
            self.saved.pop(skill_id, None)
        else:
            self.saved[skill_id] = deepcopy(value)


def memory_store():
    repository = MemoryRepository()
    return SkillStore(repository, SimpleNamespace(configuration_lock=asyncio.Lock())), repository


async def test_snapshots_are_independent_and_validate_enabled_unique_and_context_limits():
    store, _ = memory_store()
    await store.import_file("SKILL.md", document(), True)
    snapshot = store.snapshots(["example-skill"])[0]
    assert set(snapshot) == {
        "id",
        "name",
        "description",
        "instructions",
        "content",
        "files",
        "digest",
    }
    await store.update("example-skill", UpdateSkill(enabled=False))
    assert snapshot["instructions"] == "Follow these instructions."
    with pytest.raises(GatewayError) as disabled:
        store.snapshots(["example-skill"])
    assert disabled.value.detail.code == "skill_disabled"
    with pytest.raises(GatewayError) as missing:
        store.snapshots(["missing"])
    assert missing.value.detail.code == "skill_not_found"
    for selected in (["example-skill"] * 2, [str(i) for i in range(9)]):
        with pytest.raises(GatewayError) as duplicate:
            store.snapshots(selected)
        assert duplicate.value.detail.code == "invalid_skill"
    await store.delete("example-skill")
    assert snapshot["files"]["SKILL.md"]["content"] == document().decode()
    for index in range(3):
        await store.import_file("SKILL.md", document(name=f"long-{index}", body="x" * 60000), True)
    with pytest.raises(GatewayError) as too_large:
        store.snapshots([f"long-{i}" for i in range(3)])
    assert too_large.value.detail.code == "skill_too_large"


async def test_returned_records_and_snapshots_cannot_mutate_saved_configuration():
    store, repository = memory_store()
    await store.import_file("SKILL.md", document(), True)
    copy = store.get("example-skill")
    copy["files"]["SKILL.md"]["content"] = "changed"
    snapshot = store.snapshots(["example-skill"])[0]
    snapshot["instructions"] = "changed"
    snapshot["files"].clear()
    assert store.get("example-skill")["files"]["SKILL.md"]["content"] == document().decode()
    assert repository.saved["example-skill"]["instructions"] == "Follow these instructions."


async def test_cancelled_commit_finishes_durable_and_live_update_before_releasing_lock():
    store, repository = memory_store()
    repository.release.clear()
    task = asyncio.create_task(store.import_file("SKILL.md", document(), True))
    await repository.started.wait()
    task.cancel()
    await asyncio.sleep(0)
    assert store.service.configuration_lock.locked()
    assert store.list() == []
    repository.release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not store.service.configuration_lock.locked()
    assert store.get("example-skill")["enabled"] is True
    assert repository.saved["example-skill"] == store.get("example-skill")


async def test_failed_persistence_keeps_live_catalog_unchanged():
    store, repository = memory_store()
    await store.import_file("SKILL.md", document(), True)
    before = store.get("example-skill")
    repository.fail = True
    with pytest.raises(RuntimeError):
        await store.update("example-skill", UpdateSkill(enabled=False))
    with pytest.raises(RuntimeError):
        await store.delete("example-skill")
    assert store.get("example-skill") == before == repository.saved["example-skill"]


async def test_openapi_describes_multipart_import_and_management(tmp_path):
    async with api(tmp_path) as (client, _):
        schema = (await client.get("/openapi.json")).json()
        endpoint = schema["paths"]["/api/skills/import"]["post"]
        form = endpoint["requestBody"]["content"]["multipart/form-data"]["schema"]
        assert form["required"] == ["file"] and form["properties"]["file"]["format"] == "binary"
        assert "201" in endpoint["responses"] and "413" in endpoint["responses"]
