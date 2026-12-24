"""Single-process SQLite persistence with atomic messages, state and event commits.

All SQLite operations run on a worker thread and are serialized for the connection.
Cancellation waits for an in-flight transaction, so callers never race cleanup against
an unknown commit. A lifetime file lock prevents a second executor from recovering
the same database while the first is still alive.
"""

import asyncio
import base64
import binascii
import fcntl
import json
import os
import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TypeVar
from uuid import uuid4

from app.attachment_context import with_attachment_context
from app.continuations import HistoryEntry
from app.contracts import Message, ModelOutput, TextDelta, ToolCallDelta, ToolResultPart, Usage
from app.session_contracts import (
    MAX_SESSION_FILE_BYTES,
    MAX_SESSION_FILES,
    SandboxStatusEvent,
    SessionFileRecord,
)
from app.session_library import message_text, search_snippet, searchable_text

T = TypeVar("T")
ACTIVE = {"queued", "running", "cancelling"}
TERMINAL = {"completed", "failed", "cancelled", "interrupted"}
USAGE_KEYS = ("input_tokens", "output_tokens", "total_tokens")


class PersistenceError(Exception):
    """Only sanitized error details may leave the persistence boundary."""

    def __init__(
        self,
        code: str,
        message: str,
        status: int = 409,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.details = details
        self.retryable = code == "storage_unavailable"


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _duration(started: str | None, ended: str) -> int:
    if started is None:
        return 0
    return max(
        0,
        int(
            (datetime.fromisoformat(ended) - datetime.fromisoformat(started)).total_seconds() * 1000
        ),
    )


def _id(prefix: str) -> str:
    return f"{prefix}_{uuid4().hex}"


def _dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _cursor(scope: list[str], timestamp: str, item_id: str) -> str:
    return (
        base64.urlsafe_b64encode(_dump([scope, timestamp, item_id]).encode()).decode().rstrip("=")
    )


def _parse_cursor(value: str | None, scope: list[str]) -> tuple[str, str] | None:
    if value is None:
        return None
    try:
        raw = json.loads(
            base64.b64decode(value + "=" * (-len(value) % 4), altchars=b"-_", validate=True)
        )
        if (
            not isinstance(raw, list)
            or len(raw) != 3
            or raw[0] != scope
            or not isinstance(raw[1], str)
            or not isinstance(raw[2], str)
        ):
            raise ValueError
        datetime.fromisoformat(raw[1])
        return raw[1], raw[2]
    except (ValueError, TypeError, binascii.Error, UnicodeDecodeError):
        raise PersistenceError(
            "invalid_request", "The pagination cursor is invalid.", 422
        ) from None


SCHEMA = (
    """CREATE TABLE sessions (
        id TEXT PRIMARY KEY,
        owner_id TEXT NOT NULL,
        title TEXT NOT NULL,
        status TEXT NOT NULL CHECK(status IN ('active','archived')),
        last_message_sequence INTEGER NOT NULL DEFAULT 0 CHECK(last_message_sequence >= 0),
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )""",
    "CREATE INDEX sessions_owner_order ON sessions(owner_id,status,updated_at DESC,id DESC)",
    """CREATE TABLE runs (
        id TEXT PRIMARY KEY,
        session_id TEXT NOT NULL REFERENCES sessions(id),
        status TEXT NOT NULL CHECK(status IN
            ('queued','running','cancelling','completed','failed','cancelled','interrupted')),
        idempotency_key TEXT NOT NULL,
        fingerprint TEXT NOT NULL,
        created_at TEXT NOT NULL,
        input_message_id TEXT NOT NULL,
        output_message_id TEXT,
        data TEXT NOT NULL,
        snapshot TEXT NOT NULL,
        state TEXT NOT NULL,
        UNIQUE(id,session_id),
        UNIQUE(session_id,idempotency_key),
        FOREIGN KEY(input_message_id,id,session_id) REFERENCES messages(id,run_id,session_id)
            DEFERRABLE INITIALLY DEFERRED,
        FOREIGN KEY(output_message_id,id,session_id) REFERENCES messages(id,run_id,session_id)
            DEFERRABLE INITIALLY DEFERRED
    )""",
    """CREATE UNIQUE INDEX one_active_run_per_session ON runs(session_id)
        WHERE status IN ('queued','running','cancelling')""",
    "CREATE INDEX runs_session_order ON runs(session_id,created_at DESC,id DESC)",
    """CREATE TABLE messages (
        id TEXT PRIMARY KEY,
        session_id TEXT NOT NULL REFERENCES sessions(id),
        run_id TEXT NOT NULL,
        sequence INTEGER NOT NULL CHECK(sequence >= 1),
        context_eligible INTEGER NOT NULL CHECK(context_eligible IN (0,1)),
        data TEXT NOT NULL,
        UNIQUE(session_id,sequence),
        UNIQUE(id,run_id,session_id),
        FOREIGN KEY(run_id,session_id) REFERENCES runs(id,session_id)
    )""",
    "CREATE INDEX messages_run_order ON messages(run_id,sequence)",
    """CREATE TABLE run_events (
        run_id TEXT NOT NULL,
        session_id TEXT NOT NULL,
        sequence INTEGER NOT NULL CHECK(sequence >= 0),
        message_id TEXT,
        event_type TEXT NOT NULL,
        data TEXT NOT NULL,
        PRIMARY KEY(run_id,sequence),
        FOREIGN KEY(run_id,session_id) REFERENCES runs(id,session_id),
        FOREIGN KEY(message_id,run_id,session_id) REFERENCES messages(id,run_id,session_id)
    )""",
    """CREATE UNIQUE INDEX one_terminal_event_per_run ON run_events(run_id)
        WHERE event_type IN
            ('agent.completed','agent.error','agent.cancelled','agent.interrupted')""",
)


class Repository:
    def __init__(self, path: str | Path) -> None:
        self.path = (
            str(Path(path).expanduser().resolve()) if str(path) != ":memory:" else ":memory:"
        )
        self._connection: sqlite3.Connection | None = None
        self._lock_file: Any = None
        self._lock = asyncio.Lock()

    async def _call(self, operation: Callable[[], T], *, transaction: bool = True) -> T:
        async with self._lock:
            work = asyncio.create_task(asyncio.to_thread(self._execute, operation, transaction))
            cancelled = False
            while True:
                try:
                    result = await asyncio.shield(work)
                    break
                except asyncio.CancelledError:
                    cancelled = True
                    # Keep ownership until the thread commits or rolls back, including
                    # repeated cancellation during shutdown.
                    if work.done():
                        break
                except BaseException:
                    if cancelled:
                        raise asyncio.CancelledError from None
                    raise
            if cancelled:
                # Retrieve any exception to avoid an unobserved task exception. The
                # durable state is subsequently inspected by the caller's cleanup.
                if work.done() and not work.cancelled():
                    work.exception()
                raise asyncio.CancelledError
            return result

    def _execute(self, operation: Callable[[], T], transaction: bool) -> T:
        connection = self._connection
        try:
            if transaction:
                if connection is None:
                    raise PersistenceError("storage_unavailable", "Storage is unavailable.", 503)
                connection.execute("BEGIN IMMEDIATE")
            result = operation()
            if transaction:
                connection.commit()
            return result
        except BaseException as exc:
            if transaction and connection is not None:
                try:
                    connection.rollback()
                except sqlite3.Error:
                    raise PersistenceError(
                        "storage_unavailable", "Storage is unavailable.", 503
                    ) from None
            if isinstance(exc, (sqlite3.Error, OSError)):
                raise PersistenceError(
                    "storage_unavailable", "Storage is unavailable.", 503
                ) from None
            raise

    @property
    def _db(self) -> sqlite3.Connection:
        if self._connection is None:
            raise PersistenceError("storage_unavailable", "Storage is unavailable.", 503)
        return self._connection

    async def open(self) -> None:
        def operation() -> None:
            if self._connection is not None:
                return
            try:
                if self.path != ":memory:":
                    Path(self.path).parent.mkdir(parents=True, exist_ok=True)
                    self._lock_file = open(self.path + ".lock", "a+b")
                    fcntl.flock(self._lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    # Credentials configured through the local UI share this store.
                    descriptor = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
                    os.close(descriptor)
                    os.chmod(self.path, 0o600)
                self._connection = sqlite3.connect(
                    self.path, check_same_thread=False, isolation_level=None
                )
                self._connection.row_factory = sqlite3.Row
                self._connection.create_function("casefold", 1, str.casefold, deterministic=True)
                self._connection.create_function(
                    "conversation_text", 1, searchable_text, deterministic=True
                )
                self._connection.execute("PRAGMA foreign_keys=ON")
                self._connection.execute("PRAGMA journal_mode=WAL")
                if self.path != ":memory:":
                    for suffix in ("-wal", "-shm"):
                        sidecar = Path(self.path + suffix)
                        if sidecar.exists():
                            sidecar.chmod(0o600)
                self._connection.execute("PRAGMA synchronous=FULL")
                self._connection.execute("PRAGMA busy_timeout=5000")
                version = self._connection.execute("PRAGMA user_version").fetchone()[0]
                if version in {1, 2, 3, 4, 5}:
                    self._backup_before_upgrade(version)
                self._connection.execute("BEGIN IMMEDIATE")
                if version == 0:
                    for statement in SCHEMA:
                        self._connection.execute(statement)
                    self._connection.execute("PRAGMA user_version=2")
                elif version == 1:
                    # Normalize stored event envelopes once, keeping every ID,
                    # sequence and payload intact. API reads use one contract.
                    for row in self._connection.execute(
                        "SELECT run_id,sequence,data FROM run_events"
                    ):
                        event = json.loads(row["data"])
                        event.pop("contract_version", None)
                        self._connection.execute(
                            "UPDATE run_events SET data=? WHERE run_id=? AND sequence=?",
                            (_dump(event), row["run_id"], row["sequence"]),
                        )
                    self._connection.execute("PRAGMA user_version=2")
                elif version not in {2, 3, 4, 5, 6}:
                    raise PersistenceError(
                        "storage_unavailable", "Unsupported storage version.", 503
                    )
                self._connection.execute(
                    "CREATE TABLE IF NOT EXISTS run_snapshots ("
                    "run_id TEXT PRIMARY KEY REFERENCES runs(id) ON DELETE CASCADE, "
                    "data TEXT NOT NULL)"
                )
                if version < 3:
                    # Keep the old column as a small compatibility placeholder;
                    # removing it would require rebuilding circular message FKs.
                    self._connection.execute(
                        "INSERT INTO run_snapshots SELECT id,snapshot FROM runs"
                    )
                    self._connection.execute("UPDATE runs SET snapshot='{}'")
                    self._connection.execute("PRAGMA user_version=3")
                self._connection.execute(
                    "CREATE TABLE IF NOT EXISTS model_configurations ("
                    "id TEXT PRIMARY KEY, config TEXT, api_key TEXT, "
                    "deleted INTEGER NOT NULL CHECK(deleted IN (0,1)))"
                )
                self._connection.execute(
                    "CREATE TABLE IF NOT EXISTS run_branches ("
                    "run_id TEXT PRIMARY KEY REFERENCES runs(id), "
                    "source_run_id TEXT NOT NULL REFERENCES runs(id), "
                    "cutoff_sequence INTEGER NOT NULL CHECK(cutoff_sequence>=0))"
                )
                self._connection.execute(
                    "CREATE TABLE IF NOT EXISTS session_pins ("
                    "session_id TEXT PRIMARY KEY REFERENCES sessions(id) ON DELETE CASCADE, "
                    "pinned INTEGER NOT NULL DEFAULT 1 CHECK(pinned=1))"
                )
                self._connection.execute(
                    "CREATE TABLE IF NOT EXISTS session_compactions ("
                    "session_id TEXT PRIMARY KEY REFERENCES sessions(id) ON DELETE CASCADE, "
                    "data TEXT NOT NULL)"
                )
                self._connection.execute(
                    "CREATE TABLE IF NOT EXISTS mcp_servers ("
                    "id TEXT PRIMARY KEY, config TEXT NOT NULL, secrets TEXT NOT NULL, "
                    "tools TEXT NOT NULL, revision TEXT NOT NULL)"
                )
                self._connection.execute(
                    "CREATE TABLE IF NOT EXISTS skills (id TEXT PRIMARY KEY, data TEXT NOT NULL)"
                )
                self._connection.execute(
                    "CREATE TABLE IF NOT EXISTS title_configuration ("
                    "id INTEGER PRIMARY KEY CHECK(id=1), data TEXT NOT NULL)"
                )
                self._connection.execute(
                    "CREATE TABLE IF NOT EXISTS session_titles ("
                    "session_id TEXT PRIMARY KEY REFERENCES sessions(id) ON DELETE CASCADE, "
                    "status TEXT NOT NULL)"
                )
                self._connection.execute(
                    "INSERT OR IGNORE INTO session_titles SELECT id, "
                    "CASE WHEN title IN ('新会话','文件会话') THEN 'default' ELSE 'manual' END "
                    "FROM sessions"
                )
                # An interrupted title call can be retried after restart.
                self._connection.execute(
                    "UPDATE session_titles SET status='fallback' WHERE status='pending'"
                )
                self._connection.execute(
                    "CREATE TABLE IF NOT EXISTS session_skill_selections ("
                    "session_id TEXT PRIMARY KEY REFERENCES sessions(id) ON DELETE CASCADE, "
                    "skill_ids TEXT NOT NULL)"
                )
                self._connection.execute(
                    "CREATE TABLE IF NOT EXISTS session_files ("
                    "id TEXT PRIMARY KEY, session_id TEXT NOT NULL REFERENCES sessions(id), "
                    "size_bytes INTEGER NOT NULL CHECK(size_bytes>=0), data TEXT NOT NULL)"
                )
                self._connection.execute(
                    "CREATE INDEX IF NOT EXISTS session_files_session ON session_files(session_id)"
                )
                self._connection.execute(
                    "CREATE TABLE IF NOT EXISTS session_file_deletions ("
                    "file_id TEXT PRIMARY KEY REFERENCES session_files(id) ON DELETE CASCADE)"
                )
                self._connection.execute(
                    "CREATE TABLE IF NOT EXISTS session_file_uploads ("
                    "file_id TEXT PRIMARY KEY REFERENCES session_files(id) ON DELETE CASCADE, "
                    "status TEXT NOT NULL CHECK(status IN ('writing','cleaning')))"
                )
                self._connection.execute(
                    "CREATE TABLE IF NOT EXISTS prompt_configuration ("
                    "id INTEGER PRIMARY KEY CHECK(id=1), system_prompt TEXT NOT NULL)"
                )
                self._connection.execute(
                    "CREATE TABLE IF NOT EXISTS session_prompts ("
                    "session_id TEXT PRIMARY KEY REFERENCES sessions(id) ON DELETE CASCADE, "
                    "system_prompt TEXT NOT NULL)"
                )
                self._connection.execute(
                    "CREATE TABLE IF NOT EXISTS tool_approvals ("
                    "id TEXT PRIMARY KEY, "
                    "run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE, "
                    "tool_call_id TEXT NOT NULL, data TEXT NOT NULL, UNIQUE(run_id,tool_call_id))"
                )
                # Older executors must not silently bypass prompt/approval policies.
                self._connection.execute(
                    "CREATE TABLE IF NOT EXISTS message_continuations ("
                    "message_id TEXT PRIMARY KEY REFERENCES messages(id) ON DELETE CASCADE, "
                    "provider TEXT NOT NULL, state TEXT NOT NULL)"
                )
                self._connection.execute("PRAGMA user_version=6")
                self._connection.commit()
            except BaseException:
                self._close_sync()
                raise

        try:
            await self._call(operation, transaction=False)
        except asyncio.CancelledError:
            # Startup callers cannot install their normal lifetime cleanup until
            # open returns. Release a lock acquired while cancellation was waiting.
            try:
                await self.close()
            finally:
                raise

    def _backup_before_upgrade(self, version: int) -> None:
        if self.path == ":memory:":
            return
        path = Path(f"{self.path}.pre-v{version}-{uuid4().hex}.sqlite3")
        descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(descriptor)
        backup = None
        try:
            backup = sqlite3.connect(path)
            self._db.backup(backup)
            backup.close()
            backup = None
            # Persist both the backup file and its directory before changing schema.
            with path.open("rb") as stream:
                os.fsync(stream.fileno())
            directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        except BaseException:
            if backup is not None:
                backup.close()
            path.unlink(missing_ok=True)
            raise

    def _close_sync(self) -> None:
        try:
            if self._connection is not None:
                self._connection.close()
                self._connection = None
        finally:
            if self._lock_file is not None:
                self._lock_file.close()
                self._lock_file = None

    async def close(self) -> None:
        await self._call(self._close_sync, transaction=False)

    async def model_configurations(self) -> list[dict]:
        def operation():
            return [
                {
                    "id": row["id"],
                    "config": json.loads(row["config"]) if row["config"] else None,
                    "api_key": row["api_key"],
                    "deleted": bool(row["deleted"]),
                }
                for row in self._db.execute("SELECT * FROM model_configurations ORDER BY id")
            ]

        return await self._call(operation)

    async def mcp_configurations(self) -> list[dict]:
        def operation():
            return [
                {
                    "id": row["id"],
                    "config": json.loads(row["config"]),
                    "secrets": json.loads(row["secrets"]),
                    "tools": json.loads(row["tools"]),
                    "revision": row["revision"],
                }
                for row in self._db.execute("SELECT * FROM mcp_servers ORDER BY id")
            ]

        return await self._call(operation)

    def _check_mcp_unused(self, tool_names: list[str]) -> None:
        if not tool_names:
            return
        names = set(tool_names)
        for row in self._db.execute(
            "SELECT data FROM runs WHERE status IN ('queued','running','cancelling')"
        ):
            if names.intersection(json.loads(row["data"])["config"]["tools"]):
                raise PersistenceError(
                    "mcp_server_in_use",
                    "This MCP server has an active run. Stop it or wait before editing.",
                    409,
                )

    async def check_mcp_unused(self, tool_names: list[str]) -> None:
        await self._call(lambda: self._check_mcp_unused(tool_names))

    async def save_mcp_configuration(
        self, server_id: str, value: dict | None, previous_tool_names: list[str]
    ) -> None:
        def operation():
            self._check_mcp_unused(previous_tool_names)
            if value is None:
                self._db.execute("DELETE FROM mcp_servers WHERE id=?", (server_id,))
            else:
                self._db.execute(
                    "INSERT INTO mcp_servers(id,config,secrets,tools,revision) VALUES (?,?,?,?,?) "
                    "ON CONFLICT(id) DO UPDATE SET config=excluded.config, "
                    "secrets=excluded.secrets,tools=excluded.tools,revision=excluded.revision",
                    (
                        server_id,
                        _dump(value["config"]),
                        _dump(value["secrets"]),
                        _dump(value["tools"]),
                        value["revision"],
                    ),
                )

        await self._call(operation)

    async def insert_mcp_configurations(self, values: dict[str, dict]) -> None:
        """Insert an entire import transaction without replacing existing records."""

        def operation():
            try:
                for server_id, value in values.items():
                    self._db.execute(
                        "INSERT INTO mcp_servers(id,config,secrets,tools,revision) "
                        "VALUES (?,?,?,?,?)",
                        (
                            server_id,
                            _dump(value["config"]),
                            _dump(value["secrets"]),
                            _dump(value["tools"]),
                            value["revision"],
                        ),
                    )
            except sqlite3.IntegrityError:
                raise PersistenceError(
                    "mcp_server_exists", "An imported MCP server ID already exists.", 409
                ) from None

        await self._call(operation)

    async def save_model_configuration(
        self, model_id: str, config: dict | None, api_key: str | None
    ) -> None:
        def operation():
            active = self._db.execute(
                "SELECT 1 FROM runs WHERE status IN ('queued','running','cancelling') "
                "AND json_extract(data,'$.config.model')=? LIMIT 1",
                (model_id,),
            ).fetchone()
            if active:
                raise PersistenceError(
                    "model_in_use",
                    "This model has an active run. Stop it or wait before editing.",
                    409,
                )
            self._db.execute(
                "INSERT INTO model_configurations(id,config,api_key,deleted) VALUES (?,?,?,?) "
                "ON CONFLICT(id) DO UPDATE SET config=excluded.config, "
                "api_key=excluded.api_key,deleted=excluded.deleted",
                (model_id, _dump(config) if config is not None else None, api_key, config is None),
            )

        await self._call(operation)

    async def skill_configurations(self) -> list[dict]:
        return await self._call(
            lambda: [
                json.loads(row[0])
                for row in self._db.execute("SELECT data FROM skills ORDER BY id")
            ]
        )

    async def insert_model_configurations(self, values: list[dict]) -> None:
        def operation():
            for value in values:
                existing = self._db.execute(
                    "SELECT deleted FROM model_configurations WHERE id=?", (value["id"],)
                ).fetchone()
                if existing is not None and not existing[0]:
                    raise PersistenceError("model_exists", "A model alias already exists.", 409)
                self._db.execute(
                    "INSERT INTO model_configurations(id,config,api_key,deleted) VALUES (?,?,?,0) "
                    "ON CONFLICT(id) DO UPDATE SET config=excluded.config, "
                    "api_key=excluded.api_key,deleted=0",
                    (value["id"], _dump(value["config"]), value["api_key"]),
                )

        await self._call(operation)

    async def save_skill_configuration(self, skill_id: str, record: dict | None) -> None:
        def operation() -> None:
            if record is None:
                self._db.execute("DELETE FROM skills WHERE id=?", (skill_id,))
            else:
                self._db.execute(
                    "INSERT INTO skills(id,data) VALUES (?,?) "
                    "ON CONFLICT(id) DO UPDATE SET data=excluded.data",
                    (skill_id, _dump(record)),
                )
            if record is None or not record["enabled"]:
                # Future runs lose the default selection. Existing runs own a full
                # immutable snapshot and remain executable after disable/delete.
                rows = self._db.execute("SELECT * FROM session_skill_selections").fetchall()
                now = _now()
                for row in rows:
                    ids = json.loads(row["skill_ids"])
                    if skill_id in ids:
                        self._set_session_skills(
                            row["session_id"], [value for value in ids if value != skill_id]
                        )
                        self._touch(row["session_id"], now)

        await self._call(operation)

    def _set_session_skills(self, sid: str, skill_ids: list[str]) -> None:
        if len(skill_ids) > 8 or len(skill_ids) != len(set(skill_ids)):
            raise PersistenceError("invalid_skill", "Select up to eight distinct skills.", 422)
        for skill_id in skill_ids:
            row = self._db.execute("SELECT data FROM skills WHERE id=?", (skill_id,)).fetchone()
            if row is None:
                raise PersistenceError("skill_not_found", "The skill was not found.", 404)
            if not json.loads(row[0])["enabled"]:
                raise PersistenceError("skill_disabled", "The skill is disabled.", 409)
        self._db.execute(
            "INSERT INTO session_skill_selections(session_id,skill_ids) VALUES (?,?) "
            "ON CONFLICT(session_id) DO UPDATE SET skill_ids=excluded.skill_ids",
            (sid, _dump(skill_ids)),
        )

    def _session(self, owner: str, sid: str) -> dict[str, Any]:
        row = self._db.execute(
            "SELECT * FROM sessions WHERE id=? AND owner_id=?", (sid, owner)
        ).fetchone()
        if row is None:
            raise PersistenceError("session_not_found", "The session was not found.", 404)
        result = dict(row)
        result.pop("owner_id")
        active = self._db.execute(
            "SELECT id FROM runs WHERE session_id=? "
            "AND status IN ('queued','running','cancelling')",
            (sid,),
        ).fetchone()
        result["active_run_id"] = active[0] if active else None
        selection = self._db.execute(
            "SELECT skill_ids FROM session_skill_selections WHERE session_id=?", (sid,)
        ).fetchone()
        result["skill_ids"] = json.loads(selection[0]) if selection else []
        prompt = self._db.execute(
            "SELECT system_prompt FROM session_prompts WHERE session_id=?", (sid,)
        ).fetchone()
        result["system_prompt"] = prompt[0] if prompt else None
        title = self._db.execute(
            "SELECT status FROM session_titles WHERE session_id=?", (sid,)
        ).fetchone()
        result["title_status"] = title[0] if title else "manual"
        result["pinned"] = (
            self._db.execute("SELECT 1 FROM session_pins WHERE session_id=?", (sid,)).fetchone()
            is not None
        )
        return result

    def _run(
        self, rid: str, owner: str | None = None, *, include_snapshot: bool = False
    ) -> tuple[dict, dict, dict]:
        query = (
            "SELECT r.data,r.state FROM runs r JOIN sessions s ON s.id=r.session_id WHERE r.id=?"
        )
        params: tuple = (rid,)
        if owner is not None:
            query += " AND s.owner_id=?"
            params += (owner,)
        row = self._db.execute(query, params).fetchone()
        if row is None:
            raise PersistenceError("run_not_found", "The run was not found.", 404)
        snapshot = {}
        if include_snapshot:
            saved = self._db.execute(
                "SELECT data FROM run_snapshots WHERE run_id=?", (rid,)
            ).fetchone()
            if saved is None:
                raise PersistenceError(
                    "storage_unavailable", "The execution snapshot is unavailable.", 503
                )
            snapshot = json.loads(saved[0])
        return json.loads(row["data"]), json.loads(row["state"]), snapshot

    def _save_run(self, run: dict, state: dict) -> None:
        self._db.execute(
            "UPDATE runs SET status=?,output_message_id=?,data=?,state=? WHERE id=?",
            (run["status"], run["output_message_id"], _dump(run), _dump(state), run["id"]),
        )

    def _touch(self, sid: str, now: str) -> None:
        self._db.execute("UPDATE sessions SET updated_at=? WHERE id=?", (now, sid))

    def _event(
        self,
        run: dict,
        payload: dict,
        *,
        step_id: str | None = None,
        message_id: str | None = None,
        now: str | None = None,
    ) -> None:
        if run["status"] in TERMINAL:
            raise RuntimeError("Cannot append an event to a terminal run")
        sequence = run["last_event_sequence"] + 1
        event = {
            "request_id": run["request_id"],
            "session_id": run["session_id"],
            "run_id": run["id"],
            "sequence": sequence,
            "step_id": step_id,
            "message_id": message_id,
            "created_at": now or _now(),
            "event": payload,
        }
        self._db.execute(
            "INSERT INTO run_events VALUES (?,?,?,?,?,?)",
            (run["id"], run["session_id"], sequence, message_id, payload["type"], _dump(event)),
        )
        run["last_event_sequence"] = sequence

    def _new_message(
        self,
        run: dict,
        role: str,
        origin: str,
        *,
        content: list | None = None,
        step_id: str | None = None,
        message_id: str | None = None,
        now: str,
        attachments: list[dict] | None = None,
    ) -> dict:
        complete = content is not None
        if complete:
            Message.model_validate({"role": role, "content": content})
        self._db.execute(
            "UPDATE sessions SET last_message_sequence=last_message_sequence+1,updated_at=? "
            "WHERE id=?",
            (now, run["session_id"]),
        )
        sequence = self._db.execute(
            "SELECT last_message_sequence FROM sessions WHERE id=?", (run["session_id"],)
        ).fetchone()[0]
        message = {
            "id": message_id or _id("msg"),
            "session_id": run["session_id"],
            "run_id": run["id"],
            "sequence": sequence,
            "step_id": step_id,
            "role": role,
            "status": "completed" if complete else "streaming",
            "origin": origin,
            "content": content if complete else [],
            "draft": None if complete else {"text_blocks": [], "tool_calls": []},
            "context_eligible": complete,
            "created_at": now,
            "updated_at": now,
            "completed_at": now if complete else None,
            "attachments": attachments or [],
        }
        self._db.execute(
            "INSERT INTO messages VALUES (?,?,?,?,?,?)",
            (message["id"], run["session_id"], run["id"], sequence, int(complete), _dump(message)),
        )
        return message

    def _message(self, rid: str, mid: str) -> dict:
        row = self._db.execute(
            "SELECT data FROM messages WHERE id=? AND run_id=?", (mid, rid)
        ).fetchone()
        if row is None:
            raise RuntimeError("Message is not owned by the run")
        return json.loads(row[0])

    def _save_message(self, message: dict) -> None:
        self._db.execute(
            "UPDATE messages SET context_eligible=?,data=? WHERE id=?",
            (int(message["context_eligible"]), _dump(message), message["id"]),
        )

    def _message_event(self, run: dict, message: dict, event_type: str, now: str) -> None:
        self._event(
            run,
            {"type": event_type, "message": message},
            step_id=message["step_id"],
            message_id=message["id"],
            now=now,
        )

    async def create_session(
        self,
        owner: str,
        title: str,
        skill_ids: list[str] | None = None,
        system_prompt: str | None = None,
    ) -> dict:
        def operation() -> dict:
            sid, now = _id("ses"), _now()
            self._db.execute(
                "INSERT INTO sessions VALUES (?,?,?,'active',0,?,?)", (sid, owner, title, now, now)
            )
            self._db.execute(
                "INSERT INTO session_titles VALUES (?,?)",
                (sid, "default" if title in {"新会话", "文件会话"} else "manual"),
            )
            if skill_ids:
                self._set_session_skills(sid, skill_ids)
            self._set_session_prompt(sid, system_prompt)
            return self._session(owner, sid)

        return await self._call(operation)

    async def get_session(self, owner: str, sid: str) -> dict:
        return await self._call(lambda: self._session(owner, sid))

    def _session_page(
        self, owner: str, status: str, cursor: str | None, limit: int, search: str = ""
    ) -> dict:
        scope = ["sessions-v2", owner, status, search]
        position = None
        if cursor:
            try:
                raw = json.loads(
                    base64.b64decode(
                        cursor + "=" * (-len(cursor) % 4), altchars=b"-_", validate=True
                    )
                )
                if not isinstance(raw, list) or len(raw) != 4 or raw[0] != scope:
                    raise ValueError
                if type(raw[1]) is not int or raw[1] not in (0, 1):
                    raise ValueError
                if not isinstance(raw[2], str) or not isinstance(raw[3], str):
                    raise ValueError
                datetime.fromisoformat(raw[2])
                position = tuple(raw[1:])
            except (ValueError, TypeError, binascii.Error, UnicodeDecodeError):
                raise PersistenceError(
                    "invalid_request", "The pagination cursor is invalid.", 422
                ) from None
        query = (
            "SELECT s.id,s.updated_at,COALESCE(p.pinned,0) AS pinned FROM sessions s "
            "LEFT JOIN session_pins p ON p.session_id=s.id WHERE s.owner_id=? AND s.status=?"
        )
        params: tuple = (owner, status)
        if search:
            query += (
                " AND (instr(casefold(s.title),?)>0 OR EXISTS ("
                "SELECT 1 FROM messages m WHERE m.session_id=s.id "
                "AND instr(conversation_text(m.data),?)>0))"
            )
            params += (search, search)
        if position:
            query += " AND (COALESCE(p.pinned,0),s.updated_at,s.id)<(?,?,?)"
            params += position
        query += " ORDER BY pinned DESC,s.updated_at DESC,s.id DESC LIMIT ?"
        rows = self._db.execute(query, params + (limit + 1,)).fetchall()
        visible = rows[:limit]
        next_cursor = None
        if len(rows) > limit:
            last = visible[-1]
            next_cursor = (
                base64.urlsafe_b64encode(
                    _dump([scope, last["pinned"], last["updated_at"], last["id"]]).encode()
                )
                .decode()
                .rstrip("=")
            )
        return {
            "items": [self._session(owner, row["id"]) for row in visible],
            "next_cursor": next_cursor,
        }

    async def list_sessions(self, owner: str, status: str, cursor: str | None, limit: int) -> dict:
        return await self._call(lambda: self._session_page(owner, status, cursor, limit))

    async def search_sessions(
        self, owner: str, status: str, query: str, cursor: str | None, limit: int
    ) -> dict:
        search = query.strip().casefold()
        if not search:
            raise PersistenceError("invalid_request", "Enter a search query.", 422)

        def operation():
            page = self._session_page(owner, status, cursor, limit, search)
            hits = []
            for session in page["items"]:
                hit = {
                    "session": session,
                    "snippet": session["title"],
                    "message_id": None,
                    "run_id": None,
                }
                if search not in session["title"].casefold():
                    row = self._db.execute(
                        "SELECT data FROM messages WHERE session_id=? "
                        "AND instr(conversation_text(data),?)>0 ORDER BY sequence DESC LIMIT 1",
                        (session["id"], search),
                    ).fetchone()
                    if row:
                        message = json.loads(row[0])
                        hit.update(
                            snippet=search_snippet(message_text(message), search),
                            message_id=message["id"],
                            run_id=message["run_id"],
                        )
                hits.append(hit)
            return {"items": hits, "next_cursor": page["next_cursor"]}

        return await self._call(operation)

    async def export_session(self, owner: str, sid: str) -> dict:
        def operation():
            session = self._session(owner, sid)
            size = sum(
                self._db.execute(
                    f"SELECT COALESCE(sum(length(CAST(data AS BLOB))),0) FROM {table} "
                    "WHERE session_id=?",
                    (sid,),
                ).fetchone()[0]
                for table in ("messages", "runs")
            )
            if size > 32 * 1024 * 1024:
                raise PersistenceError(
                    "session_export_too_large",
                    "The conversation exceeds the export size limit.",
                    413,
                )
            messages = [
                json.loads(row[0])
                for row in self._db.execute(
                    "SELECT data FROM messages WHERE session_id=? ORDER BY sequence", (sid,)
                )
            ]
            # Read only public run records, never execution snapshots or configurations.
            runs = [
                json.loads(row[0])
                for row in self._db.execute(
                    "SELECT data FROM runs WHERE session_id=? ORDER BY created_at,id", (sid,)
                )
            ]
            files = [
                json.loads(row[0])
                for row in self._db.execute(
                    "SELECT f.data FROM session_files f WHERE f.session_id=? "
                    "AND NOT EXISTS (SELECT 1 FROM session_file_uploads u WHERE u.file_id=f.id) "
                    "AND NOT EXISTS (SELECT 1 FROM session_file_deletions d WHERE d.file_id=f.id) "
                    "ORDER BY f.id",
                    (sid,),
                )
            ]
            return {
                "format": "r-agent.conversation",
                "version": 1,
                "exported_at": _now(),
                "session": session,
                "messages": messages,
                "runs": runs,
                "files": files,
            }

        return await self._call(operation)

    async def update_session(self, owner: str, sid: str, changes: dict) -> dict:
        def operation() -> dict:
            session = self._session(owner, sid)
            if changes.get("status") == "archived" and session["active_run_id"]:
                raise PersistenceError(
                    "session_busy",
                    "The session already has an active run.",
                    details={"active_run_id": session["active_run_id"]},
                )
            if "pinned" in changes:
                if changes["pinned"]:
                    self._db.execute(
                        "INSERT OR IGNORE INTO session_pins(session_id) VALUES (?)", (sid,)
                    )
                else:
                    self._db.execute("DELETE FROM session_pins WHERE session_id=?", (sid,))
            if "skill_ids" in changes:
                self._set_session_skills(sid, changes["skill_ids"])
            if "system_prompt" in changes:
                self._set_session_prompt(sid, changes["system_prompt"])
            if "title" in changes:
                self._db.execute(
                    "UPDATE session_titles SET status='manual' WHERE session_id=?", (sid,)
                )
            self._db.execute(
                "UPDATE sessions SET title=?,status=?,updated_at=? WHERE id=?",
                (
                    changes.get("title", session["title"]),
                    changes.get("status", session["status"]),
                    session["updated_at"] if set(changes) == {"pinned"} else _now(),
                    sid,
                ),
            )
            return self._session(owner, sid)

        return await self._call(operation)

    def _set_session_prompt(self, sid: str, prompt: str | None) -> None:
        if prompt is None:
            self._db.execute("DELETE FROM session_prompts WHERE session_id=?", (sid,))
        else:
            self._db.execute(
                "INSERT INTO session_prompts VALUES (?,?) ON CONFLICT(session_id) "
                "DO UPDATE SET system_prompt=excluded.system_prompt",
                (sid, prompt),
            )

    async def prompt_configuration(self) -> dict:
        def operation():
            row = self._db.execute(
                "SELECT system_prompt FROM prompt_configuration WHERE id=1"
            ).fetchone()
            return {"system_prompt": row[0] if row else ""}

        return await self._call(operation)

    async def save_prompt_configuration(self, prompt: str) -> dict:
        def operation():
            self._db.execute(
                "INSERT INTO prompt_configuration VALUES (1,?) ON CONFLICT(id) "
                "DO UPDATE SET system_prompt=excluded.system_prompt",
                (prompt,),
            )
            return {"system_prompt": prompt}

        return await self._call(operation)

    async def request_tool_approval(
        self, rid: str, call_id: str, name: str, arguments: dict
    ) -> dict | None:
        def operation():
            run, state, _ = self._run(rid)
            if run["status"] != "running":
                return None
            step = state["step"]
            calls = step["output"]["message"]["content"] if step and step["output"] else []
            call = next((p for p in calls if p.get("id") == call_id), None)
            if (
                not call
                or call["name"] != name
                or call["arguments"] != arguments
                or call_id in step["starts"]
                or call_id in step["results"]
            ):
                raise RuntimeError("Approval must match an unstarted tool call")
            row = self._db.execute(
                "SELECT data FROM tool_approvals WHERE run_id=? AND tool_call_id=?", (rid, call_id)
            ).fetchone()
            if row:
                return json.loads(row[0])
            record = {
                "id": _id("approval"),
                "run_id": rid,
                "tool_call_id": call_id,
                "name": name,
                "arguments": arguments,
                "status": "pending",
                "created_at": _now(),
                "decided_at": None,
            }
            self._db.execute(
                "INSERT INTO tool_approvals VALUES (?,?,?,?)",
                (record["id"], rid, call_id, _dump(record)),
            )
            return record

        return await self._call(operation)

    async def tool_approvals(self, owner: str, rid: str) -> list[dict]:
        def operation():
            run, _, _ = self._run(rid, owner)
            if run["status"] != "running":
                return []
            return [
                json.loads(row[0])
                for row in self._db.execute(
                    "SELECT data FROM tool_approvals WHERE run_id=? "
                    "AND json_extract(data,'$.status')='pending' ORDER BY rowid",
                    (rid,),
                )
            ]

        return await self._call(operation)

    async def decide_tool_approval(
        self, owner: str, rid: str, approval_id: str, decision: str
    ) -> dict:
        def operation():
            run, _, _ = self._run(rid, owner)
            if run["status"] != "running":
                raise PersistenceError("approval_expired", "This run is no longer running.")
            row = self._db.execute(
                "SELECT data FROM tool_approvals WHERE id=? AND run_id=?", (approval_id, rid)
            ).fetchone()
            if not row:
                raise PersistenceError("approval_not_found", "The approval was not found.", 404)
            record = json.loads(row[0])
            if record["status"] == decision or (
                record["status"] == "consumed" and decision == "approved"
            ):
                return record
            if record["status"] != "pending":
                raise PersistenceError(
                    "approval_already_decided", "The approval is already decided."
                )
            record.update(status=decision, decided_at=_now())
            self._db.execute(
                "UPDATE tool_approvals SET data=? WHERE id=?", (_dump(record), approval_id)
            )
            return record

        return await self._call(operation)

    async def consume_tool_approval(self, rid: str, approval_id: str) -> str:
        def operation():
            run, state, _ = self._run(rid)
            if run["status"] != "running":
                return "stopped"
            row = self._db.execute(
                "SELECT data FROM tool_approvals WHERE id=? AND run_id=?", (approval_id, rid)
            ).fetchone()
            if not row:
                return "stopped"
            record = json.loads(row[0])
            if record["status"] == "approved":
                step = state["step"]
                calls = step["output"]["message"]["content"] if step and step["output"] else []
                call = next((p for p in calls if p.get("id") == record["tool_call_id"]), None)
                if (
                    not call
                    or call["name"] != record["name"]
                    or call["arguments"] != record["arguments"]
                    or call["id"] in step["starts"]
                    or call["id"] in step["results"]
                ):
                    return "stopped"
                record["status"] = "consumed"
                self._db.execute(
                    "UPDATE tool_approvals SET data=? WHERE id=?", (_dump(record), approval_id)
                )
                return "approved"
            return record["status"]

        return await self._call(operation)

    async def title_configuration(self) -> dict | None:
        def operation():
            row = self._db.execute("SELECT data FROM title_configuration WHERE id=1").fetchone()
            return json.loads(row[0]) if row else None

        return await self._call(operation)

    async def save_title_configuration(self, config: dict) -> None:
        await self._call(
            lambda: self._db.execute(
                "INSERT INTO title_configuration VALUES (1,?) "
                "ON CONFLICT(id) DO UPDATE SET data=excluded.data",
                (_dump(config),),
            )
        )

    async def untitled_sessions(self) -> list[tuple[str, str]]:
        return await self._call(
            lambda: [
                tuple(row)
                for row in self._db.execute(
                    "SELECT s.owner_id,s.id FROM sessions s "
                    "JOIN session_titles t ON t.session_id=s.id "
                    "WHERE t.status IN ('default','fallback') AND s.last_message_sequence>0 "
                    "ORDER BY s.updated_at DESC"
                )
            ]
        )

    async def prepare_session_title(self, owner: str, sid: str, *, generate: bool) -> str | None:
        def operation():
            session = self._session(owner, sid)
            if session["title_status"] not in {"default", "fallback"}:
                return None
            row = self._db.execute(
                "SELECT data FROM messages WHERE session_id=? "
                "AND json_extract(data,'$.role')='user' ORDER BY sequence LIMIT 1",
                (sid,),
            ).fetchone()
            if row is None:
                return None
            message = json.loads(row[0])
            text = " ".join(
                part["text"] for part in message["content"] if part["type"] == "text"
            ).strip()
            fallback = " ".join(text.split())[:24] or "文件会话"
            self._db.execute("UPDATE sessions SET title=? WHERE id=?", (fallback, sid))
            self._db.execute(
                "UPDATE session_titles SET status=? WHERE session_id=?",
                ("pending" if generate else "fallback", sid),
            )
            return text[:2000] if generate else None

        return await self._call(operation)

    async def finish_session_title(self, owner: str, sid: str, title: str | None) -> None:
        def operation():
            # Manual rename wins, including when it sets the same fallback text.
            if self._session(owner, sid)["title_status"] != "pending":
                return
            if title:
                self._db.execute("UPDATE sessions SET title=? WHERE id=?", (title, sid))
            self._db.execute(
                "UPDATE session_titles SET status=? WHERE session_id=?",
                ("generated" if title else "fallback", sid),
            )

        await self._call(operation)

    async def list_messages(
        self, owner: str, sid: str, after_sequence: int, before_sequence: int | None, limit: int
    ) -> dict:
        def operation() -> dict:
            self._session(owner, sid)
            query = "SELECT data FROM messages WHERE session_id=? AND sequence>?"
            params: tuple = (sid, after_sequence)
            if before_sequence is not None:
                query += " AND sequence<?"
                params += (before_sequence,)
            query += " ORDER BY sequence LIMIT ?"
            rows = self._db.execute(query, params + (limit + 1,)).fetchall()
            messages = [json.loads(row[0]) for row in rows[:limit]]
            return {
                "items": messages,
                "next_after_sequence": messages[-1]["sequence"] if len(rows) > limit else None,
            }

        return await self._call(operation)

    async def list_runs(self, owner: str, sid: str, cursor: str | None, limit: int) -> dict:
        def operation() -> dict:
            self._session(owner, sid)
            scope = ["runs", owner, sid]
            position = _parse_cursor(cursor, scope)
            query = "SELECT data FROM runs WHERE session_id=?"
            params: tuple = (sid,)
            if position:
                query += " AND (created_at,id)<(?,?)"
                params += position
            query += " ORDER BY created_at DESC,id DESC LIMIT ?"
            rows = self._db.execute(query, params + (limit + 1,)).fetchall()
            runs = [json.loads(row[0]) for row in rows[:limit]]
            return {
                "items": runs,
                "next_cursor": _cursor(scope, runs[-1]["created_at"], runs[-1]["id"])
                if len(rows) > limit
                else None,
            }

        return await self._call(operation)

    async def get_run(self, owner: str | None, rid: str) -> dict:
        return await self._call(lambda: self._run(rid, owner)[0])

    def _lookup(self, sid: str, key: str, fingerprint: str) -> dict | None:
        row = self._db.execute(
            "SELECT fingerprint,data FROM runs WHERE session_id=? AND idempotency_key=?", (sid, key)
        ).fetchone()
        if row is None:
            return None
        if row["fingerprint"] != fingerprint:
            raise PersistenceError(
                "idempotency_conflict", "The idempotency key was used for a different request."
            )
        return json.loads(row["data"])

    async def lookup_submission(
        self, owner: str, sid: str, key: str, fingerprint: str
    ) -> dict | None:
        def operation() -> dict | None:
            self._session(owner, sid)
            return self._lookup(sid, key, fingerprint)

        return await self._call(operation)

    async def create_run(
        self,
        owner: str,
        sid: str,
        key: str,
        fingerprint: str,
        request_id: str,
        expected_sequence: int,
        config: dict,
        snapshot: dict,
        input_message: dict,
        attachments: list[dict] | None = None,
        revision_of: str | None = None,
    ) -> tuple[dict, bool]:
        def operation() -> tuple[dict, bool]:
            session = self._session(owner, sid)
            existing = self._lookup(sid, key, fingerprint)
            if existing is not None:
                return existing, False
            if session["status"] == "archived":
                raise PersistenceError("session_archived", "The session is archived.")
            if session["active_run_id"]:
                raise PersistenceError(
                    "session_busy",
                    "The session already has an active run.",
                    details={"active_run_id": session["active_run_id"]},
                )
            if session["last_message_sequence"] != expected_sequence:
                raise PersistenceError(
                    "session_history_conflict",
                    "The session history has changed.",
                    details={"last_message_sequence": session["last_message_sequence"]},
                )
            if self._db.execute(
                "SELECT 1 FROM session_file_deletions d JOIN session_files f ON f.id=d.file_id "
                "WHERE f.session_id=? LIMIT 1",
                (sid,),
            ).fetchone():
                raise PersistenceError(
                    "session_files_pending_deletion",
                    "Finish deleting session files before running.",
                )
            if self._db.execute(
                "SELECT 1 FROM session_file_uploads u JOIN session_files f ON f.id=u.file_id "
                "WHERE f.session_id=? LIMIT 1",
                (sid,),
            ).fetchone():
                raise PersistenceError(
                    "session_files_pending_upload",
                    "Recover or remove unfinished uploads before running.",
                )
            message = Message.model_validate(input_message)
            if message.role != "user":
                raise ValueError("The input must be a user message")
            now = _now()
            cutoff = self._revision_cutoff(owner, sid, revision_of) if revision_of else None
            run = {
                "id": _id("run"),
                "session_id": sid,
                "request_id": request_id,
                "input_message_id": _id("msg"),
                "context_cutoff_sequence": expected_sequence + 1,
                "status": "queued",
                "config": config,
                "output_message_id": None,
                "output": None,
                "steps": 0,
                "tool_calls": 0,
                "usage": dict.fromkeys(USAGE_KEYS, 0),
                "error": None,
                "last_event_sequence": -1,
                "first_available_event_sequence": 0,
                "created_at": now,
                "started_at": None,
                "cancel_requested_at": None,
                "finished_at": None,
            }
            if revision_of:
                run["revision_of"] = revision_of
            state = {"step": None, "model_in_flight": False}
            self._db.execute(
                "INSERT INTO runs VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (
                    run["id"],
                    sid,
                    "queued",
                    key,
                    fingerprint,
                    now,
                    run["input_message_id"],
                    None,
                    _dump(run),
                    "{}",
                    _dump(state),
                ),
            )
            self._db.execute("INSERT INTO run_snapshots VALUES (?,?)", (run["id"], _dump(snapshot)))
            if revision_of:
                self._db.execute(
                    "INSERT INTO run_branches VALUES (?,?,?)", (run["id"], revision_of, cutoff)
                )
            saved = self._new_message(
                run,
                "user",
                "user",
                content=input_message["content"],
                message_id=run["input_message_id"],
                now=now,
                attachments=attachments,
            )
            self._event(run, {"type": "agent.queued", "input_message_id": saved["id"]}, now=now)
            self._message_event(run, saved, "message.created", now)
            self._save_run(run, state)
            return run, True

        return await self._call(operation)

    async def health(self) -> None:
        await self._call(lambda: self._db.execute("SELECT 1 FROM sessions LIMIT 1").fetchone())

    async def compaction(self, sid: str) -> dict | None:
        def operation():
            row = self._db.execute(
                "SELECT data FROM session_compactions WHERE session_id=?", (sid,)
            ).fetchone()
            return json.loads(row[0]) if row else None

        return await self._call(operation)

    async def compacting(self, rid: str) -> bool:
        return await self._call(lambda: bool(self._run(rid)[1].get("compacting")))

    async def compaction_call(self, rid: str, usage: dict | None = None) -> bool:
        def operation():
            run, state, _ = self._run(rid)
            if run["status"] not in ({"running"} if usage is None else {"running", "cancelling"}):
                return False
            if usage is None:
                state["compacting"] = state["model_in_flight"] = True
            elif state["model_in_flight"]:
                self._record_usage(run, state, usage)
            self._save_run(run, state)
            return True

        return await self._call(operation)

    async def finish_compaction(self, rid: str, summary: dict | None = None) -> bool:
        def operation():
            run, state, _ = self._run(rid)
            state["compacting"] = False
            self._save_run(run, state)
            if summary is None:
                return True
            if run["status"] != "running":
                return False
            self._db.execute(
                "INSERT INTO session_compactions VALUES (?,?) "
                "ON CONFLICT(session_id) DO UPDATE SET data=excluded.data",
                (run["session_id"], _dump(summary)),
            )
            return True

        return await self._call(operation)

    def _revision_cutoff(self, owner: str, sid: str, source: str) -> int:
        run, _, _ = self._run(source, owner)
        if run["session_id"] != sid:
            raise PersistenceError("run_not_found", "The run was not found.", 404)
        if run["status"] not in TERMINAL:
            raise PersistenceError("session_busy", "Wait for the original run to finish.", 409)
        branch = self._db.execute(
            "SELECT cutoff_sequence FROM run_branches WHERE run_id=?", (source,)
        ).fetchone()
        if branch:
            return branch[0]
        return self._message(source, run["input_message_id"])["sequence"] - 1

    async def revision_cutoff(self, owner: str, sid: str, source: str) -> int:
        return await self._call(lambda: self._revision_cutoff(owner, sid, source))

    async def context(self, owner: str, sid: str, cutoff: int | None = None) -> list[dict]:
        def operation() -> list[dict]:
            self._session(owner, sid)
            return self._context(sid, cutoff)[0]

        return await self._call(operation)

    def _context(self, sid: str, cutoff: int | None = None) -> tuple[list[dict], bool]:
        query = (
            "SELECT m.data, c.message_id, c.provider, c.state FROM messages m "
            "LEFT JOIN message_continuations c ON c.message_id=m.id "
            "WHERE m.session_id=? AND m.context_eligible=1"
        )
        params: tuple = (sid,)
        if cutoff is not None:
            query += " AND sequence<=?"
            params += (cutoff,)
        rows = self._db.execute(query + " ORDER BY sequence", params).fetchall()
        available = self._available_file_ids(sid)
        records = [json.loads(row[0]) for row in rows]
        continuations = {row["message_id"]: row for row in rows if row["message_id"]}

        def project(data):
            message = with_attachment_context(data, data.get("attachments", []), available)
            row = continuations.get(data["id"])
            if row is not None:
                return HistoryEntry(message, row["provider"], row["state"])
            return message

        # A revision follows the history before its original question. Original
        # messages/events stay immutable and remain visible in the transcript.
        branches = self._db.execute(
            "SELECT m.sequence,b.cutoff_sequence FROM run_branches b "
            "JOIN runs r ON r.id=b.run_id JOIN messages m ON m.id=r.input_message_id "
            "WHERE r.session_id=? ORDER BY m.sequence DESC",
            (sid,),
        ).fetchall()
        upper = cutoff if cutoff is not None else (records[-1]["sequence"] if records else 0)
        ranges = []
        for branch in branches:
            if branch["sequence"] <= upper:
                ranges.append((branch["sequence"], upper))
                upper = branch["cutoff_sequence"]
        ranges.append((0, upper))
        records = [
            record
            for record in records
            if any(low <= record["sequence"] <= high for low, high in ranges)
        ]
        return (
            [project(data) for data in records],
            any(
                file["id"] in available for data in records for file in data.get("attachments", [])
            ),
        )

    async def context_snapshot(self, owner: str, sid: str) -> tuple:
        """Read history and the matching active Run configuration in one transaction."""

        def operation():
            session = self._session(owner, sid)
            history, has_files = self._context(sid)
            run, snapshot = None, None
            if session["active_run_id"]:
                run, _, snapshot = self._run(session["active_run_id"], owner, include_snapshot=True)
            return session, history, has_files, run, snapshot

        return await self._call(operation)

    def _insert_session_file(self, owner: str, sid: str, record: dict) -> None:
        session = self._session(owner, sid)
        if record["session_id"] != sid:
            raise ValueError("File session does not match")
        if session["status"] != "active":
            raise PersistenceError("session_archived", "The session is archived.")
        if session["active_run_id"]:
            raise PersistenceError("session_busy", "The session already has an active run.")
        count, size = self._db.execute(
            "SELECT count(*),COALESCE(sum(size_bytes),0) FROM session_files WHERE session_id=?",
            (sid,),
        ).fetchone()
        if count >= MAX_SESSION_FILES or size + record["size_bytes"] > MAX_SESSION_FILE_BYTES:
            raise PersistenceError(
                "file_quota_exceeded", "The session file quota has been reached.", 413
            )
        self._db.execute(
            "INSERT INTO session_files VALUES (?,?,?,?)",
            (record["id"], sid, record["size_bytes"], _dump(record)),
        )

    async def reserve_session_file(self, owner: str, sid: str, file: dict) -> None:
        record = SessionFileRecord.model_validate(file).model_dump(mode="json")

        def operation():
            self._insert_session_file(owner, sid, record)
            self._db.execute(
                "INSERT INTO session_file_uploads VALUES (?, 'writing')", (record["id"],)
            )

        await self._call(operation)

    async def add_session_file(self, owner: str, sid: str, file: dict) -> dict:
        record = SessionFileRecord.model_validate(file).model_dump(mode="json")

        def operation():
            self._session(owner, sid)
            row = self._db.execute(
                "SELECT f.data,u.status FROM session_files f LEFT JOIN session_file_uploads u "
                "ON u.file_id=f.id WHERE f.id=? AND f.session_id=?",
                (record["id"], sid),
            ).fetchone()
            if row is None:
                self._insert_session_file(owner, sid, record)
            elif json.loads(row[0]) != record or row[1] == "cleaning":
                raise PersistenceError("file_changed", "The upload record has changed.")
            else:
                # Publishing the file and releasing its reservation is one transaction.
                self._db.execute(
                    "DELETE FROM session_file_uploads WHERE file_id=?", (record["id"],)
                )
            return record

        return await self._call(operation)

    async def pending_file_uploads(self) -> list[tuple[str, dict, str]]:
        return await self._call(
            lambda: [
                (row[0], json.loads(row[1]), row[2])
                for row in self._db.execute(
                    "SELECT s.owner_id,f.data,u.status FROM session_file_uploads u "
                    "JOIN session_files f ON f.id=u.file_id JOIN sessions s ON s.id=f.session_id"
                )
            ]
        )

    async def begin_upload_cleanup(self, owner: str, sid: str, file_id: str) -> dict | None:
        def operation():
            self._session(owner, sid)
            row = self._db.execute(
                "SELECT f.data FROM session_files f JOIN session_file_uploads u ON u.file_id=f.id "
                "WHERE f.id=? AND f.session_id=?",
                (file_id, sid),
            ).fetchone()
            if row is None:
                return None  # The publish transaction may already have committed.
            self._db.execute(
                "UPDATE session_file_uploads SET status='cleaning' WHERE file_id=?", (file_id,)
            )
            self._db.execute("INSERT OR IGNORE INTO session_file_deletions VALUES (?)", (file_id,))
            return {**json.loads(row[0]), "_pending_upload": True}

        return await self._call(operation)

    async def list_session_files(self, owner: str, sid: str) -> list[dict]:
        def operation() -> list[dict]:
            self._session(owner, sid)
            return [
                json.loads(row[0])
                for row in self._db.execute(
                    "SELECT data FROM session_files WHERE session_id=? ORDER BY rowid", (sid,)
                )
            ]

        return await self._call(operation)

    def _available_file_ids(self, sid: str) -> set[str]:
        return {
            row[0]
            for row in self._db.execute(
                "SELECT id FROM session_files WHERE session_id=? "
                "AND id NOT IN (SELECT file_id FROM session_file_deletions) "
                "AND id NOT IN (SELECT file_id FROM session_file_uploads)",
                (sid,),
            )
        }

    async def session_file_inventory(self, owner: str, sid: str) -> dict:
        def operation():
            self._session(owner, sid)
            rows = self._db.execute(
                "SELECT f.data,d.file_id,u.file_id FROM session_files f "
                "LEFT JOIN session_file_deletions d ON d.file_id=f.id "
                "LEFT JOIN session_file_uploads u ON u.file_id=f.id "
                "WHERE f.session_id=? ORDER BY f.rowid",
                (sid,),
            ).fetchall()
            items = [json.loads(row[0]) for row in rows]
            return {
                "items": items,
                "deleting_ids": [row[1] for row in rows if row[1]],
                "uploading_ids": [row[2] for row in rows if row[2]],
                "usage": {
                    "used_bytes": sum(item["size_bytes"] for item in items),
                    "file_count": len(items),
                    "max_bytes": MAX_SESSION_FILE_BYTES,
                    "max_files": MAX_SESSION_FILES,
                },
            }

        return await self._call(operation)

    async def begin_file_deletion(self, owner: str, sid: str, file_id: str) -> dict:
        def operation():
            session = self._session(owner, sid)
            if session["status"] != "active":
                raise PersistenceError("session_archived", "The session is archived.")
            if session["active_run_id"]:
                raise PersistenceError("session_busy", "The session already has an active run.")
            row = self._db.execute(
                "SELECT data FROM session_files WHERE id=? AND session_id=?", (file_id, sid)
            ).fetchone()
            if row is None:
                raise PersistenceError("file_not_found", "The uploaded file was not found.", 404)
            self._db.execute("INSERT OR IGNORE INTO session_file_deletions VALUES (?)", (file_id,))
            pending = self._db.execute(
                "SELECT 1 FROM session_file_uploads WHERE file_id=?", (file_id,)
            ).fetchone()
            if pending:
                self._db.execute(
                    "UPDATE session_file_uploads SET status='cleaning' WHERE file_id=?", (file_id,)
                )
            return {**json.loads(row[0]), "_pending_upload": bool(pending)}

        return await self._call(operation)

    async def finish_file_deletion(self, file_id: str) -> None:
        await self._call(
            lambda: self._db.execute(
                "DELETE FROM session_files WHERE id=? "
                "AND id IN (SELECT file_id FROM session_file_deletions)",
                (file_id,),
            )
        )

    async def pending_file_deletions(self) -> list[tuple[str, dict]]:
        return await self._call(
            lambda: [
                (row[0], {**json.loads(row[1]), "_pending_upload": bool(row[2])})
                for row in self._db.execute(
                    "SELECT s.owner_id,f.data,u.file_id FROM session_file_deletions d "
                    "JOIN session_files f ON f.id=d.file_id JOIN sessions s ON s.id=f.session_id "
                    "LEFT JOIN session_file_uploads u ON u.file_id=f.id"
                )
            ]
        )

    async def get_session_files(self, owner: str, sid: str, ids: list[str]) -> list[dict]:
        def operation() -> list[dict]:
            self._session(owner, sid)
            result = []
            for file_id in ids:
                row = self._db.execute(
                    "SELECT data FROM session_files WHERE id=? AND session_id=? "
                    "AND id NOT IN (SELECT file_id FROM session_file_deletions) "
                    "AND id NOT IN (SELECT file_id FROM session_file_uploads)",
                    (file_id, sid),
                ).fetchone()
                if row is None:
                    raise PersistenceError(
                        "file_not_found", "The uploaded file was not found.", 404
                    )
                result.append(json.loads(row[0]))
            return result

        return await self._call(operation)

    async def has_message_attachments(self, owner: str, sid: str, cutoff: int) -> bool:
        def operation() -> bool:
            self._session(owner, sid)
            return self._context(sid, cutoff)[1]

        return await self._call(operation)

    async def load_run(self, rid: str) -> tuple[dict, dict]:
        def operation() -> tuple[dict, dict]:
            run, _, snapshot = self._run(rid, include_snapshot=True)
            return run, snapshot

        return await self._call(operation)

    async def queued(self) -> list[str]:
        return await self._call(
            lambda: [
                row[0]
                for row in self._db.execute(
                    "SELECT id FROM runs WHERE status='queued' ORDER BY created_at,id"
                ).fetchall()
            ]
        )

    async def recover(self) -> None:
        def operation() -> None:
            rows = self._db.execute(
                "SELECT id FROM runs WHERE status IN ('running','cancelling')"
            ).fetchall()
            for row in rows:
                self._finish(
                    row[0],
                    "interrupted",
                    {
                        "code": "executor_lost",
                        "message": "The execution process was interrupted.",
                        "retryable": False,
                    },
                )

        await self._call(operation)

    async def claim(self, rid: str) -> bool:
        def operation() -> bool:
            run, state, _ = self._run(rid)
            if run["status"] != "queued":
                return False
            now = _now()
            run["status"] = "running"
            run["started_at"] = now
            self._event(
                run,
                {
                    "type": "agent.started",
                    **{name: run["config"][name] for name in ("model", "protocol", "max_steps")},
                },
                now=now,
            )
            self._save_run(run, state)
            return True

        return await self._call(operation)

    async def begin_step(self, rid: str) -> tuple[str, str] | None:
        def operation() -> tuple[str, str] | None:
            run, state, _ = self._run(rid)
            if run["status"] != "running":
                return None
            if state["step"] is not None:
                raise RuntimeError("A step is already active")
            now = _now()
            run["steps"] += 1
            step_id = f"{rid}:step:{run['steps']}"
            self._event(
                run,
                {"type": "agent.step.started", "step_index": run["steps"]},
                step_id=step_id,
                now=now,
            )
            message = self._new_message(run, "assistant", "model", step_id=step_id, now=now)
            self._message_event(run, message, "message.created", now)
            state["step"] = {
                "id": step_id,
                "message_id": message["id"],
                "index": run["steps"],
                "started_at": now,
                "output": None,
                "starts": {},
                "results": {},
            }
            state["model_in_flight"] = True
            self._save_run(run, state)
            return step_id, message["id"]

        return await self._call(operation)

    async def append_delta(self, rid: str, message_id: str, event: dict) -> bool:
        def operation() -> bool:
            run, state, _ = self._run(rid)
            if run["status"] != "running":
                return False
            step = state["step"]
            if not step or step["message_id"] != message_id:
                raise RuntimeError("Delta does not belong to the current step")
            message = self._message(rid, message_id)
            if message["status"] != "streaming":
                raise RuntimeError("Completed messages are immutable")
            if event["type"] == "text.delta":
                event_data = TextDelta.model_validate(event).model_dump(mode="json")
                if any(b["index"] == event_data["index"] for b in message["draft"]["tool_calls"]):
                    raise ValueError("A draft index cannot change its content type")
                blocks = message["draft"]["text_blocks"]
                block = next((b for b in blocks if b["index"] == event_data["index"]), None)
                if block is None:
                    block = {"index": event_data["index"], "text": ""}
                    blocks.append(block)
                    blocks.sort(key=lambda b: b["index"])
                block["text"] += event_data["delta"]
            elif event["type"] == "tool_call.delta":
                event_data = ToolCallDelta.model_validate(event).model_dump(mode="json")
                if any(b["index"] == event_data["index"] for b in message["draft"]["text_blocks"]):
                    raise ValueError("A draft index cannot change its content type")
                blocks = message["draft"]["tool_calls"]
                block = next((b for b in blocks if b["index"] == event_data["index"]), None)
                if block is None:
                    block = {
                        "index": event_data["index"],
                        "id": None,
                        "name": None,
                        "arguments_text": "",
                    }
                    blocks.append(block)
                    blocks.sort(key=lambda b: b["index"])
                for name in ("id", "name"):
                    if event_data[name] is not None:
                        block[name] = event_data[name]
                block["arguments_text"] += event_data["arguments_delta"]
            else:
                raise ValueError("Unsupported delta type")
            now = _now()
            message["updated_at"] = now
            self._save_message(message)
            self._event(run, event_data, step_id=step["id"], message_id=message_id, now=now)
            self._save_run(run, state)
            return True

        return await self._call(operation)

    def _complete_message(self, run: dict, message_id: str, content: list, now: str) -> None:
        message = self._message(run["id"], message_id)
        if message["status"] != "streaming":
            raise RuntimeError("Completed messages are immutable")
        Message.model_validate({"role": message["role"], "content": content})
        message.update(
            status="completed",
            content=content,
            draft=None,
            context_eligible=True,
            updated_at=now,
            completed_at=now,
        )
        self._save_message(message)
        self._message_event(run, message, "message.updated", now)

    def _step_completed(self, run: dict, state: dict, now: str) -> None:
        step = state["step"]
        if step is None or step["output"] is None:
            raise RuntimeError("The step has no complete model output")
        calls = [
            part["id"]
            for part in step["output"]["message"]["content"]
            if part["type"] == "tool_call"
        ]
        if set(calls) != set(step["results"]):
            raise RuntimeError("The step has pending tool results")
        self._event(
            run,
            {
                "type": "agent.step.completed",
                "step_index": step["index"],
                "output": step["output"],
                "assistant_message_id": step["message_id"],
                "tool_result_message_ids": list(step["results"].values()),
                "duration_ms": _duration(step["started_at"], now),
            },
            step_id=step["id"],
            now=now,
        )
        state["step"] = None

    @staticmethod
    def _record_usage(run: dict, state: dict, usage: dict) -> None:
        parsed = Usage.model_validate(usage).model_dump(mode="json")
        for key in USAGE_KEYS:
            previous, current = run["usage"][key], parsed[key]
            run["usage"][key] = (
                previous + current if previous is not None and current is not None else None
            )
        state["model_in_flight"] = False

    async def record_usage(self, rid: str, message_id: str, usage: dict) -> bool:
        """Save confirmed usage even if subsequent output validation rejects the turn."""

        def operation() -> bool:
            run, state, _ = self._run(rid)
            if run["status"] not in {"running", "cancelling"}:
                return False
            step = state["step"]
            if not step or step["message_id"] != message_id:
                raise RuntimeError("Usage does not belong to the current model turn")
            if not state["model_in_flight"]:
                return False
            self._record_usage(run, state, usage)
            self._save_run(run, state)
            return True

        return await self._call(operation)

    async def record_model_output(
        self,
        rid: str,
        message_id: str,
        output: dict,
        final: bool,
        continuation: tuple[str, dict] | None = None,
    ) -> bool:
        def operation() -> bool:
            run, state, _ = self._run(rid)
            if run["status"] != "running":
                return False
            step = state["step"]
            if not step or step["message_id"] != message_id or step["output"] is not None:
                raise RuntimeError("Output does not belong to the current model turn")
            parsed = ModelOutput.model_validate(output).model_dump(mode="json")
            calls = [part for part in parsed["message"]["content"] if part["type"] == "tool_call"]
            if final and (calls or parsed["finish_reason"] not in {"stop", "content_filter"}):
                raise ValueError("Final output must be a complete final response")
            if not final and (not calls or parsed["finish_reason"] != "tool_calls"):
                raise ValueError("Intermediate output must contain complete tool calls")
            now = _now()
            if state["model_in_flight"]:
                self._record_usage(run, state, parsed["usage"])
            step["output"] = parsed
            self._complete_message(run, message_id, parsed["message"]["content"], now)
            if calls and continuation is not None:
                provider, private = continuation
                self._db.execute(
                    "INSERT INTO message_continuations(message_id,provider,state) VALUES(?,?,?)",
                    (
                        message_id,
                        provider,
                        json.dumps(
                            private, ensure_ascii=False, separators=(",", ":"), allow_nan=False
                        ),
                    ),
                )
            if final:
                self._step_completed(run, state, now)
                self._event(
                    run,
                    {
                        "type": "agent.completed",
                        "output_message_id": message_id,
                        "output": parsed,
                        "steps": run["steps"],
                        "tool_calls": run["tool_calls"],
                        "usage": run["usage"],
                        "duration_ms": _duration(run["started_at"], now),
                    },
                    now=now,
                )
                run.update(
                    status="completed", output_message_id=message_id, output=parsed, finished_at=now
                )
                self._touch(run["session_id"], now)
            self._save_run(run, state)
            return True

        return await self._call(operation)

    async def record_sandbox_status(self, rid: str, payload: dict) -> None:
        parsed = SandboxStatusEvent.model_validate(payload).model_dump(mode="json")

        def operation() -> None:
            run, state, _ = self._run(rid)
            if run["status"] not in {"running", "cancelling"}:
                return
            state["sandbox"] = parsed
            self._event(run, parsed)
            self._save_run(run, state)

        await self._call(operation)

    async def begin_tool(self, rid: str, call_id: str, name: str, arguments: dict) -> bool:
        def operation() -> bool:
            run, state, _ = self._run(rid)
            if run["status"] != "running":
                return False
            step = state["step"]
            calls = step["output"]["message"]["content"] if step and step["output"] else []
            call = next((p for p in calls if p["type"] == "tool_call" and p["id"] == call_id), None)
            if (
                call is None
                or call["name"] != name
                or call_id in step["starts"]
                or call_id in step["results"]
            ):
                raise RuntimeError("Tool call is not available for execution")
            now = _now()
            step["starts"][call_id] = now
            run["tool_calls"] += 1
            self._event(
                run,
                {
                    "type": "tool.started",
                    "tool_call_id": call_id,
                    "name": name,
                    "arguments": arguments,
                },
                step_id=step["id"],
                now=now,
            )
            self._save_run(run, state)
            return True

        return await self._call(operation)

    async def complete_tool(
        self, rid: str, call_id: str, name: str, result: dict, error: dict | None, duration_ms: int
    ) -> bool:
        def operation() -> bool:
            run, state, _ = self._run(rid)
            if run["status"] not in {"running", "cancelling"}:
                return False
            step = state["step"]
            if not step or call_id not in step["starts"] or call_id in step["results"]:
                raise RuntimeError("Tool result does not match an unfinished tool")
            parsed = ToolResultPart.model_validate(result).model_dump(mode="json")
            call = next(p for p in step["output"]["message"]["content"] if p.get("id") == call_id)
            if (
                parsed["tool_call_id"] != call_id
                or call["name"] != name
                or bool(parsed["is_error"]) != (error is not None)
            ):
                raise ValueError("Tool result metadata is inconsistent")
            now = _now()
            message = self._new_message(
                run, "tool", "tool", content=[parsed], step_id=step["id"], now=now
            )
            step["results"][call_id] = message["id"]
            self._message_event(run, message, "message.created", now)
            self._event(
                run,
                {
                    "type": "tool.completed",
                    "tool_call_id": call_id,
                    "name": name,
                    "status": "error" if parsed["is_error"] else "success",
                    "result": parsed,
                    "error": error,
                    "duration_ms": max(0, duration_ms),
                },
                step_id=step["id"],
                message_id=message["id"],
                now=now,
            )
            self._save_run(run, state)
            return True

        return await self._call(operation)

    async def complete_step(self, rid: str) -> bool:
        def operation() -> bool:
            run, state, _ = self._run(rid)
            if run["status"] != "running":
                return False
            self._step_completed(run, state, _now())
            self._save_run(run, state)
            return True

        return await self._call(operation)

    def _finish(self, rid: str, status: str, error: dict | None = None) -> dict:
        if status not in {"failed", "cancelled", "interrupted"}:
            raise ValueError("finish only accepts unsuccessful terminal states")
        run, state, _ = self._run(rid)
        if run["status"] in TERMINAL:
            return run
        if run["status"] == "queued" and status == "interrupted":
            raise ValueError("A queued run has no executor to interrupt")
        if status == "cancelled" and run["cancel_requested_at"] is None:
            raise ValueError("A run can only be cancelled after a cancellation request")
        if status == "failed" and run["status"] == "cancelling":
            status = "cancelled"
        if status == "cancelled":
            error = None
        elif error is None:
            error = {
                "code": "executor_lost" if status == "interrupted" else "internal_error",
                "message": "The execution process was interrupted."
                if status == "interrupted"
                else "The run failed.",
                "retryable": False,
            }
        now = _now()
        sandbox = state.get("sandbox")
        if sandbox and sandbox["status"] in {"creating", "running", "releasing"}:
            # A lost executor cannot confirm that its remote container was deleted.
            state["sandbox"] = {
                **sandbox,
                "status": "unknown",
                "error": {
                    "code": "sandbox_state_unknown",
                    "message": "Sandbox termination could not be confirmed.",
                    "retryable": False,
                },
            }
            self._event(run, state["sandbox"], now=now)
        if state["model_in_flight"]:
            run["usage"] = dict.fromkeys(USAGE_KEYS)
        step = state["step"]
        if step is not None:
            message = self._message(rid, step["message_id"])
            if message["status"] == "streaming":
                message.update(
                    status="partial", context_eligible=False, updated_at=now, completed_at=now
                )
                self._save_message(message)
                self._message_event(run, message, "message.updated", now)
            reason = {
                "cancelled": "run_cancelled",
                "failed": "run_failed",
                "interrupted": "executor_lost",
            }[status]
            calls = step["output"]["message"]["content"] if step["output"] else []
            for call in calls:
                if call["type"] != "tool_call" or call["id"] in step["results"]:
                    continue
                began = call["id"] in step["starts"]
                result = {
                    "type": "tool_result",
                    "tool_call_id": call["id"],
                    "is_error": True,
                    "content": _dump(
                        {
                            "code": "tool_outcome_unknown" if began else "tool_not_started",
                            "message": (
                                "Execution stopped before the result was confirmed. The external "
                                "action may have occurred; do not assume it is safe to repeat."
                            )
                            if began
                            else "Execution stopped before this tool was started.",
                        }
                    ),
                }
                tool_message = self._new_message(
                    run, "tool", "runtime", content=[result], step_id=step["id"], now=now
                )
                step["results"][call["id"]] = tool_message["id"]
                self._message_event(run, tool_message, "message.created", now)
                payload = {
                    "type": "tool.interrupted" if began else "tool.skipped",
                    "tool_call_id": call["id"],
                    "name": call["name"],
                    "reason": reason,
                }
                if began:
                    payload["outcome"] = "unknown"
                self._event(
                    run, payload, step_id=step["id"], message_id=tool_message["id"], now=now
                )
            payload = {
                "type": f"agent.step.{status}",
                "step_index": step["index"],
                "duration_ms": _duration(step["started_at"], now),
            }
            if error is not None:
                payload["error"] = error
            self._event(run, payload, step_id=step["id"], now=now)
        event_type = {
            "failed": "agent.error",
            "cancelled": "agent.cancelled",
            "interrupted": "agent.interrupted",
        }[status]
        payload = {
            "type": event_type,
            "steps": run["steps"],
            "tool_calls": run["tool_calls"],
            "usage": run["usage"],
            "duration_ms": _duration(run["started_at"], now),
        }
        if error is not None:
            payload["error"] = error
        else:
            payload["reason"] = "user_requested"
        self._event(run, payload, now=now)
        run.update(status=status, error=error, finished_at=now)
        state.update(step=None, model_in_flight=False)
        self._save_run(run, state)
        self._touch(run["session_id"], now)
        return run

    async def finish(self, rid: str, status: str, error: dict | None = None) -> dict:
        return await self._call(lambda: self._finish(rid, status, error))

    async def cancel(self, owner: str, rid: str) -> dict:
        def operation() -> dict:
            run, state, _ = self._run(rid, owner)
            if run["status"] in TERMINAL or run["status"] == "cancelling":
                return run
            now = _now()
            run["cancel_requested_at"] = now
            self._event(
                run, {"type": "agent.cancel_requested", "reason": "user_requested"}, now=now
            )
            queued = run["status"] == "queued"
            if not queued:
                run["status"] = "cancelling"
            self._save_run(run, state)
            return self._finish(rid, "cancelled") if queued else run

        return await self._call(operation)

    async def events(
        self, owner: str, rid: str, after_sequence: int, limit: int = 200
    ) -> list[dict]:
        def operation() -> list[dict]:
            self._run(rid, owner)
            return [
                json.loads(row[0])
                for row in self._db.execute(
                    "SELECT data FROM run_events WHERE run_id=? AND sequence>? "
                    "ORDER BY sequence LIMIT ?",
                    (rid, after_sequence, limit),
                ).fetchall()
            ]

        return await self._call(operation)
