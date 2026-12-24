"""Exercise the exact bounded worker protocol outside the API process."""

import base64
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from app import sandbox_worker
from app.tools import MAX_TOOL_OUTPUT_BYTES, ToolOutput


def encoded(value) -> str:
    return base64.b64encode(json.dumps(value, ensure_ascii=False).encode()).decode("ascii")


def invoke(tmp_path, tool: str, arguments: dict) -> dict:
    # The root override is a private Python test hook, never a CLI argument.
    # -I matches production and exercises imports without trusting the workspace.
    completed = subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            "import sys; from pathlib import Path; "
            "from app.sandbox_worker import _execute, _serialize; "
            "print(_serialize(_execute(sys.argv[1], sys.argv[2], Path(sys.argv[3]))))",
            tool,
            encoded(arguments),
            str(tmp_path.resolve()),
        ],
        cwd=tmp_path,
        capture_output=True,
        timeout=10,
        check=True,
    )
    assert completed.stderr == b""
    assert len(completed.stdout) <= MAX_TOOL_OUTPUT_BYTES
    assert len(completed.stdout.splitlines()) == 1
    return json.loads(completed.stdout)


def test_worker_runs_all_three_file_tools_and_preserves_unicode(tmp_path):
    (tmp_path / "notes.txt").write_text("hello 沙箱\nneedle\n", encoding="utf-8")
    listing = invoke(tmp_path, "list_files", {})
    assert listing["ok"] is True
    assert listing["truncated"] is False
    assert listing["data"]["entries"][0]["path"] == "notes.txt"

    reading = invoke(tmp_path, "read_file", {"path": "notes.txt"})
    assert reading["ok"] is True
    assert reading["data"]["content"] == "hello 沙箱\nneedle\n"
    searching = invoke(tmp_path, "search_text", {"query": "needle"})
    assert searching["ok"] is True
    assert searching["data"]["matches"][0]["path"] == "notes.txt"
    assert searching["data"]["matches"][0]["line"] == 2


def test_worker_truncation_can_continue_on_utf8_boundary(tmp_path):
    (tmp_path / "text.txt").write_text("一二三四五", encoding="utf-8")
    result = invoke(tmp_path, "read_file", {"path": "text.txt", "max_bytes": 4})
    assert result["ok"] is True and result["truncated"] is True
    assert result["data"]["content"] == "一"
    assert result["data"]["next_offset"] == 3
    next_page = invoke(tmp_path, "read_file", {"path": "text.txt", "byte_offset": 3})
    assert next_page["data"]["content"] == "二三四五"
    assert next_page["truncated"] is False


@pytest.mark.parametrize("path", ["../secret.txt", "/etc/passwd", "folder/../../secret.txt"])
def test_worker_rejects_paths_outside_mounted_workspace(tmp_path, path):
    result = invoke(tmp_path, "read_file", {"path": path})
    assert result == {
        "ok": False,
        "error": {
            "code": "path_not_allowed",
            "message": "Use a workspace-relative path without parent traversal.",
            "retryable": False,
        },
        "truncated": False,
    }


def test_worker_rejects_symlinks_and_keeps_file_contents_private(tmp_path):
    outside = tmp_path.parent / "worker-private.txt"
    outside.write_text("not visible")
    (tmp_path / "link").symlink_to(outside)
    result = invoke(tmp_path, "read_file", {"path": "link"})
    assert result["error"]["code"] == "path_not_allowed"
    assert "not visible" not in json.dumps(result)
    assert str(outside) not in json.dumps(result)


@pytest.mark.parametrize(
    ("tool", "value", "code"),
    [
        ("exec", {}, "tool_not_allowed"),
        ("read_file", {}, "invalid_arguments"),
        ("read_file", {"path": "file", "workspace_root": "/"}, "invalid_arguments"),
        ("list_files", {"limit": "10"}, "invalid_arguments"),
        ("list_files", [], "invalid_arguments"),
        ("search_text", {"query": "x\ny"}, "invalid_arguments"),
        ("read_file", {"path": "missing"}, "file_not_found"),
    ],
)
def test_worker_returns_structured_safe_errors(tmp_path, tool, value, code):
    result = sandbox_worker._execute(tool, encoded(value), tmp_path.resolve())
    assert result["ok"] is False
    assert result["error"]["code"] == code
    assert set(result["error"]) == {"code", "message", "retryable"}


