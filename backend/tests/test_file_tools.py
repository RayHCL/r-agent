"""Native file tools: descriptor confinement, bounded output and cooperative cancellation."""

import asyncio
import errno
import json
import os
import threading
import time
from contextlib import contextmanager
from dataclasses import replace
from itertools import chain
from types import SimpleNamespace

import pytest

import app.file_access as access
import app.file_tools as files
from app.contracts import ToolCallPart
from app.errors import GatewayError
from app.tool_context import ToolContext
from app.tools import MAX_TOOL_OUTPUT_BYTES, ToolRegistry


def context(root):
    return ToolContext("local", "session", "run", "call", root.resolve())


async def execute(root, name, arguments, *, registry=None):
    registry = registry or ToolRegistry(files.file_tools())
    prepared = await registry.prepare(
        ToolCallPart(id="call", name=name, arguments=arguments), [name]
    )
    result = await registry.execute(prepared, context(root))
    assert len(result.result.content.encode("utf-8")) <= MAX_TOOL_OUTPUT_BYTES
    payload = json.loads(result.result.content)
    assert payload["ok"] == (result.error is None)
    return payload, result


def success(payload):
    assert payload["ok"] is True, payload
    return payload["data"]


def failure(payload, result, code, root):
    assert payload["ok"] is False
    assert payload["error"]["code"] == result.error.code == code
    assert payload["truncated"] is False
    assert str(root) not in result.result.content


async def test_list_paging_is_sorted_and_recursive_depth_is_explicit(tmp_path):
    for name in ("c.txt", "a.txt", "b.txt"):
        (tmp_path / name).write_text(name)
    first, _ = await execute(tmp_path, "list_files", {"limit": 1})
    assert success(first)["entries"] == [{"path": "a.txt", "type": "file", "size_bytes": 5}]
    assert first["truncated"] is True and first["data"]["next_cursor"] == 1
    second, _ = await execute(tmp_path, "list_files", {"limit": 1, "cursor": 1})
    assert success(second)["entries"][0]["path"] == "b.txt"
    final, _ = await execute(tmp_path, "list_files", {"limit": 1, "cursor": 2})
    assert success(final)["entries"][0]["path"] == "c.txt"
    assert final["data"]["next_cursor"] is None and not final["truncated"]
    (tmp_path / "directory").mkdir()
    (tmp_path / "directory" / "child.txt").write_text("child")
    shallow, _ = await execute(tmp_path, "list_files", {"recursive": True, "max_depth": 0})
    assert "depth_limit" in success(shallow)["truncation_reasons"]
    assert "directory/child.txt" not in [item["path"] for item in shallow["data"]["entries"]]
    deep, _ = await execute(tmp_path, "list_files", {"recursive": True})
    assert "directory/child.txt" in [item["path"] for item in success(deep)["entries"]]


async def test_common_dot_paths_are_normalized(tmp_path):
    (tmp_path / "directory").mkdir()
    (tmp_path / "directory" / "note.txt").write_text("needle")
    listed, _ = await execute(tmp_path, "list_files", {"path": "./directory/./"})
    assert success(listed)["path"] == "directory"
    read, _ = await execute(tmp_path, "read_file", {"path": "./directory/./note.txt"})
    assert success(read)["path"] == "directory/note.txt"
    searched, _ = await execute(
        tmp_path, "search_text", {"path": "./directory/.", "query": "needle"}
    )
    assert success(searched)["matches"][0]["path"] == "directory/note.txt"


async def test_hidden_and_dependency_children_are_excluded_but_explicit_reads_work(tmp_path):
    (tmp_path / "visible.txt").write_text("needle")
    for directory in (".git", ".venv", "node_modules", "__pycache__", "build"):
        (tmp_path / directory).mkdir()
        (tmp_path / directory / "hidden.txt").write_text("needle hidden")
    listed, _ = await execute(tmp_path, "list_files", {"recursive": True})
    assert [entry["path"] for entry in success(listed)["entries"]] == ["visible.txt"]
    assert listed["data"]["skipped"]["hidden"] == 2
    assert listed["data"]["skipped"]["excluded"] == 3
    assert listed["data"]["exclusions"]
    searched, _ = await execute(tmp_path, "search_text", {"query": "needle"})
    assert [match["path"] for match in success(searched)["matches"]] == ["visible.txt"]
    read, _ = await execute(tmp_path, "read_file", {"path": ".git/hidden.txt"})
    assert success(read)["content"] == "needle hidden"


