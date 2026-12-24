"""Descriptor-relative, no-symlink workspace access for bounded read-only tools."""

from __future__ import annotations

import errno
import os
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field

from app.tool_context import ToolContext
from app.tools import ToolFailure

MAX_SCAN_ENTRIES = 5000
MAX_PATH_LENGTH = 4096
EXCLUDED_DIRECTORIES = frozenset({"node_modules", "__pycache__", "venv", "env", "dist", "build"})
EXCLUSIONS = [
    "Hidden child entries (names beginning with '.').",
    "Directories: node_modules, __pycache__, venv, env, dist, build.",
    "Symbolic links and non-regular files are never followed or read.",
]
DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK


def relative_parts(path: str) -> tuple[str, ...]:
    if (
        not path
        or len(path) > MAX_PATH_LENGTH
        or path.startswith("/")
        or "\\" in path
        or ":" in path
        or any(ord(char) < 32 or ord(char) == 127 for char in path)
    ):
        raise ToolFailure(
            "path_not_allowed", "Use a workspace-relative path without parent traversal."
        )
    try:
        path.encode("utf-8")
    except UnicodeError:
        raise ToolFailure(
            "path_not_allowed", "The path must contain valid UTF-8 characters."
        ) from None
    if path == ".":
        return ()
    parts = tuple(path.removesuffix("/").split("/"))
    if any(part in {"", ".."} for part in parts):
        raise ToolFailure(
            "path_not_allowed", "Use a workspace-relative path without parent traversal."
        )
    return tuple(part for part in parts if part != ".")


def relative_name(parts: tuple[str, ...]) -> str:
    return "/".join(parts) if parts else "."


def access_error(exc: OSError) -> ToolFailure:
    if exc.errno in {errno.EACCES, errno.EPERM}:
        return ToolFailure("permission_denied", "The workspace entry cannot be accessed.")
    if exc.errno == errno.ENOENT:
        return ToolFailure("file_not_found", "The requested workspace entry does not exist.")
    if exc.errno == errno.ENOTDIR:
        return ToolFailure("not_a_directory", "An entry in the requested path is not a directory.")
    if exc.errno in {errno.ELOOP, errno.ENAMETOOLONG, errno.EINVAL}:
        return ToolFailure("path_not_allowed", "The requested path is not allowed.")
    return ToolFailure(
        "file_access_error", "The workspace entry could not be read.", retryable=True
    )


def open_child(parent: int, name: str, context: ToolContext, *, directory: bool = False) -> int:
    context.check_cancelled()
    descriptor = None
    try:
        before = os.stat(name, dir_fd=parent, follow_symlinks=False)
        if stat.S_ISLNK(before.st_mode):
            raise ToolFailure("path_not_allowed", "Symbolic links are not allowed.")
        if directory and not stat.S_ISDIR(before.st_mode):
            raise ToolFailure("not_a_directory", "The requested entry is not a directory.")
        if not (stat.S_ISREG(before.st_mode) or stat.S_ISDIR(before.st_mode)):
            raise ToolFailure(
                "unsupported_file", "Only ordinary files and directories are supported."
            )
        descriptor = os.open(name, DIRECTORY_FLAGS if directory else FILE_FLAGS, dir_fd=parent)
        opened = os.fstat(descriptor)
        if not (stat.S_ISREG(opened.st_mode) or stat.S_ISDIR(opened.st_mode)):
            raise ToolFailure(
                "unsupported_file", "Only ordinary files and directories are supported."
            )
        if directory and not stat.S_ISDIR(opened.st_mode):
            raise ToolFailure("not_a_directory", "The requested entry is not a directory.")
        context.check_cancelled()
        return descriptor
    except BaseException as exc:
        if descriptor is not None:
            os.close(descriptor)
        if isinstance(exc, OSError):
            raise access_error(exc) from None
        raise


