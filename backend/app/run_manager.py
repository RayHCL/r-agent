"""Own persistent execution independently of HTTP requests and event subscribers."""

import asyncio
import hashlib
import json
import logging
from collections.abc import Awaitable
from contextlib import aclosing
from pathlib import Path
from typing import TypeVar

from app.attachment_context import with_attachment_context
from app.config import ModelConfig
from app.context_builder import ContextBuilder
from app.context_compaction import cutoff_for, summarize, summary_record, valid_summary
from app.context_policy import policy_from_snapshot
from app.context_usage import ContextUsage, ContextUsageRequest
from app.contracts import CompletedEvent, GenerationOptions, ToolCallPart, ToolDefinition
from app.errors import GatewayError
from app.persistence import PersistenceError, Repository
from app.prompt_security import PROMPT_POLICY_VERSION
from app.result_reader import READ_RESULT
from app.run_policy import RunPolicy, time_limit
from app.sandbox_tools import FILE_TOOL_NAMES, SandboxBackend
from app.service import ModelService
from app.session_contracts import CreateRun, RunBudget
from app.session_titles import SessionTitles
from app.skill_runtime import SKILL_TOOL_NAMES, skill_registry
from app.skill_settings import SkillStore
from app.tool_context import ToolContext
from app.tools import ExternalTool, PreparedToolCall, ToolFailure, ToolRegistry
from app.transport import protocol_error
from app.workspaces import SessionWorkspaces

logger = logging.getLogger(__name__)
T = TypeVar("T")
TOOL_APPROVAL_TIMEOUT_SECONDS = 600


class RunStopped(Exception):
    """A transaction observed a stop or terminal state before scheduling more work."""


