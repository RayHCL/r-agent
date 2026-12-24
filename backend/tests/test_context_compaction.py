import asyncio
import json

import pytest
from model_helpers import model_config, model_stream
from test_context_usage import usage
from test_run_revisions import send
from test_session_api import api, create_body, data, session, submit, wait_terminal

from app.context_builder import ContextBuilder
from app.context_compaction import apply_summary, cutoff_for, summary_record
from app.contracts import ChatRequest, GenerationOptions
from app.errors import GatewayError


def text(role, content):
    return {"role": role, "content": [{"type": "text", "text": content}]}


def test_summary_never_splits_tool_groups_and_invalidates_on_branch_or_file_change():
    history = [
        text("user", "read document"),
        {
            "role": "assistant",
            "content": [{"type": "tool_call", "id": "one", "name": "read", "arguments": {}}],
        },
        {
            "role": "tool",
            "content": [{"type": "tool_result", "tool_call_id": "one", "content": "result"}],
        },
        {
            "role": "assistant",
            "content": [{"type": "tool_call", "id": "two", "name": "read", "arguments": {}}],
        },
        {
            "role": "tool",
            "content": [{"type": "tool_result", "tool_call_id": "two", "content": "result2"}],
        },
    ]
    cutoff = cutoff_for(history, 1000)
    assert cutoff == 3
    saved = summary_record(history, cutoff, "First read completed", "test")
    projected = apply_summary(history, saved)
    ChatRequest(model="test", messages=projected)
    assert projected[1] == history[0]  # Current user request stays verbatim.
    changed = [text("user", "changed instruction"), *history[1:]]
    assert apply_summary(changed, saved) == changed
    assert cutoff_for(history[:3], 1000) is None
    assert cutoff_for(history, None) is None


def test_irreducible_latest_input_is_rejected_before_a_summary_can_be_billed():
    plan = ContextBuilder().build(
        session_id="session",
        model=model_config(context_window_tokens=1024),
        history=[text("user", "old"), text("assistant", "old answer"), text("user", "x" * 10000)],
        skills=[],
        definitions=[],
        options=GenerationOptions(),
        automatic=True,
    )
    with pytest.raises(GatewayError) as failure:
        plan.request(allow_compaction=True)
    assert failure.value.detail.code == "context_window_exceeded"


def test_switching_to_a_smaller_window_can_resummarize_an_existing_summary():
    history = [
        text("user", "old" * 1000),
        text("assistant", "answer" * 1000),
        text("user", "continue"),
    ]
    saved = summary_record(history, 2, "summary" * 1000, "large-model")
    plan = ContextBuilder().build(
        session_id="session",
        model=model_config(context_window_tokens=2048),
        history=history,
        skills=[],
        definitions=[],
        options=GenerationOptions(),
        compaction=saved,
        automatic=True,
    )
    assert plan.usage.budget.status == "window_exceeded"
    plan.request(allow_compaction=True)


async def test_incomplete_summary_preserves_history_and_records_its_usage(tmp_path):
    def model(request):
        messages = json.loads(request.content)["messages"]
        if "Summarize the conversation data" in messages[0]["content"]:
            return model_stream(
                {"content": "unfinished"},
                finish="length",
                usage={"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120},
            )
        return model_stream({"content": "A" * 8000})

    async with api(
        tmp_path,
        model,
        model=model_config(context_window_tokens=6000, default_max_output_tokens=512),
    ) as (client, app):
        sid = (await session(client))["id"]
        await send(client, sid, "u" * 10000, tools=[])
        run = data(
            await submit(
                client,
                sid,
                key="failed-summary",
                body=create_body(tools=[], expected_last_message_sequence=2),
            ),
            202,
        )
        final = await wait_terminal(client, run["id"])
        assert final["status"] == "failed" and final["error"]["code"] == "context_compaction_failed"
        assert final["usage"]["total_tokens"] == 120
        assert await app.state.repository.compaction(sid) is None
        assert len(data(await client.get(f"/api/sessions/{sid}/messages"))["items"]) == 3


async def test_long_conversation_compacts_persists_and_counts_usage_without_rewriting_messages(
    tmp_path,
):
    requests, summary_calls = [], []

    def model(request):
        messages = json.loads(request.content)["messages"]
        requests.append(messages)
        if (
            messages[0].get("role") == "system"
            and "Summarize the conversation data" in messages[0]["content"]
        ):
            summary_calls.append(messages)
            return model_stream(
                {"content": "Earlier task: keep the important facts."},
                usage={"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120},
            )
        return model_stream(
            {"content": "A" * 8000 if len(requests) == 1 else "continued"},
            usage={"prompt_tokens": 2, "completion_tokens": 3, "total_tokens": 5},
        )

    config = model_config(context_window_tokens=6000, default_max_output_tokens=512)
    async with api(tmp_path, model, model=config) as (client, app):
        sid = (await session(client))["id"]
        first = await send(client, sid, "u" * 10000, tools=[])
        second = await send(client, sid, "continue", tools=[])
        assert len(summary_calls) == 1
        assert second["usage"]["total_tokens"] == 125
        assert requests[-1][1]["content"].startswith("[较早对话的自动摘要")
        assert requests[-1][-1]["content"] == "continue"
        current = await usage(client, sid)
        assert current["compaction"] == "compacted" and current["compressed_messages"] == 2
        assert current["input_tokens"] < 1000
        stored = data(await client.get(f"/api/sessions/{sid}/messages"))["items"]
        assert stored[0]["content"][0]["text"] == "u" * 10000
        assert stored[1]["content"][0]["text"] == "A" * 8000
        await send(client, sid, "another", tools=[])
        assert len(summary_calls) == 1
        assert await app.state.repository.compaction(sid)
    # Summary survives a process restart and still matches the full history.
    async with api(tmp_path, model, model=config) as (client, _):
        assert (await usage(client, sid))["compaction"] == "compacted"
        await send(client, sid, "replacement", tools=[], revision_of=first["id"])
        assert (await usage(client, sid))["compaction"] == "automatic"
        assert [m for m in requests[-1] if m["role"] != "system"] == [
            {"role": "user", "content": "replacement"}
        ]


async def test_cancel_during_summary_retains_original_history_and_does_not_call_tools(tmp_path):
    summarizing = asyncio.Event()

    async def model(request):
        messages = json.loads(request.content)["messages"]
        if "Summarize the conversation data" in messages[0]["content"]:
            summarizing.set()
            await asyncio.Event().wait()
        return model_stream({"content": "A" * 8000})

    async with api(
        tmp_path,
        model,
        model=model_config(context_window_tokens=6000, default_max_output_tokens=512),
    ) as (client, app):
        sid = (await session(client))["id"]
        await send(client, sid, "u" * 10000, tools=[])
        run = data(
            await submit(
                client,
                sid,
                key="summary-cancel",
                body=create_body(tools=[], expected_last_message_sequence=2),
            ),
            202,
        )
        await asyncio.wait_for(summarizing.wait(), timeout=3)
        assert (await usage(client, sid))["compaction"] == "compacting"
        await client.post(f"/api/runs/{run['id']}/cancel")
        stopped = await wait_terminal(client, run["id"])
        assert stopped["status"] == "cancelled"
        assert stopped["tool_calls"] == 0
        assert stopped["usage"]["total_tokens"] is None
        assert await app.state.repository.compaction(sid) is None
        assert len(data(await client.get(f"/api/sessions/{sid}/messages"))["items"]) == 3