@pytest.mark.parametrize(
    "payload",
    [
        "not base64",
        "@@@=",
        base64.b64encode(b"\xff").decode(),
        base64.b64encode(b"{").decode(),
        base64.b64encode(b'{"limit":NaN}').decode(),
        base64.b64encode(b"[" * 2000 + b"]" * 2000).decode(),
        base64.b64encode(b" " * (sandbox_worker.MAX_ARGUMENT_BYTES + 1)).decode(),
    ],
)
def test_worker_bounds_and_validates_wire_arguments(tmp_path, payload):
    result = sandbox_worker._execute("list_files", payload, tmp_path.resolve())
    assert result["error"]["code"] == "invalid_arguments"


def test_worker_does_not_expose_unexpected_exception_text(tmp_path, monkeypatch):
    def fail(*args):
        raise RuntimeError("API_KEY=secret /private/path")

    monkeypatch.setitem(sandbox_worker._TOOLS, "read_file", (sandbox_worker.ReadFileInput, fail))
    result = sandbox_worker._execute("read_file", encoded({"path": "x"}), tmp_path.resolve())
    assert result["error"]["code"] == "tool_execution_failed"
    assert "secret" not in json.dumps(result)


@pytest.mark.parametrize(
    ("data", "code"),
    [
        ({"text": "x" * MAX_TOOL_OUTPUT_BYTES}, "tool_output_too_large"),
        ({"number": float("inf")}, "invalid_tool_output"),
        ({"text": "\ud800"}, "invalid_tool_output"),
    ],
)
def test_worker_result_guard_preserves_a_bounded_json_envelope(tmp_path, monkeypatch, data, code):
    monkeypatch.setitem(
        sandbox_worker._TOOLS,
        "list_files",
        (sandbox_worker.ListFilesInput, lambda *_: ToolOutput(data=data)),
    )
    output = sandbox_worker._serialize(
        sandbox_worker._execute("list_files", encoded({}), tmp_path.resolve())
    )
    assert len(output.encode()) + 1 <= MAX_TOOL_OUTPUT_BYTES
    assert json.loads(output)["error"]["code"] == code


def test_cli_has_no_workspace_argument_and_always_uses_mount_path(monkeypatch, capsys):
    calls = []

    def execute(tool, arguments, root):
        calls.append((tool, arguments, root))
        return {"ok": True, "data": {}, "truncated": False}

    monkeypatch.setattr(sandbox_worker, "_execute", execute)
    monkeypatch.setenv("R_AGENT_WORKSPACE_ROOT", "/host-secret")
    assert sandbox_worker.main(["list_files", encoded({})]) == 0
    assert calls[0][2] == Path("/workspace")
    assert json.loads(capsys.readouterr().out)["ok"] is True
    sandbox_worker.main(["list_files", encoded({}), "/host-secret"])
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "invalid_arguments"
    assert len(calls) == 1


def test_isolated_python_ignores_workspace_module_and_pythonpath(tmp_path, monkeypatch):
    evil = tmp_path / "app"
    evil.mkdir()
    (evil / "__init__.py").write_text("raise RuntimeError('workspace code executed')")
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))
    result = subprocess.run(
        [sys.executable, "-I", "-m", "app.sandbox_worker", "exec", encoded({})],
        cwd=tmp_path,
        env=os.environ.copy(),
        capture_output=True,
        timeout=10,
        check=True,
    )
    assert result.stderr == b""
    assert json.loads(result.stdout)["error"]["code"] == "tool_not_allowed"


def test_ocr_cli_keeps_python_and_native_progress_out_of_json_channel():
    source = """
import os
from app import sandbox_worker
from app.tools import ToolOutput
def recognize(*args):
    print('python progress')
    os.write(1, b'native progress\\n')
    return ToolOutput({'content': 'recognized'})
sandbox_worker._TOOLS['ocr_file'] = (sandbox_worker.OCRInput, recognize)
sandbox_worker.main(['ocr_file', 'eyJwYXRoIjoicC5wbmcifQ==', 'eyJlbmFibGVkIjp0cnVlfQ=='])
"""
    result = subprocess.run(
        [sys.executable, "-I", "-c", source], capture_output=True, timeout=10, check=True
    )
    assert json.loads(result.stdout)["data"]["content"] == "recognized"
    assert b"native progress" in result.stderr and b"python progress" in result.stderr