async def test_read_utf8_pages_are_lossless_and_offsets_advance_on_character_boundaries(tmp_path):
    content = "a😀中文\n终点"
    (tmp_path / "unicode.txt").write_text(content, encoding="utf-8")
    offset = 0
    pieces = []
    while True:
        payload, _ = await execute(
            tmp_path,
            "read_file",
            {
                "path": "unicode.txt",
                "byte_offset": offset,
                "max_bytes": 4,
            },
        )
        data = success(payload)
        pieces.append(data["content"])
        assert data["bytes_read"] == len(data["content"].encode("utf-8")) <= 4
        if data["eof"]:
            assert data["next_offset"] is None and payload["truncated"] is False
            break
        assert data["next_offset"] > offset
        assert data["truncation_reasons"] == ["byte_limit"]
        offset = data["next_offset"]
    assert "".join(pieces) == content
    payload, result = await execute(
        tmp_path, "read_file", {"path": "unicode.txt", "byte_offset": 2}
    )
    failure(payload, result, "invalid_offset", tmp_path)


async def test_read_empty_eof_and_out_of_range_offsets(tmp_path):
    (tmp_path / "empty.txt").write_bytes(b"")
    payload, _ = await execute(tmp_path, "read_file", {"path": "empty.txt"})
    assert success(payload)["content"] == "" and payload["data"]["eof"]
    assert payload["data"]["next_offset"] is None
    payload, result = await execute(tmp_path, "read_file", {"path": "empty.txt", "byte_offset": 1})
    failure(payload, result, "invalid_offset", tmp_path)


async def test_read_output_budget_accounts_for_json_escaping_without_losing_bytes(tmp_path):
    content = '"' * 32768
    (tmp_path / "escaped.txt").write_text(content)
    first, _ = await execute(tmp_path, "read_file", {"path": "escaped.txt", "max_bytes": 32768})
    data = success(first)
    assert first["truncated"] and "output_limit" in data["truncation_reasons"]
    second, _ = await execute(
        tmp_path, "read_file", {"path": "escaped.txt", "byte_offset": data["next_offset"]}
    )
    assert data["content"] + success(second)["content"] == content


async def test_search_direct_file_literal_unicode_offsets_case_and_paging(tmp_path):
    text = "你好猫\nother 猫猫\ncat\nC.T\nc.t\n"
    (tmp_path / "unicode.txt").write_text(text, encoding="utf-8")
    first, _ = await execute(
        tmp_path, "search_text", {"path": "unicode.txt", "query": "猫", "limit": 1}
    )
    match = success(first)["matches"][0]
    assert (match["line"], match["column"], match["byte_offset"]) == (1, 3, 6)
    assert first["data"]["next_cursor"] == 1
    second, _ = await execute(
        tmp_path, "search_text", {"path": "unicode.txt", "query": "猫", "limit": 1, "cursor": 1}
    )
    match = success(second)["matches"][0]
    assert (match["line"], match["column"], match["byte_offset"]) == (2, 7, 16)
    assert second["data"]["next_cursor"] is None
    exact, _ = await execute(tmp_path, "search_text", {"path": "unicode.txt", "query": "c.t"})
    assert [match["line"] for match in success(exact)["matches"]] == [5]
    insensitive, _ = await execute(
        tmp_path, "search_text", {"path": "unicode.txt", "query": "c.t", "case_sensitive": False}
    )
    assert [match["line"] for match in success(insensitive)["matches"]] == [4, 5]


