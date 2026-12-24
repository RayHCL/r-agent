"""Bounded read-only filesystem tools using trusted per-call workspace context."""

from __future__ import annotations

import asyncio
import codecs
import json
import os
import re
import stat
from contextlib import closing, nullcontext

from pydantic import Field, field_validator

from app.contracts import ContractModel
from app.document_formats import document_format
from app.docx_reader import LIMITATIONS as DOCX_LIMITATIONS
from app.docx_reader import extract_docx
from app.file_access import (
    EXCLUSIONS,
    ScanState,
    Workspace,
    access_error,
    relative_name,
    relative_parts,
    walk_entries,
)
from app.tool_context import ToolContext
from app.tools import RegisteredTool, ToolFailure, ToolOutput

OUTPUT_TARGET_BYTES = 60 * 1024
MAX_SEARCH_FILES = 1000
MAX_SEARCH_BYTES = 8 * 1024 * 1024
MAX_SEARCH_FILE_BYTES = 1024 * 1024
MAX_SNIPPET_BYTES = 2048
READ_CHUNK_BYTES = 16 * 1024


class ListFilesInput(ContractModel):
    path: str = Field(
        default=".",
        min_length=1,
        max_length=4096,
        description="Workspace-relative directory; '.' selects the workspace root.",
    )
    recursive: bool = Field(
        default=False, description="Descend into visible subdirectories when true."
    )
    max_depth: int = Field(
        default=3,
        ge=0,
        le=8,
        description="Maximum subdirectory levels to descend; 0 stays in the selected directory.",
    )
    limit: int = Field(
        default=100, ge=1, le=500, description="Maximum entries returned on this page."
    )
    cursor: int = Field(
        default=0,
        ge=0,
        le=10000,
        description=(
            "Use next_cursor from a previous page with the same arguments; "
            "the tree should remain unchanged."
        ),
    )


class ReadFileInput(ContractModel):
    path: str = Field(
        min_length=1,
        max_length=4096,
        description="Workspace-relative text, DOCX, PDF, XLSX or PPTX file; no symbolic links.",
    )
    byte_offset: int = Field(
        default=0,
        ge=0,
        le=2**63 - 1,
        description=(
            "UTF-8 byte offset; for documents this refers to extracted text, not source bytes. "
            "Use next_offset to continue."
        ),
    )
    max_bytes: int = Field(
        default=16384,
        ge=4,
        le=32768,
        description=(
            "Maximum source bytes to return, reduced if necessary to fit the tool output budget."
        ),
    )


class SearchTextInput(ContractModel):
    query: str = Field(
        min_length=1,
        max_length=256,
        description=(
            "Literal single-line text to find; regular expression syntax has no special meaning."
        ),
    )
    path: str = Field(
        default=".",
        min_length=1,
        max_length=4096,
        description="Workspace-relative file or directory; directories are searched recursively.",
    )
    case_sensitive: bool = Field(default=True, description="Match letter case exactly when true.")
    limit: int = Field(
        default=50, ge=1, le=200, description="Maximum matching lines returned on this page."
    )
    cursor: int = Field(
        default=0,
        ge=0,
        le=10000,
        description=(
            "Use next_cursor with the same query and arguments; the tree should remain unchanged."
        ),
    )
    max_depth: int = Field(
        default=8,
        ge=0,
        le=8,
        description=(
            "Maximum subdirectory levels to descend; 0 searches only the selected directory."
        ),
    )

    @field_validator("query")
    @classmethod
    def single_line(cls, value: str) -> str:
        if any(char in value for char in ("\n", "\r", "\x00")):
            raise ValueError("The query must be single-line text")
        try:
            value.encode("utf-8")
        except UnicodeError:
            raise ValueError("The query must contain valid UTF-8 characters") from None
        return value


async def _run_worker(function, arguments, context: ToolContext) -> ToolOutput:
    context.check_cancelled()
    worker = asyncio.create_task(asyncio.to_thread(function, arguments, context))
    try:
        return await asyncio.shield(worker)
    except asyncio.CancelledError:
        context.cancel()
        # Cancellation of asyncio.to_thread does not stop its thread. Cooperatively
        # signal and drain it before reporting stopped, including repeated cancellation.
        while not worker.done():
            try:
                await asyncio.shield(worker)
            except asyncio.CancelledError:
                context.cancel()
            except BaseException:
                break
        if worker.done() and not worker.cancelled():
            worker.exception()
        raise


