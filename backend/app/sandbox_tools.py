"""Public file-tool schemas with execution delegated exclusively to a sandbox."""

from dataclasses import replace
from typing import Protocol

from app.file_tools import file_tools
from app.tool_context import ToolContext
from app.tools import RegisteredTool, ToolFailure, ToolOutput

FILE_TOOL_NAMES = frozenset({"list_files", "read_file", "search_text", "ocr_file"})


class SandboxBackend(Protocol):
    async def execute(self, name: str, arguments: dict, context: ToolContext) -> ToolOutput: ...
    async def release_run(self, run_id: str) -> None: ...
    async def close(self) -> None: ...
    def snapshot(self) -> dict: ...


def sandbox_file_tools(
    backend: SandboxBackend | None, *, timeout_seconds: float = 80
) -> list[RegisteredTool]:
    result = []
    for tool in file_tools():

        async def execute(arguments, context, name=tool.name):
            if backend is None:
                raise ToolFailure(
                    "sandbox_unavailable", "The sandbox service is unavailable.", retryable=True
                )
            return await backend.execute(name, arguments.model_dump(mode="json"), context)

        result.append(
            replace(tool, handler=execute, timeout_seconds=timeout_seconds, version="sandbox-1")
        )
    return result