@pytest.mark.parametrize("raw", [b"\x00binary", b"\xff\xfe", b"unfinished\xe4\xb8"])
async def test_binary_files_are_rejected_directly_and_skipped_in_directory_search(tmp_path, raw):
    (tmp_path / "binary.bin").write_bytes(raw)
    for name, arguments in (
        ("read_file", {"path": "binary.bin"}),
        ("search_text", {"path": "binary.bin", "query": "binary"}),
    ):
        payload, result = await execute(tmp_path, name, arguments)
        failure(payload, result, "binary_file", tmp_path)
    (tmp_path / "text.txt").write_text("binary is mentioned")
    payload, _ = await execute(tmp_path, "search_text", {"query": "binary"})
    assert success(payload)["skipped"]["binary"] == 1
    assert [match["path"] for match in payload["data"]["matches"]] == ["text.txt"]


@pytest.mark.parametrize(
    "path",
    [
        "../outside",
        "inside/../../outside",
        "/etc/passwd",
        "a\\b",
        "C:/outside",
        "a\x00b",
        "dir//file",
    ],
)
@pytest.mark.parametrize("name", ["read_file", "list_files", "search_text"])
async def test_path_escape_and_ambiguous_paths_are_rejected(tmp_path, path, name):
    arguments = {"path": path, **({"query": "needle"} if name == "search_text" else {})}
    payload, result = await execute(tmp_path, name, arguments)
    failure(payload, result, "path_not_allowed", tmp_path)


async def test_missing_wrong_type_and_permission_errors_are_safe(tmp_path, monkeypatch):
    payload, result = await execute(tmp_path, "read_file", {"path": "missing.txt"})
    failure(payload, result, "file_not_found", tmp_path)
    (tmp_path / "private.txt").write_text("private")
    payload, result = await execute(tmp_path, "list_files", {"path": "private.txt"})
    failure(payload, result, "not_a_directory", tmp_path)
    payload, result = await execute(tmp_path, "read_file", {"path": "."})
    failure(payload, result, "not_a_file", tmp_path)
    original = access.os.stat

    def denied(path, *args, **kwargs):
        if path == "private.txt" and kwargs.get("dir_fd") is not None:
            raise PermissionError(errno.EACCES, "PRIVATE-RAW-EXCEPTION-DETAIL")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(access.os, "stat", denied)
    payload, result = await execute(tmp_path, "read_file", {"path": "private.txt"})
    failure(payload, result, "permission_denied", tmp_path)
    assert "PRIVATE-RAW-EXCEPTION" not in result.result.content
    searched, _ = await execute(tmp_path, "search_text", {"query": "private"})
    assert success(searched)["skipped"]["unreadable"] == 1
    assert "unreadable_entries" in searched["data"]["truncation_reasons"]


async def test_all_symlinks_are_rejected_and_traversal_never_enters_them(tmp_path):
    (tmp_path / "actual").mkdir()
    (tmp_path / "actual" / "note.txt").write_text("needle")
    (tmp_path / "link").symlink_to(tmp_path / "actual", target_is_directory=True)
    (tmp_path / "file-link").symlink_to(tmp_path / "actual" / "note.txt")
    for name, arguments in (
        ("read_file", {"path": "file-link"}),
        ("read_file", {"path": "link/note.txt"}),
        ("list_files", {"path": "link"}),
        ("search_text", {"path": "link", "query": "needle"}),
    ):
        payload, result = await execute(tmp_path, name, arguments)
        failure(payload, result, "path_not_allowed", tmp_path)
    listed, _ = await execute(tmp_path, "list_files", {"recursive": True})
    assert success(listed)["skipped"]["symlink"] == 2
    assert all(not entry["path"].startswith("link") for entry in listed["data"]["entries"])


async def test_symlink_swap_between_stat_and_open_cannot_escape(tmp_path, monkeypatch):
    outside = tmp_path.parent / f"outside-{tmp_path.name}.txt"
    outside.write_text("OUTSIDE-PRIVATE-CONTENT")
    target = tmp_path / "victim.txt"
    target.write_text("safe")
    original = access.os.open
    swapped = False

    def race(path, flags, *args, **kwargs):
        nonlocal swapped
        if path == "victim.txt" and kwargs.get("dir_fd") is not None and not swapped:
            swapped = True
            target.unlink()
            target.symlink_to(outside)
        return original(path, flags, *args, **kwargs)

    monkeypatch.setattr(access.os, "open", race)
    try:
        payload, result = await execute(tmp_path, "read_file", {"path": "victim.txt"})
        failure(payload, result, "path_not_allowed", tmp_path)
        assert "OUTSIDE-PRIVATE-CONTENT" not in result.result.content
    finally:
        outside.unlink()


