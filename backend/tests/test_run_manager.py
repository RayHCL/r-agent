"""Regression tests for durable cleanup after cancellation and temporary storage loss."""

import asyncio
from contextlib import aclosing, asynccontextmanager
from types import SimpleNamespace

import pytest

from app.config import ModelConfig
from app.contracts import (
    CompletedEvent,
    Message,
    ModelOutput,
    TextDelta,
    TextPart,
    ToolCallPart,
    Usage,
)
from app.errors import GatewayError
from app.persistence import PersistenceError, Repository
from app.run_manager import RunManager
from app.session_contracts import TERMINAL_RUN_STATUSES, CreateRun, PersistentEvent, RunRecord
from app.tools import EchoInput, RegisteredTool, ToolRegistry, default_tools


class FakeService:
    def __init__(self, turn):
        self.turn = turn
        self.calls = 0
        self.configuration_lock = asyncio.Lock()
        self.models = {
            "test": ModelConfig(
                id="test", model="test", protocol="openai_chat", base_url="https://model.test"
            )
        }

    def prepare(self, request):
        return SimpleNamespace(config=self.models[request.model])

    async def events(self, adapter, request):
        self.calls += 1
        async with aclosing(self.turn(self.calls, request)) as source:
            async for event in source:
                yield event


@asynccontextmanager
async def environment(turn, registry=None):
    repo = Repository(":memory:")
    await repo.open()
    service = FakeService(turn)
    manager = RunManager(repo, service, registry or default_tools())
    try:
        yield repo, manager, service
    finally:
        async with asyncio.timeout(3):
            await manager.close()
        await repo.close()


async def submit(manager, repo, **values):
    session = await repo.create_session("local", "Regression")
    request = CreateRun(
        model="test",
        input=Message(role="user", content=[TextPart(text="Hello")]),
        expected_last_message_sequence=0,
        tools=["echo"],
        **values,
    )
    run, created = await manager.submit(session["id"], request, "submission-1", "req_test")
    assert created
    return run


def launch_without_dispatch(manager, run_id):
    # These tests select the precise stop boundary; an unrelated periodic cancel
    # would obscure which cleanup branch is being exercised.
    task = asyncio.create_task(manager._execute(run_id))
    manager.tasks[run_id] = task
    task.add_done_callback(lambda done: manager._done(run_id, done))
    return task


async def wait_terminal(repo, run_id):
    async with asyncio.timeout(3):
        while True:
            run = await repo.get_run("local", run_id)
            if run["status"] in TERMINAL_RUN_STATUSES:
                return RunRecord.model_validate(run)
            await asyncio.sleep(0.01)


async def event_types(repo, run_id):
    events = await repo.events("local", run_id, -1)
    for event in events:
        PersistentEvent.model_validate(event)
    return [event["event"]["type"] for event in events]


@pytest.mark.parametrize("branch", ["exception", "run_stopped", "cancelled"])
async def test_cancellation_cannot_abandon_an_in_progress_terminal_cleanup(monkeypatch, branch):
    model_waiting = asyncio.Event()
    cleanup_entered = asyncio.Event()
    release_cleanup = asyncio.Event()
    cleanup_cancelled = asyncio.Event()

    async def turn(_index, _request):
        yield TextDelta(index=0, delta="Partial")
        if branch == "exception":
            raise GatewayError("upstream_error", "The model request failed.")
        model_waiting.set()
        await asyncio.Event().wait()

    async with environment(turn) as (repo, manager, service):
        run = await submit(manager, repo)
        original_finish = repo.finish

        async def gated_finish(*args, **kwargs):
            cleanup_entered.set()
            try:
                await release_cleanup.wait()
            except asyncio.CancelledError:
                cleanup_cancelled.set()
                raise
            return await original_finish(*args, **kwargs)

        monkeypatch.setattr(repo, "finish", gated_finish)
        if branch == "run_stopped":

            async def reject_delta(run_id, _message_id, _event):
                # A durable cancellation can arrive before the HTTP handler
                # reaches task.cancel(). The observed state raises RunStopped.
                await repo.cancel("local", run_id)
                return False

            monkeypatch.setattr(repo, "append_delta", reject_delta)
        task = launch_without_dispatch(manager, run["id"])
        try:
            async with asyncio.timeout(3):
                if branch == "cancelled":
                    await model_waiting.wait()
                    await manager.cancel("local", run["id"])
                await cleanup_entered.wait()
                if branch == "cancelled":
                    # A second cancellation can come from a lifecycle owner;
                    # it must not abandon cleanup already in progress.
                    task.cancel()
                else:
                    await manager.cancel("local", run["id"])
                # Synchronize cancellation delivery before allowing the write.
                await asyncio.sleep(0)
                release_cleanup.set()
                await task
        finally:
            release_cleanup.set()

        assert not cleanup_cancelled.is_set()
        current = await wait_terminal(repo, run["id"])
        assert current.status == "cancelled"
        assert service.calls == 1
        assert (await repo.get_session("local", run["session_id"]))["active_run_id"] is None
        types = await event_types(repo, run["id"])
        assert types.count("agent.cancel_requested") == 1
        assert types.count("agent.cancelled") == 1
        assert "agent.error" not in types
        assert types[-1] == "agent.cancelled"
        messages = await repo.list_messages("local", run["session_id"], 0, None, 50)
        assert messages["items"][-1]["status"] == "partial"
        assert messages["items"][-1]["context_eligible"] is False


