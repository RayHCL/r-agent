"""Known results must survive cancellation while waiting for the SQLite write lock."""

import asyncio

import pytest
from test_run_manager import environment, launch_without_dispatch, submit, wait_terminal

from app.contracts import (
    CompletedEvent,
    Message,
    ModelOutput,
    TextDelta,
    TextPart,
    ToolCallPart,
    Usage,
)
from app.session_contracts import PersistentEvent
from app.tools import EchoInput, RegisteredTool, ToolRegistry


async def stop_before_observed_write_commits(
    repo, manager, run_id, task, monkeypatch, release_result, write_waiting, stop_kind
):
    """Order cancel before the observed result's write without timing-based sleeps."""
    cancel_waiting = asyncio.Event()
    original_cancel = repo.cancel

    async def observe_cancel(*args, **kwargs):
        cancel_waiting.set()
        return await original_cancel(*args, **kwargs)

    monkeypatch.setattr(repo, "cancel", observe_cancel)
    await repo._lock.acquire()
    stop_task = None
    try:
        async with asyncio.timeout(3):
            if stop_kind == "cancel":
                # asyncio.Lock is FIFO: the cancellation transaction is queued
                # before the already observed result's transaction.
                stop_task = asyncio.create_task(manager.cancel("local", run_id))
                await cancel_waiting.wait()
            release_result.set()
            await write_waiting.wait()
            if stop_kind == "shutdown":
                # Shutdown does not change the durable status before cancelling
                # its executor. The executor must not swallow that cancellation
                # after saving the known result and start another operation.
                stop_task = asyncio.create_task(manager.close())
                while not task.cancelling():
                    await asyncio.sleep(0)
    finally:
        release_result.set()
        repo._lock.release()
    async with asyncio.timeout(3):
        response = await stop_task
        await task
    if stop_kind == "cancel":
        assert response["status"] == "cancelling"


@pytest.mark.parametrize("stop_kind", ["cancel", "shutdown"])
async def test_observed_successful_tool_result_survives_stop_while_waiting_for_database(
    monkeypatch, stop_kind
):
    tool_entered, release_result, write_waiting = (
        asyncio.Event(),
        asyncio.Event(),
        asyncio.Event(),
    )
    executions = []

    async def echo(arguments):
        executions.append(arguments.text)
        assert arguments.text == "first", "A stopped run executed the next tool"
        tool_entered.set()
        await release_result.wait()
        return "confirmed success"

    async def turn(index, _request):
        assert index == 1, "A stopped run started another model turn"
        yield CompletedEvent(
            output=ModelOutput(
                message=Message(
                    role="assistant",
                    content=[
                        ToolCallPart(id="call_1", name="echo", arguments={"text": "first"}),
                        ToolCallPart(id="call_2", name="echo", arguments={"text": "second"}),
                    ],
                ),
                finish_reason="tool_calls",
                usage=Usage(input_tokens=11, output_tokens=7, total_tokens=18),
            )
        )

    registry = ToolRegistry([RegisteredTool("echo", "Controlled echo", EchoInput, echo)])
    async with environment(turn, registry) as (repo, manager, service):
        original_complete = repo.complete_tool

        async def observed_complete(*args, **kwargs):
            # Reaching this call proves tools.execute returned a confirmed result
            # to RunManager before cancellation was delivered.
            write_waiting.set()
            return await original_complete(*args, **kwargs)

        monkeypatch.setattr(repo, "complete_tool", observed_complete)
        run = await submit(manager, repo)
        task = launch_without_dispatch(manager, run["id"])
        await asyncio.wait_for(tool_entered.wait(), 3)
        await stop_before_observed_write_commits(
            repo, manager, run["id"], task, monkeypatch, release_result, write_waiting, stop_kind
        )

        final = await wait_terminal(repo, run["id"])
        assert final.status == ("cancelled" if stop_kind == "cancel" else "interrupted")
        assert final.output is None
        assert final.usage == Usage(input_tokens=11, output_tokens=7, total_tokens=18)
        assert final.tool_calls == 1
        assert service.calls == 1
        assert executions == ["first"]
        values = await repo.events("local", run["id"], -1)
        for value in values:
            PersistentEvent.model_validate(value)
        types = [value["event"]["type"] for value in values]
        assert types.count("tool.completed") == 1
        assert types.count("tool.skipped") == 1
        assert "tool.interrupted" not in types
        assert "agent.completed" not in types
        completion = next(
            value["event"] for value in values if value["event"]["type"] == "tool.completed"
        )
        assert completion["tool_call_id"] == "call_1"
        assert completion["status"] == "success"
        assert completion["error"] is None
        assert completion["result"]["content"] == "confirmed success"
        assert completion["result"]["is_error"] is False
        if stop_kind == "cancel":
            assert types.index("agent.cancel_requested") < types.index("tool.completed")
        messages = (await repo.list_messages("local", run["session_id"], 0, None, 50))["items"]
        confirmed = next(message for message in messages if message["origin"] == "tool")
        assert confirmed["status"] == "completed"
        assert confirmed["context_eligible"] is True
        assert confirmed["content"] == [completion["result"]]
        assert (await repo.get_session("local", run["session_id"]))["active_run_id"] is None