class RunManager:
    def __init__(
        self,
        repository: Repository,
        service: ModelService,
        tools: ToolRegistry,
        *,
        skills: SkillStore | None = None,
        session_titles: SessionTitles | None = None,
        workspace_root: Path | None = None,
        sandbox_backend: SandboxBackend | None = None,
        default_max_steps: int | None = 8,
        max_concurrent_runs: int = 4,
    ) -> None:
        self.repository = repository
        self.service = service
        self.tools = tools
        self.context_builder = ContextBuilder()
        self.skills = skills
        self.session_titles = session_titles
        self.workspace_root = workspace_root.expanduser().resolve() if workspace_root else None
        self.sandbox_backend = sandbox_backend
        self.default_max_steps = default_max_steps
        self.max_concurrent_runs = max_concurrent_runs
        self.tasks: dict[str, asyncio.Task] = {}
        self._unfinalized: set[str] = set()
        self._wake = asyncio.Event()
        self._dispatcher: asyncio.Task | None = None
        self._closing = False

    async def start(self) -> None:
        # Repository.open owns the database's exclusive process lock. Only its owner
        # may recover work left by an executor that no longer exists.
        await self.repository.recover()
        self._dispatcher = asyncio.create_task(self._dispatch(), name="persistent-run-dispatcher")

    async def context_usage(
        self,
        owner: str,
        session_id: str,
        body: ContextUsageRequest,
    ) -> ContextUsage:
        async with self.service.configuration_lock:
            session, history, has_files, run, snapshot = await self.repository.context_snapshot(
                owner, session_id
            )
            if run is not None:
                # Read frozen definitions even if the user changes next-turn settings.
                model = ModelConfig.model_validate(snapshot["model_config"])
                skills = snapshot.get("skill_configs", [])
                custom_system_prompt = snapshot.get("custom_system_prompt", "")
                definitions = [
                    ToolDefinition.model_validate(entry["definition"])
                    for entry in snapshot["tool_configs"]
                ]
                options = GenerationOptions.model_validate(run["config"]["options"])
                policy = policy_from_snapshot(snapshot, run["config"]["options"])
            else:
                configured = self.service.models.get(body.model)
                if configured is None:
                    raise GatewayError("model_not_found", "Unknown model alias.", 404)
                model = configured.model_copy(deep=True)
                skills = self.skills.snapshots(session["skill_ids"]) if self.skills else []
                custom_system_prompt = await self._custom_prompt(session)
                selected = self._selected_tools(body.tools, has_files, model.supports_tools)
                definitions = self.tools.definitions(selected)
                options = body.options
                policy = None
        plan = await asyncio.to_thread(
            self.context_builder.build,
            session_id=session_id,
            model=model,
            active_run_id=session["active_run_id"],
            history=history,
            skills=skills,
            custom_system_prompt=custom_system_prompt,
            definitions=definitions,
            options=options,
            policy=policy,
            compaction=await self.repository.compaction(session_id),
            automatic=True,
        )
        if run and await self.repository.compacting(run["id"]):
            plan.usage.compaction = "compacting"
        return plan.usage

    async def _custom_prompt(self, session: dict) -> str:
        prompt = session.get("system_prompt")
        if prompt is not None:
            return prompt
        return (await self.repository.prompt_configuration())["system_prompt"]

    def _selected_tools(self, names: list[str], has_files: bool, supports_tools: bool) -> list[str]:
        if SKILL_TOOL_NAMES.intersection(names) or READ_RESULT in names:
            raise GatewayError(
                "tool_not_allowed", "These tool names are reserved for internal tools.", 422
            )
        self.tools.definitions(names)
        selected = list(dict.fromkeys(names))
        if has_files and supports_tools:
            available = {tool.name for tool in self.tools.list_definitions()}
            selected += sorted((FILE_TOOL_NAMES & available).difference(selected))
        return selected

    async def close(self) -> None:
        self._closing = True
        if self._dispatcher is not None:
            self._dispatcher.cancel()
            await asyncio.gather(self._dispatcher, return_exceptions=True)
        tasks = list(self.tasks.values())
        for task in tasks:
            if not task.cancelling():
                task.cancel()
        # Tool handlers must cooperate with async cancellation. Keep database and
        # upstream clients alive until their execution and durable cleanup finish.
        await asyncio.gather(*tasks, return_exceptions=True)
        await self._reconcile_finished_tasks()

    async def submit(
        self,
        session_id: str,
        body: CreateRun,
        idempotency_key: str,
        request_id: str,
        owner: str = "local",
    ) -> tuple[dict, bool]:
        # Model updates and Run creation share one boundary: a configuration
        # cannot change after validation but before its queued Run is committed.
        async with self.service.configuration_lock:
            result = await self._submit(session_id, body, idempotency_key, request_id, owner)
            if self.session_titles is not None:
                await self._finalize(
                    self.session_titles.schedule(owner, session_id), propagate_cancellation=True
                )
            return result

    async def _submit(
        self,
        session_id: str,
        body: CreateRun,
        idempotency_key: str,
        request_id: str,
        owner: str,
    ) -> tuple[dict, bool]:
        encoded = json.dumps(
            body.model_dump(mode="json", exclude_unset=True),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        fingerprint = hashlib.sha256(encoded.encode()).hexdigest()
        existing = await self.repository.lookup_submission(
            owner, session_id, idempotency_key, fingerprint
        )
        if existing is not None:
            return existing, False
        session = await self.repository.get_session(owner, session_id)
        conflict = None
        if session["status"] != "active":
            conflict = PersistenceError("session_archived", "The session is archived.", 409)
        elif session["active_run_id"] is not None:
            conflict = PersistenceError(
                "session_busy",
                "The session already has an active run.",
                409,
                details={"active_run_id": session["active_run_id"]},
            )
        elif body.expected_last_message_sequence != session["last_message_sequence"]:
            conflict = PersistenceError(
                "session_history_conflict", "The session history has changed.", 409
            )
        if conflict is not None:
            # A concurrent identical request may have committed after our first
            # lookup. Idempotency takes precedence over history/active conflicts.
            existing = await self.repository.lookup_submission(
                owner, session_id, idempotency_key, fingerprint
            )
            if existing is not None:
                return existing, False
            raise conflict
        history_cutoff = (
            await self.repository.revision_cutoff(owner, session_id, body.revision_of)
            if body.revision_of
            else body.expected_last_message_sequence
        )
        history = await self.repository.context(owner, session_id, cutoff=history_cutoff)
        skill_ids = body.skills if "skills" in body.model_fields_set else session["skill_ids"]
        if skill_ids and self.skills is None:
            raise GatewayError("skill_not_found", "The skill was not found.", 404)
        skill_configs = self.skills.snapshots(skill_ids) if self.skills is not None else []
        model = self.service.models.get(body.model)
        if model is None:
            raise GatewayError("model_not_found", "Unknown model alias.", 404)
        attachments = await self.repository.get_session_files(owner, session_id, body.attachments)
        if attachments and not model.supports_tools:
            raise GatewayError(
                "attachments_require_tools", "Attachments require a model with tool support.", 422
            )
        # Follow-up questions can refer to earlier files without uploading again.
        has_files = bool(attachments) or await self.repository.has_message_attachments(
            owner, session_id, history_cutoff
        )
        selected_tools = self._selected_tools(body.tools, has_files, model.supports_tools)
        definitions = self.tools.definitions(selected_tools)
        custom_system_prompt = await self._custom_prompt(session)
        plan = await asyncio.to_thread(
            self.context_builder.build,
            session_id=session_id,
            model=model,
            skills=skill_configs,
            custom_system_prompt=custom_system_prompt,
            definitions=definitions,
            history=history
            + [with_attachment_context(body.input.model_dump(mode="json"), attachments)],
            options=body.options,
            compaction=await self.repository.compaction(session_id),
            automatic=True,
        )
        adapter = self.service.prepare(plan.request(allow_compaction=True))
        config = {
            "model": body.model,
            "protocol": adapter.config.protocol,
            "tools": selected_tools,
            "budget": body.budget.model_dump(),
            "skills": [
                {key: skill[key] for key in ("id", "name", "digest")} for skill in skill_configs
            ],
            "options": plan.options.model_dump(mode="json"),
            "max_steps": (
                body.max_steps if "max_steps" in body.model_fields_set else self.default_max_steps
            ),
        }
        snapshot = {
            "owner_id": owner,
            "model_config": model.model_dump(mode="json"),
            "tool_configs": self.tools.snapshot(selected_tools),
            "system_prompt": [
                m.model_dump(mode="json") for m in plan.messages if m.role == "system"
            ],
            "custom_system_prompt": custom_system_prompt,
            "prompt_policy_version": PROMPT_POLICY_VERSION,
            "skill_configs": skill_configs,
            "context_policy": plan.policy.model_dump(mode="json"),
        }
        if attachments:
            snapshot["attachment_configs"] = attachments
        if self.workspace_root is not None:
            workspace = SessionWorkspaces(self.workspace_root).ensure(owner, session_id)
            snapshot["tool_context"] = {"workspace_root": str(workspace)}
        if FILE_TOOL_NAMES.intersection(selected_tools) and self.sandbox_backend is not None:
            snapshot["sandbox_config"] = self.sandbox_backend.snapshot()
        # The repository repeats idempotency, history and active-run checks inside
        # one write transaction; the validation reads above never provide the lock.
        run, created = await self.repository.create_run(
            owner,
            session_id,
            idempotency_key,
            fingerprint,
            request_id,
            body.expected_last_message_sequence,
            config,
            snapshot,
            body.input.model_dump(mode="json"),
            attachments=attachments,
            revision_of=body.revision_of,
        )
        self._wake.set()
        return run, created

    async def cancel(self, owner: str, run_id: str) -> dict:
        run = await self.repository.cancel(owner, run_id)
        if run["status"] == "cancelling":
            task = self.tasks.get(run_id)
            if task is not None and not task.cancelling():
                task.cancel()
        self._wake.set()
        return run

    async def _dispatch(self) -> None:
        while not self._closing:
            self._wake.clear()
            try:
                await self._reconcile_finished_tasks()
                # Poll durable cancellation too: correctness does not depend on
                # the request's in-memory wakeup reaching this process.
                for run_id, task in list(self.tasks.items()):
                    if task.done():
                        continue
                    run = await self.repository.get_run(None, run_id)
                    if run["status"] == "cancelling" and not task.cancelling():
                        task.cancel()
                for run_id in await self.repository.queued():
                    if len(self.tasks) + len(self._unfinalized) >= self.max_concurrent_runs:
                        break
                    if run_id not in self.tasks:
                        task = asyncio.create_task(self._execute(run_id), name=f"run:{run_id}")
                        self.tasks[run_id] = task
                        task.add_done_callback(lambda done, rid=run_id: self._done(rid, done))
            except PersistenceError:
                logger.error("Persistent run dispatch could not access storage")
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=0.1)
            except TimeoutError:
                pass

    def _done(self, run_id: str, task: asyncio.Task) -> None:
        self.tasks.pop(run_id, None)
        if task.cancelled() or task.exception() is not None:
            self._unfinalized.add(run_id)
            logger.error("Persistent executor stopped before durable finalization")
        self._wake.set()

    async def _reconcile_finished_tasks(self) -> None:
        # Only tasks known to have ended can be reconciled. Never reclaim a live
        # executor or rerun its tools because a database write temporarily failed.
        for run_id in tuple(self._unfinalized):
            run = await self.repository.get_run(None, run_id)
            if run["status"] in {"running", "cancelling"}:
                await self.repository.finish(
                    run_id,
                    "interrupted",
                    {
                        "code": "executor_lost",
                        "message": "Execution ended before its result was confirmed.",
                        "retryable": False,
                    },
                )
            self._unfinalized.discard(run_id)

    @staticmethod
    async def _finalize(operation: Awaitable[T], *, propagate_cancellation: bool = False) -> T:
        # A cancel request can arrive while an exception handler is waiting for
        # the database lock. That second cancellation must not orphan the Run.
        cleanup = asyncio.create_task(operation)
        cancelled = False
        while True:
            try:
                result = await asyncio.shield(cleanup)
                break
            except asyncio.CancelledError:
                cancelled = True
                if cleanup.done():
                    result = cleanup.result()
                    break
        # Already-observed tool results and usage must commit before stopping,
        # but they must not swallow a shutdown/cancel and start further work.
        if cancelled and propagate_cancellation:
            raise asyncio.CancelledError
        return result

    @staticmethod
    def _require(accepted: bool) -> None:
        if not accepted:
            raise RunStopped()

    def _validate_snapshot(self, run: dict, snapshot: dict) -> None:
        model = self.service.models.get(run["config"]["model"])
        try:
            same_tools = self.tools.snapshot(run["config"]["tools"]) == snapshot["tool_configs"]
            # Context policy and resolved output are frozen independently. A
            # changed default after restart must not reinterpret queued work.
            budget_fields = {"context_window_tokens", "default_max_output_tokens"}
            same_model = model is not None and model.model_dump(
                mode="json", exclude=budget_fields
            ) == (
                ModelConfig.model_validate(snapshot["model_config"]).model_dump(
                    mode="json", exclude=budget_fields
                )
            )
        except (GatewayError, ValueError):
            same_tools = False
            same_model = False
        saved_context = snapshot.get("tool_context")
        if saved_context is None:
            # Older snapshots may resume only when every selected tool works
            # without a workspace. Never grant a new directory to an old file call.
            try:
                same_context = not self.tools.requires_context(run["config"]["tools"])
            except GatewayError:
                same_context = False
        else:
            same_context = (
                isinstance(saved_context, dict)
                and self.workspace_root is not None
                and saved_context.get("workspace_root")
                == str(
                    SessionWorkspaces(self.workspace_root).path_for(
                        snapshot["owner_id"], run["session_id"]
                    )
                )
            )
        same_sandbox = not FILE_TOOL_NAMES.intersection(run["config"]["tools"]) or (
            self.sandbox_backend is not None
            and snapshot.get("sandbox_config") == self.sandbox_backend.snapshot()
        )
        if not same_model or not same_tools or not same_context or not same_sandbox:
            raise GatewayError(
                "configuration_unavailable", "The saved execution configuration is unavailable."
            )

    async def _execute(self, run_id: str) -> None:
        try:
            run, snapshot = await self.repository.load_run(run_id)
            if self.session_titles is not None:
                session = await self.repository.get_session(snapshot["owner_id"], run["session_id"])
                if session["title_status"] == "default":
                    # A disconnected POST may commit the Run before reaching its
                    # naming hook. The owned executor repairs that small gap.
                    await self._finalize(
                        self.session_titles.schedule(snapshot["owner_id"], run["session_id"]),
                        propagate_cancellation=True,
                    )
            self._validate_snapshot(run, snapshot)
            if not await self.repository.claim(run_id):
                return
            limits = RunBudget.model_validate(run["config"].get("budget") or {})
            timer = asyncio.timeout(limits.max_active_seconds)
            try:
                async with timer:
                    await self._drive(run_id, run, snapshot, RunPolicy(limits, timer))
            except TimeoutError:
                if timer.expired():
                    raise time_limit() from None
                raise
        except asyncio.CancelledError:
            await self._finalize(self._finish_stopped(run_id))
        except RunStopped:
            await self._finalize(self._finish_stopped(run_id))
        except Exception as exc:
            cleanup_failed = False
            try:
                await self._release_sandbox(run_id)
            except Exception:
                cleanup_failed = True
            if cleanup_failed or (
                isinstance(exc, ToolFailure) and exc.code == "sandbox_cleanup_failed"
            ):
                error = {
                    "code": "sandbox_cleanup_failed",
                    "message": "Sandbox termination could not be confirmed.",
                    "retryable": True,
                }
            elif isinstance(exc, (GatewayError, ToolFailure)):
                error = exc.detail.model_dump(mode="json")
            else:
                logger.error("Persistent Agent exception: %s", type(exc).__name__)
                error = {
                    "code": "internal_error",
                    "message": "An internal error occurred.",
                    "retryable": False,
                }
            current = await self._finalize(self.repository.get_run(None, run_id))
            status = (
                "interrupted"
                if error["code"] == "sandbox_cleanup_failed" and current["status"] != "queued"
                else "failed"
            )
            await self._finalize(self.repository.finish(run_id, status, error))

    async def _drive(self, run_id: str, run: dict, snapshot: dict, policy: RunPolicy) -> None:
        owner = snapshot["owner_id"]
        config = run["config"]
        workspace_root = (
            Path(snapshot["tool_context"]["workspace_root"])
            if snapshot.get("tool_context")
            else None
        )
        skill_configs = snapshot.get("skill_configs", [])
        scoped_tools = skill_registry(skill_configs, snapshot["model_config"]["supports_tools"])
        frozen_model = ModelConfig.model_validate(snapshot["model_config"])
        frozen_policy = policy_from_snapshot(snapshot, config["options"])
        definitions = [
            ToolDefinition.model_validate(entry["definition"]) for entry in snapshot["tool_configs"]
        ]
        while True:
            history = await self.repository.context(owner, run["session_id"])
            saved_summary = await self.repository.compaction(run["session_id"])
            build_options = dict(
                session_id=run["session_id"],
                active_run_id=run_id,
                model=frozen_model,
                history=history,
                skills=skill_configs,
                custom_system_prompt=snapshot.get("custom_system_prompt", ""),
                definitions=definitions,
                options=GenerationOptions.model_validate(config["options"]),
                policy=frozen_policy,
                automatic=True,
            )
            plan = await asyncio.to_thread(
                self.context_builder.build,
                **build_options,
                compaction=saved_summary,
            )
            history = plan.source_history
            cutoff = cutoff_for(history, plan.usage.budget.input_limit_tokens)
            already_summarized = (
                valid_summary(history, saved_summary)
                and cutoff
                and cutoff <= saved_summary["covered_messages"]
            )
            if (
                cutoff
                and plan.usage.budget.status in {"near_limit", "window_exceeded"}
                and (not already_summarized or plan.usage.budget.status == "window_exceeded")
            ):

                async def before_summary(request):
                    policy.before_model(request)
                    self._require(await self.repository.compaction_call(run_id))

                async def summary_usage(output):
                    usage = output.usage.model_dump(mode="json")
                    self._require(
                        await self._finalize(
                            self.repository.compaction_call(run_id, usage),
                            propagate_cancellation=True,
                        )
                    )

                    policy.after_model(output)

                try:
                    async with asyncio.timeout(90):
                        summary = await summarize(
                            self.service,
                            frozen_model.model_copy(
                                update={
                                    "context_window_tokens": frozen_policy.context_window_tokens
                                }
                            ),
                            history,
                            saved_summary,
                            cutoff,
                            before_summary,
                            summary_usage,
                        )
                    saved_summary = summary_record(history, cutoff, summary, config["model"])
                    compacted = await asyncio.to_thread(
                        self.context_builder.build, **build_options, compaction=saved_summary
                    )
                    if compacted.usage.input_tokens >= plan.usage.input_tokens:
                        raise GatewayError(
                            "context_compaction_failed",
                            "The summary did not reduce the context. "
                            "Try another model or start a new conversation.",
                            422,
                        )
                    compacted.request()
                    self._require(
                        await self._finalize(
                            self.repository.finish_compaction(run_id, saved_summary),
                            propagate_cancellation=True,
                        )
                    )
                    plan = compacted
                except TimeoutError:
                    raise GatewayError(
                        "context_compaction_failed",
                        "Context summarization timed out. The original conversation is preserved.",
                        504,
                    ) from None
                finally:
                    await self._finalize(
                        self.repository.finish_compaction(run_id), propagate_cancellation=True
                    )
            request = plan.request()
            policy.before_model(request, plan.usage.input_tokens)
            adapter = self.service.prepare(request)
            step = await self.repository.begin_step(run_id)
            if step is None:
                raise RunStopped()
            _, message_id = step
            output = None
            async with aclosing(self.service.events(adapter, request)) as source:
                async for event in source:
                    if isinstance(event, CompletedEvent):
                        output = event.output
                        self._require(
                            await self._finalize(
                                self.repository.record_usage(
                                    run_id, message_id, output.usage.model_dump(mode="json")
                                ),
                                propagate_cancellation=True,
                            )
                        )
                    else:
                        self._require(
                            await self.repository.append_delta(
                                run_id, message_id, event.model_dump(mode="json")
                            )
                        )
            if output is None:
                raise protocol_error()
            policy.after_model(output)
            calls = [part for part in output.message.content if isinstance(part, ToolCallPart)]
            if output.finish_reason not in {"stop", "content_filter", "tool_calls"}:
                raise GatewayError(
                    "incomplete_model_output", "The model did not produce a complete turn."
                )
            if bool(calls) != (output.finish_reason == "tool_calls"):
                raise protocol_error()
            if not calls:
                await self._release_sandbox(run_id, propagate_cancellation=True)
                self._require(
                    await self.repository.record_model_output(
                        run_id, message_id, output.model_dump(mode="json"), final=True
                    )
                )
                return
            current = await self.repository.get_run(None, run_id)
            if config["max_steps"] is not None and current["steps"] >= config["max_steps"]:
                raise GatewayError(
                    "step_limit_exceeded", "The Agent reached its maximum number of steps."
                )
            policy.before_batch(current["tool_calls"], len(calls))
            seen = {
                part["id"]
                for message in history
                for part in message["content"]
                if part["type"] == "tool_call"
            }
            ids = [call.id for call in calls]
            if len(ids) != len(set(ids)) or any(call_id in seen for call_id in ids):
                raise protocol_error()
            executions = []
            for call in calls:
                if call.name == READ_RESULT:
                    execution = await plan.reader.prepare(call, [READ_RESULT])
                elif call.name in SKILL_TOOL_NAMES:
                    execution = await scoped_tools.prepare(call, list(SKILL_TOOL_NAMES))
                else:
                    execution = await self.tools.prepare(call, config["tools"])
                executions.append(execution)
            self._require(
                await self.repository.record_model_output(
                    run_id,
                    message_id,
                    output.model_dump(mode="json"),
                    final=False,
                    continuation=(plan.provider, output.message._continuation)
                    if output.message._continuation
                    else None,
                )
            )
            for execution in executions:
                call = execution.call
                if isinstance(execution.tool, ExternalTool) and call.name not in SKILL_TOOL_NAMES:
                    with policy.waiting_for_approval():
                        await self._await_tool_approval(run_id, execution)
                policy.check_time()
                self._require(
                    await self.repository.begin_tool(
                        run_id,
                        call.id,
                        call.name,
                        execution.argument_values(),
                    )
                )
                current = await self.repository.get_run(None, run_id)
                self._require(current["status"] == "running")
                context = (
                    ToolContext(
                        owner_id=owner,
                        session_id=run["session_id"],
                        run_id=run_id,
                        tool_call_id=call.id,
                        workspace_root=workspace_root,
                    )
                    if workspace_root is not None
                    else None
                )
                policy.check_time()
                result = await self.tools.execute(execution, context=context)
                self._require(
                    await self._finalize(
                        self.repository.complete_tool(
                            run_id,
                            call.id,
                            call.name,
                            result.result.model_dump(mode="json"),
                            result.error.model_dump(mode="json") if result.error else None,
                            result.duration_ms,
                        ),
                        propagate_cancellation=True,
                    )
                )
                if result.error is not None and result.error.code == "sandbox_cleanup_failed":
                    # An unconfirmed remote execution must not be followed by
                    # another model turn or an unrelated tool in this batch.
                    raise ToolFailure(
                        "sandbox_cleanup_failed",
                        "Sandbox termination could not be confirmed.",
                        retryable=True,
                    )
                policy.after_tool(execution, result)
            self._require(await self.repository.complete_step(run_id))

    async def _await_tool_approval(self, run_id: str, execution: PreparedToolCall) -> None:
        approval = await self.repository.request_tool_approval(
            run_id, execution.call.id, execution.call.name, execution.argument_values()
        )
        self._require(approval is not None)
        try:
            async with asyncio.timeout(TOOL_APPROVAL_TIMEOUT_SECONDS):
                while True:
                    status = await self.repository.consume_tool_approval(run_id, approval["id"])
                    if status == "approved":
                        return
                    if status == "denied":
                        raise GatewayError(
                            "tool_approval_denied", "The user denied this external tool call.", 403
                        )
                    self._require(status == "pending")
                    await asyncio.sleep(0.25)
        except TimeoutError:
            raise GatewayError(
                "tool_approval_expired", "External tool approval timed out. No call was made.", 408
            ) from None

    async def _release_sandbox(self, run_id: str, *, propagate_cancellation=False) -> None:
        if self.sandbox_backend is not None:
            await self._finalize(
                self.sandbox_backend.release_run(run_id),
                propagate_cancellation=propagate_cancellation,
            )

    async def _finish_stopped(self, run_id: str) -> None:
        run = await self.repository.get_run(None, run_id)
        if run["status"] == "queued":
            return
        try:
            await self._release_sandbox(run_id)
        except Exception:
            await self.repository.finish(
                run_id,
                "interrupted",
                {
                    "code": "sandbox_cleanup_failed",
                    "message": "Sandbox termination could not be confirmed.",
                    "retryable": True,
                },
            )
            return
        if run["status"] == "cancelling" and not self._closing:
            await self.repository.finish(run_id, "cancelled")
        else:
            await self.repository.finish(
                run_id,
                "interrupted",
                {
                    "code": "executor_lost",
                    "message": "Execution ended before its result was confirmed.",
                    "retryable": False,
                },
            )
