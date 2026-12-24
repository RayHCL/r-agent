"""Trusted, per-call execution context; never supplied by the model or exposed as arguments."""

import asyncio
from dataclasses import dataclass, field
from pathlib import Path
from threading import Event


@dataclass(frozen=True, slots=True)
class ToolContext:
    owner_id: str
    session_id: str
    run_id: str
    tool_call_id: str
    workspace_root: Path
    _cancelled: Event = field(default_factory=Event, init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        if not isinstance(self.workspace_root, Path) or not self.workspace_root.is_absolute():
            raise ValueError("ToolContext workspace_root must be an absolute Path")
        if any(
            not isinstance(value, str) or not value
            for value in (self.owner_id, self.session_id, self.run_id, self.tool_call_id)
        ):
            raise ValueError("ToolContext requires non-empty execution identifiers")

    def cancel(self) -> None:
        """Signal cooperative workers, including those running outside the event loop."""
        self._cancelled.set()

    def check_cancelled(self) -> None:
        if self._cancelled.is_set():
            raise asyncio.CancelledError