async def test_fifo_is_not_opened_or_blocked_and_is_skipped_in_lists(tmp_path):
    os.mkfifo(tmp_path / "pipe")
    payload, result = await asyncio.wait_for(execute(tmp_path, "read_file", {"path": "pipe"}), 1)
    failure(payload, result, "unsupported_file", tmp_path)
    listed, _ = await execute(tmp_path, "list_files", {})
    assert success(listed)["entries"] == [] and listed["data"]["skipped"]["unsupported"] == 1


async def test_invalid_utf8_filename_is_skipped_without_breaking_envelope(tmp_path, monkeypatch):
    bad_path = os.fsencode(tmp_path) + b"/invalid-\xff.txt"
    try:
        descriptor = os.open(bad_path, os.O_CREAT | os.O_WRONLY, 0o600)
        os.close(descriptor)
    except OSError as exc:
        if exc.errno != errno.EILSEQ:
            raise
        # APFS rejects undecodable names on creation. Inject the same surrogateescape
        # DirEntry value returned by filesystems that permit arbitrary name bytes.
        original = access.os.scandir

        @contextmanager
        def with_undecodable_entry(directory):
            with original(directory) as entries:
                if isinstance(directory, int):
                    yield chain([SimpleNamespace(name="invalid-\udcff.txt")], entries)
                else:
                    yield entries

        monkeypatch.setattr(access.os, "scandir", with_undecodable_entry)
    (tmp_path / "ordinary.txt").write_text("needle")
    for name, arguments in (("list_files", {}), ("search_text", {"query": "needle"})):
        payload, _ = await execute(tmp_path, name, arguments)
        assert success(payload)["skipped"]["unsupported"] == 1


async def test_scan_entry_file_and_byte_limits_are_hard_bounds(tmp_path, monkeypatch):
    for index in range(6):
        (tmp_path / f"file-{index}.txt").write_text("needle " * 20)
    monkeypatch.setattr(access, "MAX_SCAN_ENTRIES", 3)
    listed, _ = await execute(tmp_path, "list_files", {"limit": 500})
    assert success(listed)["scanned_entries"] == 3
    assert "scan_limit" in listed["data"]["truncation_reasons"]
    monkeypatch.setattr(access, "MAX_SCAN_ENTRIES", 5000)
    monkeypatch.setattr(files, "MAX_SEARCH_FILES", 2)
    searched, _ = await execute(tmp_path, "search_text", {"query": "needle"})
    assert success(searched)["scanned_files"] == 2
    assert "file_count_limit" in searched["data"]["truncation_reasons"]
    monkeypatch.setattr(files, "MAX_SEARCH_FILES", 1000)
    monkeypatch.setattr(files, "MAX_SEARCH_BYTES", 32)
    searched, _ = await execute(tmp_path, "search_text", {"query": "needle"})
    assert success(searched)["scanned_bytes"] <= 32
    assert "byte_scan_limit" in searched["data"]["truncation_reasons"]


async def test_very_long_utf8_line_and_large_file_report_scan_and_snippet_truncation(tmp_path):
    text = "开头" + "中文" * 200000 + "UNSCANNED_END"
    (tmp_path / "long.txt").write_text(text, encoding="utf-8")
    payload, _ = await execute(tmp_path, "search_text", {"path": "long.txt", "query": "开头"})
    data = success(payload)
    assert data["matches"][0]["text"].startswith("开头")
    assert data["matches"][0]["text_truncated"]
    assert set(data["truncation_reasons"]) == {"file_size_limit", "snippet_limit"}
    assert data["scanned_bytes"] == files.MAX_SEARCH_FILE_BYTES
    assert len(data["matches"][0]["text"].encode()) <= files.MAX_SNIPPET_BYTES
    assert "\ufffd" not in data["matches"][0]["text"]