def _fits(data: dict) -> bool:
    return (
        len(
            json.dumps(
                {"ok": True, "data": data, "truncated": True},
                ensure_ascii=False,
                allow_nan=False,
                separators=(",", ":"),
            ).encode("utf-8")
        )
        <= OUTPUT_TARGET_BYTES
    )


def _scan_metadata(data: dict, state: ScanState):
    data.update(
        scanned_entries=state.scanned_entries,
        skipped=dict(state.skipped),
        exclusions=list(EXCLUSIONS),
        truncation_reasons=list(state.reasons),
    )


def _list_files(arguments: ListFilesInput, context: ToolContext) -> ToolOutput:
    parts = relative_parts(arguments.path)
    state = ScanState()
    data = {"path": relative_name(parts), "entries": [], "next_cursor": None}
    seen = 0
    with Workspace(context) as workspace, workspace.open(parts, directory=True) as directory:
        with closing(
            walk_entries(
                directory,
                parts,
                context,
                state,
                recursive=arguments.recursive,
                max_depth=arguments.max_depth,
            )
        ) as entries:
            for path, info in entries:
                context.check_cancelled()
                if seen < arguments.cursor:
                    seen += 1
                    continue
                if len(data["entries"]) >= arguments.limit:
                    data["next_cursor"] = seen
                    state.reason("result_limit")
                    break
                data["entries"].append(
                    {
                        "path": relative_name(path),
                        "type": "directory" if stat.S_ISDIR(info.st_mode) else "file",
                        "size_bytes": None if stat.S_ISDIR(info.st_mode) else info.st_size,
                    }
                )
                _scan_metadata(data, state)
                if not _fits(data):
                    data["entries"].pop()
                    data["next_cursor"] = seen
                    state.reason("output_limit")
                    break
                seen += 1
    _scan_metadata(data, state)
    context.check_cancelled()
    return ToolOutput(data=data, truncated=bool(state.reasons))


def _read_bytes(descriptor: int, count: int, context: ToolContext) -> bytes:
    chunks = []
    remaining = count
    while remaining:
        context.check_cancelled()
        try:
            chunk = os.read(descriptor, min(remaining, READ_CHUNK_BYTES))
        except OSError as exc:
            raise access_error(exc) from None
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    context.check_cancelled()
    return b"".join(chunks)


def _decode(raw: bytes, *, complete: bool) -> str:
    if b"\x00" in raw:
        raise ToolFailure("binary_file", "Only UTF-8 text files can be read or searched.")
    try:
        return codecs.getincrementaldecoder("utf-8")().decode(raw, final=complete)
    except UnicodeError:
        raise ToolFailure("binary_file", "Only UTF-8 text files can be read or searched.") from None


def _unchanged(descriptor: int, before: os.stat_result):
    try:
        after = os.fstat(descriptor)
    except OSError as exc:
        raise access_error(exc) from None
    if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
        raise ToolFailure(
            "file_changed", "The file changed while it was being read. Try again.", retryable=True
        )


def _read_file(arguments: ReadFileInput, context: ToolContext) -> ToolOutput:
    parts = relative_parts(arguments.path)
    with Workspace(context) as workspace, workspace.open(parts) as descriptor:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode):
            raise ToolFailure("not_a_file", "The requested entry is not an ordinary file.")
        format = document_format(arguments.path)
        if format is not None:
            if format == "docx":
                raw, extracted_parts = extract_docx(descriptor, context)
                metadata = {"extracted_parts": extracted_parts, "limitations": DOCX_LIMITATIONS}
            elif format == "pdf":
                from app.pdf_reader import extract_pdf

                raw, metadata = extract_pdf(descriptor, context)
            else:
                from app.office_readers import extract_office

                raw, metadata = extract_office(descriptor, context, format)
            _unchanged(descriptor, info)
            if arguments.byte_offset > len(raw):
                raise ToolFailure("invalid_offset", "The offset is beyond the extracted text.")
            page = raw[arguments.byte_offset : arguments.byte_offset + arguments.max_bytes]
            if page and 0x80 <= page[0] <= 0xBF:
                raise ToolFailure("invalid_offset", "Use the returned UTF-8 next_offset.")
            complete = arguments.byte_offset + len(page) >= len(raw)
            content = _decode(page, complete=complete)
            return _read_page(
                arguments,
                context,
                content,
                len(raw),
                extra={
                    "format": format,
                    "offset_basis": "extracted_utf8",
                    "source_size_bytes": info.st_size,
                    **metadata,
                },
            )
        if arguments.byte_offset > info.st_size:
            raise ToolFailure("invalid_offset", "The byte offset is beyond the end of the file.")
        # Also check the file prefix when a caller jumps to a later page. Reads stay
        # bounded; text outside the inspected prefix/page is not loaded eagerly.
        prefix = _read_bytes(descriptor, min(4096, info.st_size), context)
        _decode(prefix, complete=len(prefix) >= info.st_size)
        os.lseek(descriptor, arguments.byte_offset, os.SEEK_SET)
        raw = _read_bytes(descriptor, arguments.max_bytes, context)
        if raw and arguments.byte_offset and 0x80 <= raw[0] <= 0xBF:
            raise ToolFailure(
                "invalid_offset",
                "Use a UTF-8 character boundary, such as the returned next_offset.",
            )
        complete = arguments.byte_offset + len(raw) >= info.st_size
        content = _decode(raw, complete=complete)
        _unchanged(descriptor, info)
    return _read_page(arguments, context, content, info.st_size)


