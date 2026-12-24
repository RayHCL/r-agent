"""OpenSandbox execution boundary; only a session's read-only workspace is mounted."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import shlex
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from time import monotonic
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

from opensandbox.config import ConnectionConfig
from opensandbox.exceptions import SandboxApiException
from opensandbox.manager import SandboxManager
from opensandbox.models.execd import ExecutionHandlers, RunCommandOpts
from opensandbox.models.sandboxes import Host, NetworkPolicy, SandboxFilter, Volume
from opensandbox.sandbox import Sandbox
from opensandbox.transport import RetryPolicy

from app.docker_readiness import wait_for_docker
from app.sandbox_tools import FILE_TOOL_NAMES
from app.tool_context import ToolContext
from app.tools import MAX_TOOL_OUTPUT_BYTES, ToolFailure, ToolOutput

logger = logging.getLogger(__name__)
SandboxFactory = Callable[..., Awaitable[Any]]
StatusCallback = Callable[[str, dict], Awaitable[None]]


def _reject_nonfinite(_: str):
    raise ValueError("Non-finite JSON values are invalid")


@dataclass
class _RunSandbox:
    binding: tuple[str, str, Path]
    run_id: str
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    creation: asyncio.Task | None = None
    sandbox: Any = None
    expires_at: float = 0
    poisoned: bool = False
    remote_id: str | None = None
    creation_uncertain: bool = False
    create_rejected: bool = False
    lease_id: str | None = None
    started_at: float = 0
    reported_id: str | None = None


async def _drain(task: asyncio.Task):
    """Finish a bounded remote cleanup despite repeated cancellation of its caller."""
    while True:
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            if task.done():
                return task.result()


class OpenSandboxBackend:
    """One lazily-created container per Run; bind-mounted files outlive containers.

    The SDK owns the HTTP protocol. A command is never retried or run on the host.
    A failed cleanup retains its handle so the Run's finalizer can retry and must
    not claim that execution stopped before termination was confirmed.
    """

    def __init__(
        self,
        settings,
        *,
        sandbox_factory: SandboxFactory | None = None,
        manager_factory: SandboxFactory | None = None,
        status_callback: StatusCallback | None = None,
    ):
        self._url = settings.opensandbox_url.rstrip("/")
        self._image = settings.opensandbox_image
        self._api_key = settings.opensandbox_api_key
        self._ttl = settings.opensandbox_timeout_seconds
        self._request_timeout = settings.opensandbox_request_timeout_seconds
        self._ready_timeout = settings.opensandbox_ready_timeout_seconds
        self._docker_socket = getattr(settings, "opensandbox_docker_socket", None)
        self._tool_timeout = settings.opensandbox_tool_timeout_seconds
        self._ocr = settings.ocr.model_copy(deep=True)
        self._memory = settings.opensandbox_memory
        self._factory = sandbox_factory or Sandbox.create
        self._manager_factory = manager_factory or SandboxManager.create
        self._runs: dict[str, _RunSandbox] = {}
        self._closed = False
        self._status_callback = status_callback

    def set_status_callback(self, callback: StatusCallback) -> None:
        self._status_callback = callback

    async def _status(self, entry: _RunSandbox, status: str, error: dict | None = None):
        if self._status_callback is None or entry.lease_id is None:
            return
        entry.reported_id = entry.remote_id or entry.reported_id
        try:
            await self._status_callback(entry.run_id, {
                "type": "sandbox.status",
                "lease_id": entry.lease_id,
                "sandbox_id": entry.reported_id,
                "status": status,
                "duration_ms": max(0, int((monotonic() - entry.started_at) * 1000)),
                "error": error,
            })
        except Exception:
            # Observability must never prevent terminating a remote process.
            logger.warning("Sandbox status could not be persisted")

    def snapshot(self) -> dict:
        return {
            "backend": "opensandbox-docker",
            "url": self._url,
            "image": self._image,
            "timeout_seconds": self._ttl,
            "request_timeout_seconds": self._request_timeout,
            "ready_timeout_seconds": self._ready_timeout,
            "tool_timeout_seconds": self._tool_timeout,
            "resource": {"cpu": "1", "memory": self._memory},
            "ocr": self._ocr.model_dump(mode="json"),
            "workspace_mount": "/workspace",
            "workspace_read_only": True,
            "worker_protocol": 1,
        }

    def _connection(self) -> ConnectionConfig:
        url = urlsplit(self._url)
        return ConnectionConfig(
            domain=url.netloc,
            protocol=url.scheme,
            api_key=self._api_key.get_secret_value() if self._api_key else None,
            request_timeout=timedelta(seconds=self._request_timeout),
            use_server_proxy=True,
            disable_metrics=True,
            retry_policy=RetryPolicy(max_retries=0),
        )

    async def _create(self, context: ToolContext, entry: _RunSandbox):
        # Bound startup separately from command time. Shielded callers drain this
        # task on stop to obtain and destroy a container created during the race.
        connection = self._connection()

        async def observe_create(response):
            if response.request.method != "POST" or response.request.url.path != "/v1/sandboxes":
                return
            if response.status_code == 202:
                await response.aread()
                try:
                    remote_id = response.json().get("id")
                    if isinstance(remote_id, str) and remote_id:
                        entry.remote_id = remote_id
                except (ValueError, AttributeError):
                    pass
            elif 400 <= response.status_code < 500 and response.status_code != 408:
                # Only the creation response itself establishes rejection. An
                # endpoint/health-check 404 may follow a successful creation.
                entry.create_rejected = True

        connection.event_hooks = {"response": [observe_create]}
        entry.creation_uncertain = True
        entry.create_rejected = False
        async with asyncio.timeout(self._request_timeout + self._ready_timeout + 1):
            return await self._factory(
                self._image,
                connection_config=connection,
                timeout=timedelta(seconds=self._ttl),
                ready_timeout=timedelta(seconds=self._ready_timeout),
                resource={"cpu": "1", "memory": self._memory},
                metadata={"r-agent-run": context.run_id},
                entrypoint=["/bin/sh", "-c", "exec sleep infinity"],
                volumes=[
                    Volume(
                        name="session-workspace",
                        host=Host(path=str(context.workspace_root)),
                        mount_path="/workspace",
                        read_only=True,
                    )
                ],
                network_policy=NetworkPolicy(defaultAction="deny", egress=[]),
            )

    async def _obtain(self, entry: _RunSandbox, context: ToolContext):
        if entry.poisoned:
            raise ToolFailure(
                "sandbox_cleanup_failed", "Sandbox termination could not be confirmed.", True
            )
        # The backend never replays a command. It may replace an idle expired
        # container before a new call; the same persistent workspace is mounted.
        budget = max(self._tool_timeout, self._ocr.timeout_seconds if self._ocr.enabled else 0)
        if entry.sandbox is not None and entry.expires_at <= monotonic() + budget + 1:
            await self._destroy(entry)
        if entry.sandbox is None:
            entry.lease_id = uuid4().hex
            entry.started_at = monotonic()
            entry.reported_id = None
            await self._status(entry, "creating")
            if self._docker_socket is not None:
                # No create request has been sent yet. A wake-up failure or
                # cancellation must not be misreported as uncertain termination.
                entry.create_rejected = True
                await wait_for_docker(self._docker_socket, self._ready_timeout)
            entry.creation = asyncio.create_task(self._create(context, entry))
            started = monotonic()
            entry.sandbox = await asyncio.shield(entry.creation)
            entry.remote_id = entry.sandbox.id
            entry.creation_uncertain = False
            entry.creation = None
            entry.expires_at = started + self._ttl
            await self._status(entry, "running")
        return entry.sandbox

    async def execute(self, name: str, arguments: dict, context: ToolContext) -> ToolOutput:
        context.check_cancelled()
        if self._closed:
            raise ToolFailure("sandbox_unavailable", "The sandbox service is unavailable.", True)
        if name not in FILE_TOOL_NAMES:
            raise ToolFailure("tool_not_allowed", "The requested sandbox tool is not allowed.")
        if name == "ocr_file" and not self._ocr.enabled:
            raise ToolFailure("ocr_disabled", "OCR is disabled in this deployment.")
        binding = (context.owner_id, context.session_id, context.workspace_root)
        entry = self._runs.setdefault(context.run_id, _RunSandbox(binding, context.run_id))
        if entry.binding != binding:
            raise ToolFailure("invalid_tool_context", "The execution workspace does not match.")
        try:
            async with entry.lock:
                context.check_cancelled()
                if self._closed or self._runs.get(context.run_id) is not entry:
                    raise ToolFailure("sandbox_unavailable", "The execution sandbox was released.")
                sandbox = await self._obtain(entry, context)
                context.check_cancelled()
                return await self._command(sandbox, name, arguments)
        except asyncio.CancelledError:
            context.cancel()
            try:
                await _drain(asyncio.create_task(self.release_run(context.run_id)))
            except Exception:
                # Keep the lease for the Run finalizer. Cancellation must still
                # propagate; turning it into a tool error would resume the Agent.
                logger.error("Sandbox termination pending after cancellation")
            raise
        except Exception as exc:
            await self.release_run(context.run_id)
            if isinstance(exc, ToolFailure):
                raise
            if isinstance(exc, TimeoutError):
                raise ToolFailure("sandbox_timeout", "Sandbox execution timed out.", True) from None
            raise ToolFailure(
                "sandbox_unavailable", "The sandbox could not execute the tool.", True
            ) from None

    async def _command(self, sandbox, name: str, arguments: dict) -> ToolOutput:
        timeout = self._ocr.timeout_seconds if name == "ocr_file" else self._tool_timeout
        payload = base64.b64encode(
            json.dumps(arguments, ensure_ascii=False, allow_nan=False).encode("utf-8")
        ).decode("ascii")
        chunks: list[str] = []
        output_bytes = 0
        overflow = False

        async def stdout(message):
            nonlocal output_bytes, overflow
            output_bytes += len(message.text.encode("utf-8"))
            # Worker writes exactly one JSON document followed by a newline.
            if output_bytes > MAX_TOOL_OUTPUT_BYTES + 1:
                overflow = True
                raise ToolFailure(
                    "tool_output_too_large", "The tool result exceeds its output limit."
                )
            chunks.append(message.text)

        async def stderr(message):
            nonlocal output_bytes, overflow
            output_bytes += len(message.text.encode("utf-8"))
            if output_bytes > MAX_TOOL_OUTPUT_BYTES + 1:
                overflow = True
                raise ToolFailure(
                    "tool_output_too_large", "The tool result exceeds its output limit."
                )

        try:
            async with asyncio.timeout(timeout):
                # Released execd v1.1.0 accepts shell command text, while the SDK
                # also exposes newer argv support. Quote the fixed executable and
                # enum tool name plus base64 JSON; no raw model text enters shell
                # syntax. Keep -I so workspace files cannot shadow the worker.
                argv = ["/usr/local/bin/python", "-I", "-m", "app.sandbox_worker", name, payload]
                if name == "ocr_file":
                    argv.append(base64.b64encode(self._ocr.model_dump_json().encode()).decode())
                command = shlex.join(argv)
                result = await sandbox.commands.run(
                    command,
                    opts=RunCommandOpts(
                        working_directory="/workspace",
                        timeout=timedelta(seconds=timeout),
                    ),
                    handlers=ExecutionHandlers(
                        on_stdout=stdout, on_stderr=stderr, skip_accumulation=True
                    ),
                )
        except Exception:
            # SDK may wrap callback failures. Preserve our public bound error.
            if overflow:
                raise ToolFailure(
                    "tool_output_too_large", "The tool result exceeds its output limit."
                ) from None
            raise
        if result.error is not None or result.exit_code not in (None, 0):
            raise ToolFailure("sandbox_execution_failed", "The sandbox worker failed.")
        # A truncated SSE response must never turn into a successful tool result.
        if result.complete is None:
            raise ToolFailure(
                "sandbox_invalid_result", "The sandbox returned an incomplete result."
            )
        return self._decode("".join(chunks))

    @staticmethod
    def _decode(output: str) -> ToolOutput:
        try:
            value = json.loads(output, parse_constant=_reject_nonfinite)
            if not isinstance(value, dict) or type(value.get("ok")) is not bool:
                raise ValueError
            if type(value.get("truncated")) is not bool:
                raise ValueError
            if value["ok"]:
                if set(value) != {"ok", "data", "truncated"} or not isinstance(value["data"], dict):
                    raise ValueError
                return ToolOutput(value["data"], value["truncated"])
            if set(value) != {"ok", "error", "truncated"} or value["truncated"]:
                raise ValueError
            error = value["error"]
            if not isinstance(error, dict) or set(error) != {"code", "message", "retryable"}:
                raise ValueError
            failure = ToolFailure(error["code"], error["message"], error["retryable"])
        except (ValueError, TypeError, KeyError, UnicodeError, RecursionError):
            raise ToolFailure(
                "sandbox_invalid_result", "The sandbox returned an invalid result."
            ) from None
        raise failure

    async def _destroy(self, entry: _RunSandbox) -> None:
        await self._status(entry, "releasing")
        try:
            await self._destroy_resources(entry)
        except Exception:
            await self._status(entry, "unknown", {
                "code": "sandbox_cleanup_failed",
                "message": "Sandbox termination could not be confirmed.",
                "retryable": True,
            })
            raise
        if entry.create_rejected:
            await self._status(entry, "failed", {
                "code": "sandbox_creation_failed",
                "message": "The sandbox could not be created.",
                "retryable": True,
            })
        else:
            await self._status(entry, "released")

    async def _destroy_resources(self, entry: _RunSandbox) -> None:
        if entry.creation is not None:
            try:
                entry.sandbox = await _drain(entry.creation)
                entry.remote_id = entry.sandbox.id
                entry.reported_id = entry.remote_id
                entry.creation_uncertain = False
            except (Exception, asyncio.CancelledError):
                # SDK initialization cleanup only logs deletion failures; retain
                # uncertainty until our own control-plane cleanup is confirmed.
                entry.poisoned = True
            finally:
                entry.creation = None
        if entry.sandbox is None:
            if entry.creation_uncertain:
                await self._reconcile_creation(entry)
            return
        entry.poisoned = True
        for attempt in range(2):
            try:
                async with asyncio.timeout(self._request_timeout):
                    await entry.sandbox.kill()
                break
            except SandboxApiException as exc:
                if exc.status_code == 404:
                    break
                if attempt:
                    raise ToolFailure(
                        "sandbox_cleanup_failed",
                        "Sandbox termination could not be confirmed.",
                        True,
                    ) from None
            except Exception:
                if attempt:
                    raise ToolFailure(
                        "sandbox_cleanup_failed",
                        "Sandbox termination could not be confirmed.",
                        True,
                    ) from None
        try:
            async with asyncio.timeout(self._request_timeout):
                await entry.sandbox.close()
        except Exception:
            # kill has succeeded. Closing local clients cannot leave execution alive.
            logger.warning("Sandbox client cleanup failed after termination")
        entry.sandbox = None
        entry.remote_id = None
        entry.poisoned = False

    async def _reconcile_creation(self, entry: _RunSandbox) -> None:
        if entry.create_rejected and entry.remote_id is None:
            entry.creation_uncertain = False
            entry.poisoned = False
            return
        entry.poisoned = True
        manager = None
        try:
            async with asyncio.timeout(self._request_timeout):
                manager = await self._manager_factory(connection_config=self._connection())
            if entry.remote_id is not None:
                ids = [entry.remote_id]
            else:
                async with asyncio.timeout(self._request_timeout):
                    matches = await manager.list_sandbox_infos(
                        SandboxFilter(metadata={"r-agent-run": entry.run_id}, page=1, page_size=100)
                    )
                # There is only one non-retried creation per lease. A missing
                # response followed by an empty listing is still ambiguous: a
                # timed-out request may finish later on the server.
                if not matches.sandbox_infos or matches.pagination.has_next_page:
                    raise ValueError("Creation outcome remains unknown")
                if any(
                    (info.metadata or {}).get("r-agent-run") != entry.run_id
                    for info in matches.sandbox_infos
                ):
                    raise ValueError("Metadata query returned an unrelated sandbox")
                ids = [info.id for info in matches.sandbox_infos]
            for sandbox_id in ids:
                entry.reported_id = sandbox_id
                try:
                    async with asyncio.timeout(self._request_timeout):
                        await manager.kill_sandbox(sandbox_id)
                except SandboxApiException as exc:
                    if exc.status_code != 404:
                        raise
            entry.creation_uncertain = False
            entry.remote_id = None
            entry.poisoned = False
        except Exception:
            raise ToolFailure(
                "sandbox_cleanup_failed", "Sandbox termination could not be confirmed.", True
            ) from None
        finally:
            if manager is not None:
                try:
                    async with asyncio.timeout(self._request_timeout):
                        await manager.close()
                except Exception:
                    logger.warning("Sandbox reconciliation client cleanup failed")

    async def release_run(self, run_id: str) -> None:
        entry = self._runs.get(run_id)
        if entry is None:
            return

        async def release():
            async with entry.lock:
                await self._destroy(entry)
                if self._runs.get(run_id) is entry:
                    del self._runs[run_id]

        cleanup = asyncio.create_task(release())
        try:
            await asyncio.shield(cleanup)
        except asyncio.CancelledError:
            await _drain(cleanup)
            raise

    async def close(self) -> None:
        self._closed = True
        results = await asyncio.gather(
            *(self.release_run(run_id) for run_id in tuple(self._runs)), return_exceptions=True
        )
        if any(isinstance(result, BaseException) for result in results):
            raise ToolFailure(
                "sandbox_cleanup_failed", "Some sandbox terminations could not be confirmed.", True
            )
