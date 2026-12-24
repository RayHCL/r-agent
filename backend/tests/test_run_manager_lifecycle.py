"""Explicit stop boundaries and nullable usage in the persistent execution path."""

import asyncio

import pytest
from test_run_manager import environment, launch_without_dispatch, submit, wait_terminal

from app.contracts import (
    CompletedEvent,
    Message,
    ModelOutput,
    TextPart,
    ToolCallDelta,
    ToolCallPart,
    Usage,
)
from app.session_contracts import PersistentEvent
from app.tools import EchoInput, RegisteredTool, ToolRegistry


def tool_output(call_id="call_1", usage=None):
    return ModelOutput(
        message=Message(
            role="assistant",
            content=[ToolCallPart(id=call_id, name="echo", arguments={"text": "hello"})],
        ),
        finish_reason="tool_calls",
        usage=usage or Usage(),
    )


@pytest.mark.parametrize("max_steps", [4, None])
@pytest.mark.parametrize("phase", ["provisional_call", "running_tool", "registered_tool"])
async def test_explicit_cancel_stops_work_at_model_and_tool_boundaries(
    monkeypatch, max_steps, phase
):
    blocked, closed = asyncio.Event(), asyncio.Event()
    executions = []

    async def turn(index, _request):
        assert index == 1, "Cancelled execution scheduled another model turn"
        if phase == "provisional_call":
            try:
                # Valid JSON arguments still cannot execute before CompletedEvent.
                yield ToolCallDelta(
                    index=0, id="call_1", name="echo", arguments_delta='{"text":"hello"}'
                )
                blocked.set()
                await asyncio.Event().wait()
            finally:
                await asyncio.sleep(0)
                closed.set()
        else:
            yield CompletedEvent(output=tool_output())

    async def echo(arguments):
        executions.append(arguments.text)
        assert phase == "running_tool", "Cancellation did not stop an unstarted tool"
        blocked.set()
        try:
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(0)
            closed.set()

    registry = ToolRegistry([RegisteredTool("echo", "Controlled echo", EchoInput, echo)])
    async with environment(turn, registry) as (repo, manager, service):
        if phase == "registered_tool":
            original_begin = repo.begin_tool

            async def cancel_after_start(*args, **kwargs):
                accepted = await original_begin(*args, **kwargs)
                await repo.cancel("local", args[0])
                return accepted

            monkeypatch.setattr(repo, "begin_tool", cancel_after_start)
        run = await submit(manager, repo, max_steps=max_steps)
        task = launch_without_dispatch(manager, run["id"])
        async with asyncio.timeout(3):
            if phase != "registered_tool":
                await blocked.wait()
                await manager.cancel("local", run["id"])
            await task
        final = await wait_terminal(repo, run["id"])
        assert final.status == "cancelled"
        assert service.calls == 1
        assert executions == (["hello"] if phase == "running_tool" else [])
        if phase != "registered_tool":
            assert closed.is_set()
        values = await repo.events("local", run["id"], -1)
        for value in values:
            PersistentEvent.model_validate(value)
        types = [value["event"]["type"] for value in values]
        assert "agent.completed" not in types
        assert "tool.completed" not in types
        assert types[-2:] == ["agent.step.cancelled", "agent.cancelled"]
        if phase == "provisional_call":
            assert "tool.started" not in types
            assert "tool.interrupted" not in types
            messages = (await repo.list_messages("local", run["session_id"], 0, None, 50))["items"]
            assert messages[-1]["status"] == "partial"
            assert messages[-1]["content"] == []
            assert messages[-1]["context_eligible"] is False
            assert messages[-1]["draft"]["tool_calls"][0]["arguments_text"] == '{"text":"hello"}'
        else:
            assert types.count("tool.started") == types.count("tool.interrupted") == 1


async def test_unknown_usage_fields_stay_unknown_across_later_known_model_turns():
    async def turn(index, _request):
        if index == 1:
            yield CompletedEvent(
                output=tool_output("first", Usage(input_tokens=None, output_tokens=1))
            )
        elif index == 2:
            yield CompletedEvent(
                output=tool_output("second", Usage(input_tokens=4, output_tokens=2, total_tokens=6))
            )
        else:
            assert index == 3
            yield CompletedEvent(
                output=ModelOutput(
                    message=Message(role="assistant", content=[TextPart(text="done")]),
                    finish_reason="stop",
                    usage=Usage(input_tokens=8, output_tokens=3, total_tokens=11),
                )
            )

    async with environment(turn) as (repo, manager, service):
        run = await submit(manager, repo)
        task = launch_without_dispatch(manager, run["id"])
        async with asyncio.timeout(3):
            await task
        final = await wait_terminal(repo, run["id"])
        assert final.status == "completed"
        assert final.usage == Usage(input_tokens=None, output_tokens=6, total_tokens=None)
        assert final.output.usage == Usage(input_tokens=8, output_tokens=3, total_tokens=11)
        assert final.steps == service.calls == 3
        assert final.tool_calls == 2
        values = await repo.events("local", run["id"], -1)
        assert [value["sequence"] for value in values] == list(range(len(values)))
        assert values[-1]["event"]["usage"] == final.usage.model_dump(mode="json")
