"""Stable, server-owned Session directories, independent of sandbox lifetimes."""

import hashlib
import os
import re
from pathlib import Path

from app.errors import GatewayError

DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


class SessionWorkspaces:
    def __init__(self, root: Path):
        if not root.is_absolute():
            raise ValueError("Session workspace root must be absolute")
        self.root = root

    def path_for(self, owner_id: str, session_id: str) -> Path:
        # These identifiers are server-owned, but reject separators even for internal callers.
        if not owner_id or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", session_id):
            raise GatewayError("workspace_unavailable", "The session workspace is unavailable.")
        owner_key = hashlib.sha256(owner_id.encode("utf-8")).hexdigest()
        return self.root / "sessions" / owner_key / session_id

    def ensure(self, owner_id: str, session_id: str) -> Path:
        path = self.path_for(owner_id, session_id)
        descriptor = None
        try:
            # Walk the configured root without following links, including after startup.
            descriptor = os.open("/", DIRECTORY_FLAGS)
            for part in self.root.parts[1:]:
                child = os.open(part, DIRECTORY_FLAGS, dir_fd=descriptor)
                os.close(descriptor)
                descriptor = child
            for part in path.relative_to(self.root).parts:
                try:
                    os.mkdir(part, mode=0o700, dir_fd=descriptor)
                except FileExistsError:
                    pass
                child = os.open(part, DIRECTORY_FLAGS, dir_fd=descriptor)
                os.close(descriptor)
                descriptor = child
        except OSError:
            raise GatewayError(
                "workspace_unavailable", "The session workspace is unavailable.", 503
            ) from None
        finally:
            if descriptor is not None:
                os.close(descriptor)
        return path
