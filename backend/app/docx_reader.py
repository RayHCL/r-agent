"""Bounded DOCX text extraction from an already-confined file descriptor.

No archive extraction, relationships, external resources, macros or field
instructions are executed. Only selected WordprocessingML text parts are read.
"""

from __future__ import annotations

import os
import re
import stat
import zipfile
import zlib
from xml.etree.ElementTree import Element
from xml.parsers import expat

from app.document_support import parse_xml
from app.tool_context import ToolContext
from app.tools import ToolFailure

MAX_SOURCE_BYTES = 10 * 1024 * 1024
MAX_ENTRIES = 2048
MAX_PART_BYTES = 8 * 1024 * 1024
MAX_XML_BYTES = 16 * 1024 * 1024
MAX_TEXT_BYTES = 4 * 1024 * 1024
MAX_NODES = 100_000
MAX_DEPTH = 128
WORD_NAMESPACES = {
    "http://schemas.openxmlformats.org/wordprocessingml/2006/main",
    "http://purl.oclc.org/ooxml/wordprocessingml/main",
}
MC_NAMESPACE = "http://schemas.openxmlformats.org/markup-compatibility/2006"
EXTRA_PART = re.compile(r"word/(?:header\d+|footer\d+|footnotes|endnotes)\.xml\Z")
LIMITATIONS = [
    "Text only: images, charts, embedded objects, comments and page layout are not extracted.",
    "Deleted revisions are omitted; inserted revisions are included. List numbering is omitted.",
    "Body first; notes, headers and footers follow once per part, not once per rendered page.",
    "Tables use tabs between cells and newlines between rows; merged-cell layout is not retained.",
]


def is_docx(path: str) -> bool:
    return path.casefold().endswith(".docx")


def _limit() -> ToolFailure:
    return ToolFailure(
        "document_limit_exceeded",
        "The Word document exceeds the safe parsing limit. Split it into smaller documents.",
    )


def _invalid() -> ToolFailure:
    return ToolFailure("invalid_document", "Use a valid, unencrypted .docx Word document.")


def _kind(node: Element) -> str | None:
    namespace, _, local = node.tag.rpartition("}")
    return local if namespace in WORD_NAMESPACES else None


def _children(node: Element):
    # AlternateContent has mutually exclusive representations; never duplicate
    # both the modern representation and its fallback text.
    if node.tag == f"{MC_NAMESPACE}}}AlternateContent":
        choice = next((c for c in node if c.tag == f"{MC_NAMESPACE}}}Choice"), None)
        if choice is None:
            choice = next((c for c in node if c.tag == f"{MC_NAMESPACE}}}Fallback"), None)
        return list(choice) if choice is not None else []
    return list(node)


def _parse(raw: bytes, context: ToolContext) -> Element:
    return parse_xml(raw, context, max_nodes=MAX_NODES, max_depth=MAX_DEPTH, limit=_limit)


def _inline(node: Element, context: ToolContext) -> str:
    context.check_cancelled()
    kind = _kind(node)
    if kind in {"del", "moveFrom", "instrText", "delText"}:
        return ""
    if kind == "t":
        return node.text or ""
    if kind == "tab":
        return "\t"
    if kind in {"br", "cr"}:
        return "\n"
    return "".join(_inline(child, context) for child in _children(node))


def _blocks(node: Element, context: ToolContext):
    context.check_cancelled()
    kind = _kind(node)
    if kind in {"del", "moveFrom"}:
        return
    if kind in {"footnote", "endnote"} and any(
        key.endswith("}type") and value in {"separator", "continuationSeparator"}
        for key, value in node.attrib.items()
    ):
        return
    if kind == "p":
        yield _inline(node, context)
    elif kind == "tr":
        cells = [" / ".join(_blocks(child, context)) for child in node if _kind(child) == "tc"]
        yield "\t".join(cells)
    else:
        for child in _children(node):
            yield from _blocks(child, context)


def extract_docx(descriptor: int, context: ToolContext) -> tuple[bytes, list[str]]:
    context.check_cancelled()
    if os.fstat(descriptor).st_size > MAX_SOURCE_BYTES:
        raise _limit()
    try:
        # dup preserves the workspace confinement of the already-open descriptor.
        with os.fdopen(os.dup(descriptor), "rb") as stream, zipfile.ZipFile(stream) as archive:
            entries = archive.infolist()
            if len(entries) > MAX_ENTRIES:
                raise _limit()
            names = [entry.filename for entry in entries]
            if len(names) != len(set(names)) or "word/document.xml" not in names:
                raise _invalid()
            parts = ["word/document.xml"] + sorted(
                name for name in names if EXTRA_PART.fullmatch(name)
            )
            total_xml = total_text = 0
            content: list[str] = []
            for name in parts:
                context.check_cancelled()
                info = archive.getinfo(name)
                if info.flag_bits & 1 or stat.S_ISLNK(info.external_attr >> 16):
                    raise _invalid()
                total_xml += info.file_size
                if info.file_size > MAX_PART_BYTES or total_xml > MAX_XML_BYTES:
                    raise _limit()
                chunks, size = [], 0
                with archive.open(info) as source:
                    while True:
                        context.check_cancelled()
                        chunk = source.read(16 * 1024)
                        if not chunk:
                            break
                        size += len(chunk)
                        if size > MAX_PART_BYTES or size > info.file_size:
                            raise _limit()
                        chunks.append(chunk)
                root = _parse(b"".join(chunks), context)
                expected = (
                    "document"
                    if name == "word/document.xml"
                    else (
                        "hdr"
                        if "/header" in name
                        else "ftr"
                        if "/footer" in name
                        else "footnotes"
                        if name.endswith("footnotes.xml")
                        else "endnotes"
                    )
                )
                if _kind(root) != expected:
                    raise _invalid()
                if expected == "document" and not any(_kind(child) == "body" for child in root):
                    raise _invalid()
                if name != "word/document.xml":
                    heading = f"\n[{name}]"
                    total_text += len(heading.encode("utf-8")) + 1
                    content.append(heading)
                for block in _blocks(root, context):
                    total_text += len(block.encode("utf-8")) + 1
                    if total_text > MAX_TEXT_BYTES:
                        raise _limit()
                    content.append(block)
            context.check_cancelled()
            return "\n".join(content).encode("utf-8"), parts
    except (
        zipfile.BadZipFile,
        zipfile.LargeZipFile,
        expat.ExpatError,
        EOFError,
        ValueError,
        zlib.error,
    ):
        raise _invalid() from None
    except (NotImplementedError, RuntimeError):
        raise ToolFailure(
            "unsupported_document", "The Word document uses unsupported encryption or compression."
        ) from None