async def test_list_and_search_results_fit_envelope_budget_and_offer_continuation(tmp_path):
    for index in range(360):
        (tmp_path / (f"{index:03d}-" + "x" * 180 + ".txt")).write_text("needle")
    listed, _ = await execute(tmp_path, "list_files", {"limit": 500})
    assert "output_limit" in success(listed)["truncation_reasons"]
    assert 0 < listed["data"]["next_cursor"] < 360
    (tmp_path / "long-lines.txt").write_text(("needle " + "文" * 900 + "\n") * 100)
    searched, _ = await execute(
        tmp_path, "search_text", {"path": "long-lines.txt", "query": "needle", "limit": 200}
    )
    assert "output_limit" in success(searched)["truncation_reasons"]
    assert 0 < searched["data"]["next_cursor"] < 100


@pytest.mark.parametrize(
    "name,arguments",
    [
        ("list_files", {"limit": 0}),
        ("list_files", {"max_depth": 9}),
        ("read_file", {"path": "a", "max_bytes": 3}),
        ("search_text", {"query": ""}),
        ("search_text", {"query": "a\nb"}),
        ("search_text", {"query": "\ud800"}),
        ("search_text", {"query": "a", "regex": True}),
    ],
)
async def test_argument_schemas_bound_work_and_forbid_unknown_options(name, arguments):
    registry = ToolRegistry(files.file_tools())
    with pytest.raises(GatewayError) as failure:
        await registry.prepare(ToolCallPart(id="call", name=name, arguments=arguments), [name])
    assert failure.value.detail.code == "invalid_tool_arguments"


async def test_cancellation_drains_worker_even_when_cancelled_again(tmp_path, monkeypatch):
    started, observed, release, finished = (threading.Event() for _ in range(4))
    thread_ids = []

    def blocked(arguments, execution_context):
        thread_ids.append(threading.get_ident())
        started.set()
        try:
            while True:
                try:
                    execution_context.check_cancelled()
                except asyncio.CancelledError:
                    observed.set()
                    release.wait(2)
                    raise
                time.sleep(0.001)
        finally:
            finished.set()

    monkeypatch.setattr(files, "_search_text", blocked)
    task = asyncio.create_task(
        files._search_handler(files.SearchTextInput(query="needle"), context(tmp_path))
    )
    assert await asyncio.to_thread(started.wait, 1)
    # The event loop remains responsive while file work occupies a separate thread.
    await asyncio.wait_for(asyncio.sleep(0), 0.1)
    assert thread_ids != [threading.get_ident()]
    task.cancel()
    assert await asyncio.to_thread(observed.wait, 1)
    task.cancel()
    await asyncio.sleep(0)
    assert not task.done() and not finished.is_set()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 1)
    assert finished.is_set()


async def test_timeout_signals_and_joins_worker_before_returning_error(tmp_path, monkeypatch):
    finished = threading.Event()

    def blocked(arguments, execution_context):
        try:
            while True:
                execution_context.check_cancelled()
                time.sleep(0.001)
        finally:
            finished.set()

    monkeypatch.setattr(files, "_search_text", blocked)
    tool = next(tool for tool in files.file_tools() if tool.name == "search_text")
    registry = ToolRegistry([replace(tool, timeout_seconds=0.02)])
    payload, result = await execute(tmp_path, "search_text", {"query": "needle"}, registry=registry)
    failure(payload, result, "tool_timeout", tmp_path)
    assert finished.is_set()


async def test_cancelled_context_does_not_start_a_worker(tmp_path, monkeypatch):
    called = []
    monkeypatch.setattr(files, "_search_text", lambda *_: called.append(True))
    execution_context = context(tmp_path)
    execution_context.cancel()
    with pytest.raises(asyncio.CancelledError):
        await files._search_handler(files.SearchTextInput(query="needle"), execution_context)
    assert called == []