def _read_page(
    arguments: ReadFileInput,
    context: ToolContext,
    content: str,
    size: int,
    *,
    extra: dict | None = None,
) -> ToolOutput:
    reasons = []
    data = {
        "path": relative_name(relative_parts(arguments.path)),
        "content": content,
        "size_bytes": size,
        "byte_offset": arguments.byte_offset,
        "next_offset": None,
        "bytes_read": len(content.encode("utf-8")),
        "eof": arguments.byte_offset + len(content.encode("utf-8")) >= size,
        "truncation_reasons": reasons,
        **(extra or {}),
    }
    if not _fits(data):
        low, high = 0, len(content)
        while low < high:
            context.check_cancelled()
            middle = (low + high + 1) // 2
            data["content"] = content[:middle]
            if _fits(data):
                low = middle
            else:
                high = middle - 1
        data["content"] = content[:low]
        reasons.append("output_limit")
    data["bytes_read"] = len(data["content"].encode("utf-8"))
    end = arguments.byte_offset + data["bytes_read"]
    data["eof"] = end >= size
    if not data["eof"]:
        reasons.append("byte_limit")
        data["next_offset"] = end
    context.check_cancelled()
    return ToolOutput(data=data, truncated=bool(reasons))


def _snippet(line: str, start: int) -> tuple[str, bool]:
    left = max(0, start - 64)
    candidate = line[left:]
    raw = candidate.encode("utf-8")
    clipped = raw[: MAX_SNIPPET_BYTES - 6].decode("utf-8", errors="ignore")
    right_cut = len(clipped) < len(candidate)
    return ("…" if left else "") + clipped + ("…" if right_cut else ""), bool(left or right_cut)


