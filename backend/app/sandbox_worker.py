"""One bounded file-tool invocation inside an OpenSandbox execution environment.

The CLI receives only a tool name and base64-encoded JSON arguments. The workspace
is fixed at /workspace; the trusted server mounts exactly one session there.
"""

import base64
import binascii
import json
import os
import sys
from contextlib import contextmanager, redirect_stdout
from pathlib import Path

from pydantic import ValidationError

from app.file_tools import (
    ListFilesInput,
    ReadFileInput,
    SearchTextInput,
    _list_files,
    _read_file,
    _search_text,
)
from app.ocr_config import OCRConfig
from app.ocr_tools import OCRInput, _ocr_file
from app.tool_context import ToolContext
from app.tools import MAX_TOOL_OUTPUT_BYTES, ToolFailure, ToolOutput

WORKSPACE_ROOT = Path("/workspace")
MAX_ARGUMENT_BYTES = 16 * 1024
_TOOLS = {
    "list_files": (ListFilesInput, _list_files),
    "read_file": (ReadFileInput, _read_file),
    "search_text": (SearchTextInput, _search_text),
    "ocr_file": (OCRInput, _ocr_file),
}


def _failure(code: str, message: str, retryable: bool = False) -> dict:
    return {
        "ok": False,
        "error": {"code": code, "message": message, "retryable": retryable},
        "truncated": False,
    }


def _reject_constant(value: str) -> None:
    raise ValueError("JSON constants must be finite")


def _execute(
    tool: str, arguments: str, workspace_root: Path, ocr_config: str | None = None
) -> dict:
    """The path argument is internal, enabling tests without a host /workspace."""
    if tool not in _TOOLS:
        return _failure("tool_not_allowed", "The requested sandbox tool is not allowed.")
    try:
        # Bound both encoded and decoded input before decoding/parsing user text.
        if len(arguments) > 4 * ((MAX_ARGUMENT_BYTES + 2) // 3):
            raise ValueError("Arguments exceed the input budget")
        raw = base64.b64decode(arguments, validate=True)
        if len(raw) > MAX_ARGUMENT_BYTES:
            raise ValueError("Arguments exceed the input budget")
        values = json.loads(raw.decode("utf-8"), parse_constant=_reject_constant)
        model, handler = _TOOLS[tool]
        parsed = model.model_validate(values)
        config = OCRConfig(enabled=False)
        if tool == "ocr_file" and ocr_config is not None:
            if len(ocr_config) > 4096:
                raise ValueError("OCR config exceeds input budget")
            config = OCRConfig.model_validate_json(base64.b64decode(ocr_config, validate=True))
    except (ValueError, TypeError, binascii.Error, UnicodeError, ValidationError, RecursionError):
        return _failure("invalid_arguments", "The sandbox tool arguments are invalid.")

    # These identifiers are never taken from model arguments. The worker does
    # not need the host's owner/run identifiers, credentials, or database.
    context = ToolContext(
        owner_id="sandbox",
        session_id="mounted-session",
        run_id="sandbox-run",
        tool_call_id="sandbox-call",
        workspace_root=workspace_root,
    )
    try:
        if tool == "ocr_file":
            # Inference libraries may print startup/progress messages. stdout is protocol-only.
            with redirect_stdout(sys.stderr):
                result = handler(parsed, context, config)
        else:
            result = handler(parsed, context)
        if not isinstance(result, ToolOutput):
            raise TypeError("Invalid native tool result")
        return {"ok": True, "data": result.data, "truncated": result.truncated}
    except ToolFailure as exc:
        return _failure(exc.detail.code, exc.detail.message, exc.detail.retryable)
    except Exception:
        return _failure("tool_execution_failed", "The sandbox tool could not complete.")


def _serialize(result: dict) -> str:
    try:
        output = json.dumps(result, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        # Account for the terminating newline in the command output budget.
        if len(output.encode("utf-8")) + 1 > MAX_TOOL_OUTPUT_BYTES:
            return json.dumps(
                _failure("tool_output_too_large", "The sandbox tool output exceeded its limit."),
                separators=(",", ":"),
            )
        return output
    except (TypeError, ValueError, UnicodeError):
        return json.dumps(
            _failure("invalid_tool_output", "The sandbox tool produced an invalid result."),
            separators=(",", ":"),
        )


@contextmanager
def _native_logs_to_stderr():
    """Keep native inference progress off the CLI's JSON channel as well as Python prints."""
    sys.stdout.flush()
    original = os.dup(1)
    try:
        os.dup2(2, 1)
        yield
    finally:
        sys.stdout.flush()
        os.dup2(original, 1)
        os.close(original)


def main(argv: list[str] | None = None) -> int:
    arguments = sys.argv[1:] if argv is None else argv
    if len(arguments) == 3 and arguments[0] == "ocr_file":
        with _native_logs_to_stderr():
            result = _execute(arguments[0], arguments[1], WORKSPACE_ROOT, arguments[2])
    elif len(arguments) != 2:
        result = _failure("invalid_arguments", "A tool name and encoded arguments are required.")
    else:
        result = _execute(arguments[0], arguments[1], WORKSPACE_ROOT)
    # Tool errors are ordinary structured results; process failure means the
    # adapter cannot trust the worker protocol at all.
    print(_serialize(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
