"""Common bounded XML, package and extracted-text handling; never writes files."""

import json
import os
import posixpath
import stat
import zipfile
from urllib.parse import unquote, urlsplit
from xml.etree.ElementTree import TreeBuilder
from xml.parsers import expat

from app.tool_context import ToolContext
from app.tools import ToolFailure

MAX_SOURCE_BYTES = 10 * 1024 * 1024
MAX_ENTRIES = 2048
MAX_PART_BYTES = 8 * 1024 * 1024
MAX_XML_BYTES = 16 * 1024 * 1024
MAX_TEXT_BYTES = 4 * 1024 * 1024
MAX_PARTS = 256
PKG_NS = "http://schemas.openxmlformats.org/package/2006/relationships"


def invalid_document():
    return ToolFailure("invalid_document", "The document is corrupt or has an invalid structure.")


def document_limit():
    return ToolFailure(
        "document_limit_exceeded",
        "The document exceeds the parsing limit. Split it into smaller files.",
    )


def parse_xml(raw, context, *, max_nodes=100_000, max_depth=128, limit=document_limit):
    builder = TreeBuilder()
    parser = expat.ParserCreate(namespace_separator="}")
    depth = nodes = 0

    def start(name, attributes):
        nonlocal depth, nodes
        context.check_cancelled()
        depth += 1
        nodes += 1
        if depth > max_depth or nodes > max_nodes:
            raise limit()
        builder.start(name, attributes)

    def end(name):
        nonlocal depth
        builder.end(name)
        depth -= 1

    def forbidden(*_):
        raise ToolFailure("unsafe_document", "DTD and entity declarations are not allowed.")

    parser.StartElementHandler = start
    parser.EndElementHandler = end
    parser.CharacterDataHandler = builder.data
    parser.StartDoctypeDeclHandler = forbidden
    parser.EntityDeclHandler = forbidden
    parser.ExternalEntityRefHandler = forbidden
    parser.SetParamEntityParsing(expat.XML_PARAM_ENTITY_PARSING_NEVER)
    for offset in range(0, len(raw), 16 * 1024):
        context.check_cancelled()
        parser.Parse(raw[offset : offset + 16 * 1024], False)
    parser.Parse(b"", True)
    return builder.close()


class TextOutput:
    def __init__(self, context):
        self.context = context
        self.lines = []
        self.size = 0

    def add(self, text):
        self.context.check_cancelled()
        self.size += len(text.encode("utf-8")) + bool(self.lines)
        if self.size > MAX_TEXT_BYTES:
            raise document_limit()
        self.lines.append(text)

    def json(self, value):
        self.add(json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False))

    def bytes(self):
        self.context.check_cancelled()
        return "\n".join(self.lines).encode("utf-8")


class Package:
    def __init__(self, descriptor: int, context: ToolContext):
        self.descriptor = descriptor
        self.context = context
        self.stream = self.archive = None
        self.total = 0
        self.parts = []

    def __enter__(self):
        self.context.check_cancelled()
        if os.fstat(self.descriptor).st_size > MAX_SOURCE_BYTES:
            raise document_limit()
        try:
            self.stream = os.fdopen(os.dup(self.descriptor), "rb")
            self.archive = zipfile.ZipFile(self.stream)
            entries = self.archive.infolist()
            names = [entry.filename for entry in entries]
            if len(entries) > MAX_ENTRIES:
                raise document_limit()
            if len(names) != len(set(names)):
                raise invalid_document()
            return self
        except BaseException:
            self.__exit__(None, None, None)
            raise

    def __exit__(self, *_):
        if self.archive is not None:
            self.archive.close()
        if self.stream is not None:
            self.stream.close()

    def has(self, name):
        return name in self.archive.namelist()

    def xml(self, name):
        self.context.check_cancelled()
        if len(name.encode("utf-8")) > 128 or len(self.parts) >= MAX_PARTS:
            raise document_limit()
        info = self.archive.getinfo(name)
        if info.flag_bits & 1:
            raise ToolFailure(
                "encrypted_document", "Password-protected documents are not supported."
            )
        if stat.S_ISLNK(info.external_attr >> 16):
            raise ToolFailure("unsafe_document", "Linked archive entries are not allowed.")
        self.total += info.file_size
        if info.file_size > MAX_PART_BYTES or self.total > MAX_XML_BYTES:
            raise document_limit()
        chunks, size = [], 0
        with self.archive.open(info) as part:
            while chunk := part.read(16 * 1024):
                self.context.check_cancelled()
                size += len(chunk)
                if size > info.file_size or size > MAX_PART_BYTES:
                    raise document_limit()
                chunks.append(chunk)
        self.parts.append(name)
        return parse_xml(b"".join(chunks), self.context)

    def relationships(self, source):
        path = posixpath.join(
            posixpath.dirname(source), "_rels", posixpath.basename(source) + ".rels"
        )
        if not self.has(path):
            return {}
        root = self.xml(path)
        if root.tag != f"{PKG_NS}}}Relationships":
            raise invalid_document()
        values = {}
        for child in root:
            if child.tag != f"{PKG_NS}}}Relationship":
                continue
            rid = child.get("Id")
            if not rid or rid in values:
                raise invalid_document()
            values[rid] = dict(child.attrib)
        return values


def relationship_target(source, relation, kind, prefix):
    if not relation or not relation.get("Type", "").endswith("/" + kind):
        raise invalid_document()
    if relation.get("TargetMode", "Internal") != "Internal":
        raise ToolFailure("unsafe_document", "External document parts cannot be loaded.")
    raw = unquote(relation.get("Target", ""))
    url = urlsplit(raw)
    if (
        not raw
        or url.scheme
        or url.netloc
        or url.query
        or url.fragment
        or "\\" in raw
        or "\x00" in raw
    ):
        raise ToolFailure("unsafe_document", "The document part path is not allowed.")
    path = posixpath.normpath(
        raw.lstrip("/") if raw.startswith("/") else posixpath.join(posixpath.dirname(source), raw)
    )
    if not path.startswith(prefix + "/") or not path.endswith(".xml"):
        raise ToolFailure("unsafe_document", "The document part path is not allowed.")
    return path