async def test_dispatcher_recovers_failed_cleanup_after_storage_returns_without_reexecuting_tools(
    monkeypatch,
):
    storage_available = asyncio.Event()
    cleanup_failed = asyncio.Event()
    tool_executions = []

    async def echo(arguments):
        tool_executions.append(arguments.text)
        return arguments.text

    async def turn(index, _request):
        if index == 1:
            yield CompletedEvent(
                output=ModelOutput(
                    message=Message(
                        role="assistant",
                        content=[
                            ToolCallPart(id="call_1", name="echo", arguments={"text": "Once"})
                        ],
                    ),
                    finish_reason="tool_calls",
                    usage=Usage(input_tokens=2, output_tokens=3, total_tokens=5),
                )
            )
        else:
            yield TextDelta(index=0, delta="Partial final response")
            raise GatewayError("upstream_error", "The model request failed.")

    registry = ToolRegistry([RegisteredTool("echo", "Echo", EchoInput, echo)])
    async with environment(turn, registry) as (repo, manager, service):
        original_finish = repo.finish

        async def failing_finish(*args, **kwargs):
            if not storage_available.is_set():
                cleanup_failed.set()
                raise PersistenceError("storage_unavailable", "Storage is unavailable.", 503)
            return await original_finish(*args, **kwargs)

        monkeypatch.setattr(repo, "finish", failing_finish)
        await manager.start()
        run = await submit(manager, repo)
        try:
            async with asyncio.timeout(3):
                await cleanup_failed.wait()
                while run["id"] in manager.tasks:
                    await asyncio.sleep(0.01)
            stranded = await repo.get_run("local", run["id"])
            assert stranded["status"] == "running"
            assert (await repo.get_session("local", run["session_id"]))["active_run_id"] == run[
                "id"
            ]
            storage_available.set()
            manager._wake.set()
            recovered = await wait_terminal(repo, run["id"])
        finally:
            storage_available.set()

        assert recovered.status == "interrupted"
        assert recovered.error.code == "executor_lost"
        assert service.calls == 2
        assert tool_executions == ["Once"]
        assert (await repo.get_session("local", run["session_id"]))["active_run_id"] is None
        types = await event_types(repo, run["id"])
        assert types.count("tool.started") == 1
        assert types.count("tool.completed") == 1
        assert types.count("agent.interrupted") == 1
        assert "agent.error" not in types
        assert types[-1] == "agent.interrupted"


@pytest.mark.parametrize("mode", ["length", "max_steps", "invalid_arguments"])
async def test_confirmed_usage_survives_output_rejected_before_message_finalization(mode):
    async def turn(_index, _request):
        if mode == "length":
            message = Message(role="assistant", content=[TextPart(text="Truncated")])
            finish_reason = "length"
        else:
            message = Message(
                role="assistant",
                content=[
                    ToolCallPart(
                        id="call_1",
                        name="echo",
                        arguments={"text": 123 if mode == "invalid_arguments" else "Hello"},
                    )
                ],
            )
            finish_reason = "tool_calls"
        yield CompletedEvent(
            output=ModelOutput(
                message=message,
                finish_reason=finish_reason,
                usage=Usage(input_tokens=11, output_tokens=7, total_tokens=18),
            )
        )

    async with environment(turn) as (repo, manager, service):
        run = await submit(manager, repo, max_steps=1 if mode == "max_steps" else 8)
        task = launch_without_dispatch(manager, run["id"])
        async with asyncio.timeout(3):
            await task
        final = await wait_terminal(repo, run["id"])
        assert final.status == "failed"
        assert (
            final.error.code
            == {
                "length": "incomplete_model_output",
                "max_steps": "step_limit_exceeded",
                "invalid_arguments": "invalid_tool_arguments",
            }[mode]
        )
        assert final.usage == Usage(input_tokens=11, output_tokens=7, total_tokens=18)
        assert service.calls == 1
        types = await event_types(repo, run["id"])
        assert "tool.started" not in types
        assert types[-1] == "agent.error"
        messages = await repo.list_messages("local", run["session_id"], 0, None, 50)
        assert messages["items"][-1]["status"] == "partial"
        assert messages["items"][-1]["context_eligible"] is False
