"""Bounded, data-only parsing of Agent Skills documents and single-skill ZIP files."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import lzma
import re
import stat
import unicodedata
import zipfile
import zlib

import yaml
from yaml.events import AliasEvent
from yaml.nodes import MappingNode

from app.errors import GatewayError

MAX_UPLOAD_BYTES = 1024 * 1024
MAX_ARCHIVE_BYTES = 4 * 1024 * 1024
MAX_FILE_BYTES = 256 * 1024
MAX_SKILL_BYTES = 64 * 1024
MAX_FILES = 128
MAX_INSTRUCTION_BYTES = 128 * 1024
MAX_SELECTED_SKILLS = 8
NAME_PATTERN = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*\Z", re.ASCII)
JSON_TAGS = {
    "tag:yaml.org,2002:" + name for name in ("str", "int", "float", "bool", "null", "seq", "map")
}


def invalid_skill(message: str = "The Skill document or archive is invalid.") -> GatewayError:
    return GatewayError("invalid_skill", message, 422)


def skill_too_large() -> GatewayError:
    return GatewayError("skill_too_large", "The Skill exceeds the supported size limits.", 413)


class SkillLoader(yaml.SafeLoader):
    """Only JSON-compatible YAML; bounded nesting and no aliases, tags or duplicate keys."""

    def __init__(self, stream):
        super().__init__(stream)
        self.depth = 0
        self.nodes_seen = 0

    def compose_node(self, parent, index):
        if self.check_event(AliasEvent):
            raise ValueError("YAML aliases are not supported")
        self.depth += 1
        self.nodes_seen += 1
        if self.depth > 16 or self.nodes_seen > 4096:
            raise ValueError("YAML is too complex")
        try:
            node = super().compose_node(parent, index)
            if node.tag not in JSON_TAGS:
                raise ValueError("Unsupported YAML type")
            return node
        finally:
            self.depth -= 1

    def construct_mapping(self, node, deep=False):
        if not isinstance(node, MappingNode):
            raise ValueError("Invalid YAML mapping")
        result = {}
        for key_node, value_node in node.value:
            key = self.construct_object(key_node, deep=deep)
            if not isinstance(key, str) or key in result:
                raise ValueError("Invalid or duplicate YAML key")
            result[key] = self.construct_object(value_node, deep=deep)
        return result


def parse_document(raw: bytes) -> tuple[str, str, dict]:
    if len(raw) > MAX_SKILL_BYTES:
        raise skill_too_large()
    try:
        content = raw.decode("utf-8-sig")
        if "\x00" in content:
            raise ValueError("Invalid text")
        lines = content.splitlines(keepends=True)
        if not lines or lines[0].strip() != "---":
            raise ValueError("Missing frontmatter")
        end = next(i for i, line in enumerate(lines[1:], 1) if line.strip() == "---")
        frontmatter = "".join(lines[1:end])
        metadata = yaml.load(frontmatter, Loader=SkillLoader)
        if not isinstance(metadata, dict):
            raise ValueError("Invalid frontmatter")
        # Reject YAML values outside the wire/storage JSON contract, including NaN/Infinity.
        json.dumps(metadata, allow_nan=False, ensure_ascii=False).encode("utf-8")
        name, description = metadata.get("name"), metadata.get("description")
        if not isinstance(name, str) or len(name) > 64 or not NAME_PATTERN.fullmatch(name):
            raise ValueError("Invalid name")
        if not isinstance(description, str) or not description.strip() or len(description) > 1024:
            raise ValueError("Invalid description")
        for key in ("license", "allowed-tools"):
            if key in metadata and not isinstance(metadata[key], str):
                raise ValueError("Invalid optional field")
        if "compatibility" in metadata and (
            not isinstance(metadata["compatibility"], str)
            or not 1 <= len(metadata["compatibility"]) <= 500
        ):
            raise ValueError("Invalid compatibility")
        if "metadata" in metadata and (
            not isinstance(metadata["metadata"], dict)
            or any(not isinstance(value, str) for value in metadata["metadata"].values())
        ):
            raise ValueError("Invalid metadata")
        # Preserve Markdown indentation and hard line breaks inside the instructions.
        instructions = "".join(lines[end + 1 :]).strip("\r\n")
        return content, instructions, metadata
    except (UnicodeError, ValueError, TypeError, StopIteration, yaml.YAMLError, RecursionError):
        raise invalid_skill(
            "SKILL.md must contain valid UTF-8, safe YAML frontmatter, a lowercase name "
            "(1–64 letters, digits or single hyphens), and a description (1–1024 characters)."
        ) from None


def validate_path(path: str, *, directory: bool = False) -> str:
    """Validate logical paths even though imported entries are never extracted."""
    if directory:
        path = path.removesuffix("/")
    if (
        not path
        or len(path) > 512
        or "\\" in path
        or ":" in path
        or unicodedata.normalize("NFC", path) != path
        or any(unicodedata.category(char).startswith("C") for char in path)
    ):
        raise invalid_skill("The Skill contains an unsafe file path.")
    parts = path.split("/")
    if len(parts) > 16 or any(part in {"", ".", ".."} for part in parts):
        raise invalid_skill("The Skill contains an unsafe file path.")
    return path


def _read_zip(upload: bytes) -> tuple[dict[str, bytes], str | None]:
    files: dict[str, bytes] = {}
    try:
        with zipfile.ZipFile(io.BytesIO(upload)) as archive:
            entries = archive.infolist()
            if len(entries) > MAX_FILES * 2:
                raise skill_too_large()
            seen: set[str] = set()
            file_paths: set[str] = set()
            directory_paths: set[str] = set()
            total = 0
            for entry in entries:
                # ZipInfo.filename truncates NUL bytes; orig_filename retains the original.
                if entry.orig_filename != entry.filename:
                    raise invalid_skill("The Skill contains an unsafe file path.")
                path = validate_path(entry.filename, directory=entry.is_dir())
                canonical = unicodedata.normalize("NFKC", path).casefold()
                if canonical in seen:
                    raise invalid_skill("The Skill contains duplicate or ambiguous file paths.")
                seen.add(canonical)
                mode = stat.S_IFMT(entry.external_attr >> 16)
                expected_mode = stat.S_IFDIR if entry.is_dir() else stat.S_IFREG
                if mode not in {0, expected_mode} or entry.flag_bits & 1:
                    raise invalid_skill("Skill archives may contain only regular files.")
                # The Unix extra field can encode symbolic/hard link targets. Do not accept it.
                offset = 0
                while offset < len(entry.extra):
                    if len(entry.extra) - offset < 4:
                        raise invalid_skill()
                    tag = int.from_bytes(entry.extra[offset : offset + 2], "little")
                    length = int.from_bytes(entry.extra[offset + 2 : offset + 4], "little")
                    offset += 4
                    if (
                        offset + length > len(entry.extra)
                        or (tag == 0x000D and length > 12)
                        or (tag == 0x756E and length > 14)
                    ):
                        raise invalid_skill("Skill archives cannot contain links.")
                    offset += length
                if entry.is_dir():
                    directory_paths.add(canonical)
                    continue
                file_paths.add(canonical)
                if len(file_paths) > MAX_FILES or entry.file_size > MAX_FILE_BYTES:
                    raise skill_too_large()
                total += entry.file_size
                if total > MAX_ARCHIVE_BYTES:
                    raise skill_too_large()
                with archive.open(entry) as stream:
                    raw = stream.read(MAX_FILE_BYTES + 1)
                if len(raw) > MAX_FILE_BYTES:
                    raise skill_too_large()
                if len(raw) != entry.file_size:
                    raise invalid_skill()
                files[path] = raw
            # Reject file/directory collisions, including implicit parent directories.
            for path in file_paths | directory_paths:
                parts = path.split("/")
                if any("/".join(parts[:index]) in file_paths for index in range(1, len(parts))):
                    raise invalid_skill("The Skill contains conflicting file paths.")
            if "SKILL.md" in files:
                root = None
            else:
                roots = {path.split("/")[0] for path in files}
                if len(roots) != 1:
                    raise invalid_skill("Import one Skill folder containing SKILL.md.")
                root = next(iter(roots))
                if f"{root}/SKILL.md" not in files:
                    raise invalid_skill("Import one Skill folder containing SKILL.md.")
                if any(
                    path != root and not path.startswith(f"{root}/") for path in directory_paths
                ):
                    raise invalid_skill("Import one Skill folder containing SKILL.md.")
                files = {path[len(root) + 1 :]: raw for path, raw in files.items()}
            if any(
                path != "SKILL.md" and path.split("/")[-1].casefold() == "skill.md"
                for path in files
            ):
                raise invalid_skill("Import one Skill at a time.")
            return files, root
    except GatewayError:
        raise
    except (
        zipfile.BadZipFile,
        EOFError,
        RuntimeError,
        OSError,
        ValueError,
        NotImplementedError,
        zlib.error,
        lzma.LZMAError,
    ):
        raise invalid_skill("The Skill ZIP archive is invalid or unsupported.") from None


def parse_upload(filename: str, upload: bytes) -> dict:
    if len(upload) > MAX_UPLOAD_BYTES:
        raise skill_too_large()
    if filename == "SKILL.md":
        files, root = {"SKILL.md": upload}, None
    elif filename.lower().endswith(".zip"):
        validate_path(filename)
        if "/" in filename:
            raise invalid_skill("Upload a SKILL.md file or a single-skill ZIP archive.")
        files, root = _read_zip(upload)
    else:
        raise invalid_skill("Upload a SKILL.md file or a single-skill ZIP archive.")
    content, instructions, metadata = parse_document(files["SKILL.md"])
    if root is not None and root != metadata["name"]:
        raise invalid_skill("The Skill folder name must match the frontmatter name.")
    encoded = {}
    digest = hashlib.sha256()
    for path, raw in sorted(files.items()):
        path_bytes = path.encode("utf-8")
        digest.update(len(path_bytes).to_bytes(4, "big"))
        digest.update(path_bytes)
        digest.update(len(raw).to_bytes(8, "big"))
        digest.update(raw)
        try:
            text = raw.decode("utf-8")
            if "\x00" in text:
                raise ValueError("Binary content")
            encoded[path] = {"kind": "text", "content": text, "base64": None, "size": len(raw)}
        except (UnicodeError, ValueError):
            encoded[path] = {
                "kind": "binary",
                "content": None,
                "base64": base64.b64encode(raw).decode("ascii"),
                "size": len(raw),
            }
    return {
        "id": metadata["name"],
        "name": metadata["name"],
        "description": metadata["description"],
        "content": content,
        "instructions": instructions,
        "metadata": metadata,
        "files": encoded,
        "digest": digest.hexdigest(),
    }