class Workspace:
    def __init__(self, context: ToolContext):
        self.context = context
        self.fd: int | None = None

    def __enter__(self):
        self.context.check_cancelled()
        descriptor = None
        try:
            # Walk the trusted absolute root too: its parents must not silently
            # turn into symlinks between configuration and execution.
            descriptor = os.open("/", DIRECTORY_FLAGS)
            for part in self.context.workspace_root.parts[1:]:
                child = open_child(descriptor, part, self.context, directory=True)
                os.close(descriptor)
                descriptor = child
            self.fd = descriptor
            return self
        except BaseException as exc:
            if descriptor is not None:
                os.close(descriptor)
            if isinstance(exc, OSError):
                raise access_error(exc) from None
            raise

    def __exit__(self, *args):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None

    @contextmanager
    def open(self, parts: tuple[str, ...], *, directory: bool = False) -> Iterator[int]:
        self.context.check_cancelled()
        descriptor = os.dup(self.fd)
        try:
            for index, part in enumerate(parts):
                child = open_child(
                    descriptor,
                    part,
                    self.context,
                    directory=directory or index < len(parts) - 1,
                )
                os.close(descriptor)
                descriptor = child
            yield descriptor
        finally:
            os.close(descriptor)


@dataclass
class ScanState:
    scanned_entries: int = 0
    scanned_files: int = 0
    scanned_bytes: int = 0
    skipped: dict[str, int] = field(
        default_factory=lambda: {
            "hidden": 0,
            "excluded": 0,
            "symlink": 0,
            "unsupported": 0,
            "unreadable": 0,
            "binary": 0,
        }
    )
    reasons: list[str] = field(default_factory=list)

    def reason(self, name: str):
        if name not in self.reasons:
            self.reasons.append(name)

    def skip_error(self, exc: ToolFailure):
        if exc.code == "path_not_allowed":
            self.skipped["symlink"] += 1
        elif exc.code == "unsupported_file":
            self.skipped["unsupported"] += 1
        else:
            self.skipped["unreadable"] += 1
            self.reason("unreadable_entries")


def walk_entries(
    directory: int,
    base: tuple[str, ...],
    context: ToolContext,
    state: ScanState,
    *,
    recursive: bool,
    max_depth: int,
    depth: int = 0,
) -> Iterator[tuple[tuple[str, ...], os.stat_result]]:
    """Deterministic traversal of a bounded prefix; no entry follows a symlink."""
    context.check_cancelled()
    entries = []
    try:
        with os.scandir(directory) as iterator:
            for entry in iterator:
                context.check_cancelled()
                if state.scanned_entries >= MAX_SCAN_ENTRIES:
                    state.reason("scan_limit")
                    break
                state.scanned_entries += 1
                if entry.name.startswith("."):
                    state.skipped["hidden"] += 1
                    continue
                parts = (*base, entry.name)
                try:
                    relative_parts(relative_name(parts))
                    info = entry.stat(follow_symlinks=False)
                except ToolFailure:
                    state.skipped["unsupported"] += 1
                    continue
                except OSError:
                    state.skipped["unreadable"] += 1
                    state.reason("unreadable_entries")
                    continue
                if stat.S_ISLNK(info.st_mode):
                    state.skipped["symlink"] += 1
                elif not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
                    state.skipped["unsupported"] += 1
                elif stat.S_ISDIR(info.st_mode) and entry.name in EXCLUDED_DIRECTORIES:
                    state.skipped["excluded"] += 1
                else:
                    entries.append((parts, info))
    except OSError as exc:
        raise access_error(exc) from None
    for parts, info in sorted(entries, key=lambda item: item[0][-1]):
        context.check_cancelled()
        yield parts, info
        if not recursive or not stat.S_ISDIR(info.st_mode):
            continue
        if depth >= max_depth:
            state.reason("depth_limit")
            continue
        if state.scanned_entries >= MAX_SCAN_ENTRIES:
            state.reason("scan_limit")
            continue
        try:
            child = open_child(directory, parts[-1], context, directory=True)
            try:
                yield from walk_entries(
                    child,
                    parts,
                    context,
                    state,
                    recursive=True,
                    max_depth=max_depth,
                    depth=depth + 1,
                )
            finally:
                os.close(child)
        except ToolFailure as exc:
            state.skip_error(exc)