@pytest.mark.parametrize("stop_kind", ["cancel", "shutdown"])
async def test_observed_completed_event_keeps_known_usage_when_stop_wins_database_commit(
    monkeypatch, stop_kind
):
    model_waiting, release_result, write_waiting = (
        asyncio.Event(),
        asyncio.Event(),
        asyncio.Event(),
    )
    source_closed = asyncio.Event()

    async def turn(index, _request):
        assert index == 1, "A stopped run started another model turn"
        try:
            yield TextDelta(index=0, delta="Confirmed model answer")
            model_waiting.set()
            await release_result.wait()
            yield CompletedEvent(
                output=ModelOutput(
                    message=Message(
                        role="assistant", content=[TextPart(text="Confirmed model answer")]
                    ),
                    finish_reason="stop",
                    usage=Usage(input_tokens=13, output_tokens=5, total_tokens=18),
                )
            )
        finally:
            source_closed.set()

    async with environment(turn) as (repo, manager, service):
        original_usage = repo.record_usage

        async def observed_usage(*args, **kwargs):
            # The CompletedEvent has reached the execution loop; its usage is a
            # known fact even though the final-answer transaction has not run.
            write_waiting.set()
            return await original_usage(*args, **kwargs)

        monkeypatch.setattr(repo, "record_usage", observed_usage)
        run = await submit(manager, repo)
        task = launch_without_dispatch(manager, run["id"])
        await asyncio.wait_for(model_waiting.wait(), 3)
        await stop_before_observed_write_commits(
            repo, manager, run["id"], task, monkeypatch, release_result, write_waiting, stop_kind
        )

        final = await wait_terminal(repo, run["id"])
        assert final.status == ("cancelled" if stop_kind == "cancel" else "interrupted")
        assert final.usage == Usage(input_tokens=13, output_tokens=5, total_tokens=18)
        assert final.output is None
        assert final.output_message_id is None
        assert final.steps == 1
        assert final.tool_calls == 0
        assert service.calls == 1
        assert source_closed.is_set()
        values = await repo.events("local", run["id"], -1)
        for value in values:
            PersistentEvent.model_validate(value)
        assert values[-1]["event"]["usage"] == final.usage.model_dump(mode="json")
        types = [value["event"]["type"] for value in values]
        assert "agent.completed" not in types
        assert "agent.step.completed" not in types
        messages = (await repo.list_messages("local", run["session_id"], 0, None, 50))["items"]
        assert messages[-1]["status"] == "partial"
        assert messages[-1]["context_eligible"] is False
        assert messages[-1]["content"] == []
        assert messages[-1]["draft"]["text_blocks"] == [
            {"index": 0, "text": "Confirmed model answer"}
        ]