def _search_text(arguments: SearchTextInput, context: ToolContext) -> ToolOutput:
    parts = relative_parts(arguments.path)
    state = ScanState()
    data = {
        "path": relative_name(parts),
        "query": arguments.query,
        "matches": [],
        "next_cursor": None,
    }
    # Escaping makes the input literal; using IGNORECASE preserves original string
    # offsets even for Unicode whose case-folded form has a different length.
    pattern = re.compile(
        re.escape(arguments.query), 0 if arguments.case_sensitive else re.IGNORECASE
    )
    seen = 0
    stopped = False
    with Workspace(context) as workspace, workspace.open(parts) as selected:
        selected_info = os.fstat(selected)
        direct_file = stat.S_ISREG(selected_info.st_mode)
        source = (
            iter([(parts, selected_info)])
            if direct_file
            else walk_entries(
                selected, parts, context, state, recursive=True, max_depth=arguments.max_depth
            )
        )
        with closing(source) if hasattr(source, "close") else nullcontext():
            for path, info in source:
                context.check_cancelled()
                if not stat.S_ISREG(info.st_mode):
                    continue
                if state.scanned_files >= MAX_SEARCH_FILES:
                    state.reason("file_count_limit")
                    break
                if state.scanned_bytes >= MAX_SEARCH_BYTES:
                    state.reason("byte_scan_limit")
                    break
                state.scanned_files += 1
                try:
                    if document_format(relative_name(path)):
                        raise ToolFailure(
                            "binary_file", "Use read_file to extract document text first."
                        )
                    with workspace.open(path) as descriptor:
                        before = os.fstat(descriptor)
                        if not stat.S_ISREG(before.st_mode):
                            raise ToolFailure(
                                "unsupported_file", "Only ordinary files can be searched."
                            )
                        allowed = min(MAX_SEARCH_FILE_BYTES, MAX_SEARCH_BYTES - state.scanned_bytes)
                        raw = _read_bytes(descriptor, allowed, context)
                        state.scanned_bytes += len(raw)
                        complete = len(raw) >= before.st_size
                        if not complete:
                            state.reason(
                                "file_size_limit"
                                if allowed == MAX_SEARCH_FILE_BYTES
                                else "byte_scan_limit"
                            )
                        text = _decode(raw, complete=complete)
                        _unchanged(descriptor, before)
                except ToolFailure as exc:
                    if direct_file:
                        raise
                    if exc.code == "binary_file":
                        state.skipped["binary"] += 1
                    else:
                        state.skip_error(exc)
                    continue
                position = 0
                byte_offset = 0
                line_number = 1
                while position < len(text):
                    context.check_cancelled()
                    newline = text.find("\n", position)
                    end = len(text) if newline < 0 else newline + 1
                    raw_line = text[position:end]
                    line = raw_line.rstrip("\r\n")
                    match = pattern.search(line)
                    if match is not None:
                        if seen < arguments.cursor:
                            seen += 1
                        else:
                            if len(data["matches"]) >= arguments.limit:
                                data["next_cursor"] = seen
                                state.reason("result_limit")
                                stopped = True
                                break
                            snippet, clipped = _snippet(line, match.start())
                            data["matches"].append(
                                {
                                    "path": relative_name(path),
                                    "line": line_number,
                                    "column": match.start() + 1,
                                    "byte_offset": byte_offset
                                    + len(line[: match.start()].encode("utf-8")),
                                    "text": snippet,
                                    "text_truncated": clipped,
                                }
                            )
                            _scan_metadata(data, state)
                            if not _fits(data):
                                data["matches"].pop()
                                data["next_cursor"] = seen
                                state.reason("output_limit")
                                stopped = True
                                break
                            if clipped:
                                state.reason("snippet_limit")
                            seen += 1
                    byte_offset += len(raw_line.encode("utf-8"))
                    position = end
                    line_number += 1
                if stopped:
                    break
    _scan_metadata(data, state)
    data.update(scanned_files=state.scanned_files, scanned_bytes=state.scanned_bytes)
    context.check_cancelled()
    return ToolOutput(data=data, truncated=bool(state.reasons))


async def _list_handler(arguments: ListFilesInput, context: ToolContext) -> ToolOutput:
    return await _run_worker(_list_files, arguments, context)


async def _read_handler(arguments: ReadFileInput, context: ToolContext) -> ToolOutput:
    return await _run_worker(_read_file, arguments, context)


async def _search_handler(arguments: SearchTextInput, context: ToolContext) -> ToolOutput:
    return await _run_worker(_search_text, arguments, context)


def file_tools() -> list[RegisteredTool]:
    return [
        RegisteredTool(
            name="list_files",
            description=(
                "List workspace files and directories with bounded paging. Hidden entries, "
                "dependency/build directories, links and special files are skipped; inspect "
                "exclusions and truncation_reasons. Refine path when a scan/depth limit is reached."
            ),
            input_model=ListFilesInput,
            handler=_list_handler,
            requires_context=True,
        ),
        RegisteredTool(
            name="read_file",
            description=(
                "Read UTF-8 text or extract .docx, .pdf, .xlsx and .pptx documents. "
                "PDF preserves page labels; XLSX includes sheets, coordinates, formulas and "
                "cached values without recalculation; "
                "PPTX includes slide text, tables and notes in presentation order. DOCX includes "
                "paragraphs, tables, notes, headers and footers. No OCR or image understanding. "
                "Use next_offset to continue bounded pages. Document offsets and size_bytes are "
                "extracted UTF-8 text bytes; "
                "source_size_bytes is the original file size. Check limitations in the result. "
                "Legacy .doc/.xls/.ppt, images and other binary formats are unsupported. "
                "Absolute paths, parent traversal and symbolic links are rejected."
            ),
            input_model=ReadFileInput,
            handler=_read_handler,
            requires_context=True,
        ),
        RegisteredTool(
            name="search_text",
            description=(
                "Find literal text in workspace UTF-8 files; return matching lines with byte "
                "offsets and bounded snippets. Hidden/dependency/build entries, links and binary "
                "files are skipped. Paging and scanning are bounded; refine path when truncated."
            ),
            input_model=SearchTextInput,
            handler=_search_handler,
            requires_context=True,
        ),
    ]
