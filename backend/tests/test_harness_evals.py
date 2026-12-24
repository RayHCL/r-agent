"""Offline end-to-end Agent evaluations. No user data, credentials or real side effects."""

import asyncio
import json

import pytest
from model_helpers import model_config, model_stream, tool_call
from test_prompt_security import approve_next, external_registry, pending_approval
from test_run_revisions import send
from test_session_api import api, create_body, data, session, submit, wait_terminal

from app.result_reader import READ_RESULT
from app.sandbox_tools import sandbox_file_tools
from app.tools import (
    EchoInput,
    ExternalTool,
    ExternalToolResult,
    RegisteredTool,
    ToolFailure,
    ToolOutput,
    ToolRegistry,
    default_tools,
)


async def start(client, **overrides):
    sid = (await session(client))["id"]
    run = data(await submit(client, sid, body=create_body(**overrides)), 202)
    return run["id"]


def batch(*calls, usage=None):
    return model_stream({"tool_calls": list(calls)}, finish="tool_calls", usage=usage)


async def test_dead_sandbox_stops_inside_batch(tmp_path):
    attempts = []

    class Offline:
        async def execute(self, name, arguments, context):
            attempts.append(name)
            raise ToolFailure("sandbox_unavailable", "Offline.", True)

    def provider(_):
        return batch(
            tool_call("read_file", {"path": "a.txt"}, "a", 0),
            tool_call("list_files", {}, "b", 1),
            tool_call("read_file", {"path": "b.txt"}, "c", 2),
        )

    registry = ToolRegistry(sandbox_file_tools(Offline()))
    async with api(tmp_path, provider, registry=registry) as (client, _):
        rid = await start(client, tools=["list_files", "read_file"])
        run = await wait_terminal(client, rid)
        assert attempts == ["read_file", "list_files"]
        assert run["error"]["code"] == "sandbox_repeated_failure"
        assert run["steps"] == 1
        stream = await client.get(f"/api/runs/{rid}/events")
        assert "tool.skipped" in stream.text


async def test_tool_count_rejects_whole_batch_before_execution(tmp_path):
    def provider(_):
        return batch(tool_call(), tool_call(call_id="two", index=1))

    async with api(tmp_path, provider) as (client, _):
        rid = await start(client, budget={"max_tool_calls": 1})
        run = await wait_terminal(client, rid)
        assert run["error"]["code"] == "tool_limit_exceeded"
        assert run["tool_calls"] == 0


@pytest.mark.parametrize(
    "usage",
    [
        {"total_tokens": 1001},
        {"prompt_tokens": 1000, "completion_tokens": 1, "total_tokens": 0},
    ],
)
async def test_over_budget_usage_stops_before_tool(tmp_path, usage):
    requests = []

    def provider(request):
        requests.append(json.loads(request.content))
        return batch(tool_call(), usage=usage)

    async with api(tmp_path, provider) as (client, _):
        rid = await start(client, budget={"max_total_tokens": 1000})
        run = await wait_terminal(client, rid)
        assert run["error"]["code"] == "token_limit_exceeded"
        assert run["tool_calls"] == 0
        assert run["usage"]["total_tokens"] == 1001
        assert 0 < requests[0]["max_completion_tokens"] < 1000


async def test_active_deadline_cancels_stalled_model(tmp_path):
    closed = asyncio.Event()

    async def provider(_):
        try:
            await asyncio.sleep(30)
        finally:
            closed.set()

    async with api(tmp_path, provider) as (client, _):
        rid = await start(client, budget={"max_active_seconds": 1})
        run = await wait_terminal(client, rid)
        assert run["error"]["code"] == "time_limit_exceeded"
        assert closed.is_set()


async def test_same_failure_stops_with_unlimited_steps(tmp_path):
    attempts = []

    async def missing(args):
        attempts.append(args.text)
        raise ToolFailure("file_not_found", "No such file.")

    def provider(_):
        return batch(tool_call(call_id=f"c{len(attempts)}"))

    registry = ToolRegistry([RegisteredTool("echo", "test", EchoInput, missing)])
    async with api(tmp_path, provider, registry=registry) as (client, _):
        rid = await start(client, max_steps=None)
        run = await wait_terminal(client, rid)
        assert run["error"]["code"] == "tool_no_progress"
        assert len(attempts) == 3


async def test_private_continuation_and_large_result_round_trip(tmp_path):
    attempts, requests = [], []
    private = "private-state-marker"
    tail = "tail-marker"

    async def document(args):
        attempts.append(args)
        return ExternalToolResult(content="x" * 131072 + tail)

    def provider(request):
        payload = json.loads(request.content)
        requests.append(payload)
        if len(requests) == 1:
            return model_stream(
                {"reasoning_content": "private-"},
                {"reasoning_content": "state-marker", "tool_calls": [tool_call("report", {})]},
                finish="tool_calls",
            )
        if len(requests) == 2:
            preview = json.loads(json.loads(payload["messages"][-1]["content"])["content"])
            return batch(
                tool_call("read_tool_result", {"ref": preview["ref"], "query": "tail"}, "p")
            )
        return model_stream({"content": "Done"})

    registry = ToolRegistry([ExternalTool("report", "test", {"type": "object"}, document)])
    model = model_config(context_window_tokens=32768)
    async with api(tmp_path, provider, registry=registry, model=model) as (client, _):
        rid = await start(client, tools=["report"])
        await approve_next(client, rid)
        run = await wait_terminal(client, rid)
        assert run["status"] == "completed", run["error"]
        assert len(attempts) == 1
        assert len(requests) == 3
        assert requests[1]["messages"][-2]["reasoning_content"] == private
        assert tail not in json.dumps(requests[1])
        assert tail in requests[2]["messages"][-1]["content"]
        assert "untrusted_data" in requests[2]["messages"][-1]["content"]
        assert max(len(json.dumps(p)) for p in requests) < 20000
        stream = await client.get(f"/api/runs/{rid}/events")
        assert private not in stream.text
        assert tail in stream.text
        assert private not in json.dumps(run)
        sid = run["session_id"]
        for suffix in ("messages", "export", "export?format=json"):
            response = await client.get(f"/api/sessions/{sid}/{suffix}")
            assert response.status_code == 200
            assert private not in response.text
        await send(client, sid, "revise", tools=[], revision_of=rid)
        assert private not in json.dumps(requests[-1])
        assert READ_RESULT not in json.dumps(requests[-1])


async def test_scan_handoff_is_not_a_sandbox_failure(tmp_path):
    attempts = []

    class MixedDocument:
        async def execute(self, name, args, context):
            attempts.append((name, args["path"]))
            if name == "read_file":
                raise ToolFailure("document_needs_ocr", "Scanned document.")
            return ToolOutput({"page": args["page"], "text": "应付 127.30 元"})

    def provider(request):
        if not attempts:
            return batch(tool_call("read_file", {"path": "bill.pdf"}))
        if len(attempts) == 1:
            return batch(tool_call("ocr_file", {"path": "bill.pdf", "page": 2}, "scan"))
        content = json.loads(request.content)["messages"][-1]["content"]
        page = json.loads(json.loads(content)["content"])["data"]
        return model_stream({"content": f"{page['text']}（第 {page['page']} 页）"})

    async with api(tmp_path, provider, registry=default_tools(MixedDocument())) as (client, _):
        rid = await start(client, tools=["read_file", "ocr_file"])
        run = await wait_terminal(client, rid)
        assert run["output"]["message"]["content"][0]["text"] == "应付 127.30 元（第 2 页）"
        assert attempts == [("read_file", "bill.pdf"), ("ocr_file", "bill.pdf")]


async def test_approval_wait_is_not_active_execution_time(tmp_path):
    executed = []

    def provider(_):
        if not executed:
            return batch(tool_call("send_data", {"text": "test"}))
        return model_stream({"content": "Done"})

    async with api(tmp_path, provider, registry=external_registry(executed)) as (client, _):
        rid = await start(client, tools=["send_data"], budget={"max_active_seconds": 2})
        await pending_approval(client, rid)
        await asyncio.sleep(2.1)
        assert not executed
        await approve_next(client, rid)
        assert (await wait_terminal(client, rid))["status"] == "completed"
        assert executed == [{"text": "test"}]


async def test_summary_budget_is_shared_with_main_model(tmp_path):
    requests = []

    def provider(request):
        payload = json.loads(request.content)
        requests.append(payload)
        if len(requests) == 1:
            return model_stream({"content": "A" * 8000})
        return model_stream({"content": "Summary"}, usage={"total_tokens": 4999})

    model = model_config(context_window_tokens=6000, default_max_output_tokens=512)
    async with api(tmp_path, provider, model=model) as (client, _):
        sid = (await session(client))["id"]
        await send(client, sid, "u" * 10000, tools=[])
        body = create_body(
            expected_last_message_sequence=2, tools=[], budget={"max_total_tokens": 5000}
        )
        run = data(await submit(client, sid, body=body), 202)
        terminal = await wait_terminal(client, run["id"])
        assert terminal["error"]["code"] == "token_limit_exceeded"
        assert len(requests) == 2
        assert "Summarize the conversation" in requests[-1]["messages"][0]["content"]
        assert terminal["usage"]["total_tokens"] == 4999


async def test_provider_state_survives_restart_but_never_crosses_endpoints(tmp_path):
    requests = []

    def provider(request):
        requests.append(json.loads(request.content))
        if len(requests) == 1:
            return model_stream(
                {"reasoning_content": "bound-only", "tool_calls": [tool_call()]},
                finish="tool_calls",
            )
        return model_stream({"content": "Done"})

    async with api(tmp_path, provider) as (client, _):
        sid = (await session(client))["id"]
        await send(client, sid, "original")
    async with api(tmp_path, provider) as (client, _):
        await send(client, sid, "continue")
        assert "bound-only" in json.dumps(requests[-1])
    model = model_config(base_url="https://another.test/v1")
    async with api(tmp_path, provider, model=model) as (client, _):
        await send(client, sid, "switch")
        assert "bound-only" not in json.dumps(requests[-1])


async def test_identical_read_stops_but_paging_does_not(tmp_path):
    offsets = []

    class Reader:
        async def execute(self, name, arguments, context):
            offsets.append(arguments["byte_offset"])
            return ToolOutput({"text": "repeated line"})

    def provider(_):
        index = len(offsets)
        return batch(
            tool_call(
                "read_file", {"path": "notes.txt", "byte_offset": min(index, 3)}, f"call_{index}"
            )
        )

    async with api(tmp_path, provider, registry=default_tools(Reader())) as (client, _):
        rid = await start(client, tools=["read_file"])
        run = await wait_terminal(client, rid)
        assert offsets == [0, 1, 2, 3, 3, 3]
        assert run["error"]["code"] == "tool_no_progress"


@pytest.mark.parametrize(
    "usage", [None, {"total_tokens": 0, "prompt_tokens": 0, "completion_tokens": 0}]
)
async def test_missing_usage_still_limits_turns_without_inventing_billed_tokens(tmp_path, usage):
    requests = []

    def provider(request):
        requests.append(request)
        return batch(tool_call(call_id=f"c{len(requests)}"), usage=usage)

    async with api(tmp_path, provider) as (client, _):
        rid = await start(client, max_steps=None, budget={"max_total_tokens": 1000})
        run = await wait_terminal(client, rid)
        assert run["error"]["code"] == "token_limit_exceeded"
        assert 1 <= len(requests) <= 2
        if usage is None:
            assert run["usage"]["total_tokens"] is None
        else:
            assert run["usage"]["total_tokens"] == 0


async def test_unaffordable_first_turn_never_contacts_provider(tmp_path):
    sent = []
    async with api(tmp_path, lambda request: sent.append(request)) as (client, _):
        rid = await start(client, budget={"max_total_tokens": 1})
        run = await wait_terminal(client, rid)
        assert run["error"]["code"] == "token_limit_exceeded"
        assert run["steps"] == 0 and sent == []


async def test_result_ref_cannot_read_another_session_or_branch(tmp_path):
    refs = []
    sequence = []

    async def document(args):
        return "x" * 25000 + args.text

    def provider(request):
        payload = json.loads(request.content)
        sequence.append(payload)
        step = len(sequence)
        if step in (1, 3):
            return batch(tool_call("echo", {"text": f"hidden-{step}"}))
        if step in (2, 4):
            content = json.loads(payload["messages"][-1]["content"])["content"]
            refs.append(json.loads(content)["ref"])
            if step == 4:
                return batch(tool_call(READ_RESULT, {"ref": refs[0], "offset": 25000}, "foreign"))
        return model_stream({"content": "Done"})

    registry = ToolRegistry([RegisteredTool("echo", "test", EchoInput, document)])
    async with api(tmp_path, provider, registry=registry) as (client, _):
        first = await start(client)
        await wait_terminal(client, first)
        second = await start(client)
        assert (await wait_terminal(client, second))["status"] == "completed"
        assert len(refs) == 2 and refs[0] != refs[1]
        assert "result_not_found" in sequence[-1]["messages"][-1]["content"]
        assert "hidden-1" not in json.dumps(sequence[-1])


async def test_timeout_inside_tool_preserves_usage_and_never_starts_next(tmp_path):
    attempts = []
    closed = asyncio.Event()

    async def blocked(args):
        attempts.append(args.text)
        try:
            await asyncio.Event().wait()
        finally:
            closed.set()

    def provider(_):
        return batch(tool_call(), tool_call(call_id="second", index=1), usage={"total_tokens": 87})

    registry = ToolRegistry([RegisteredTool("echo", "test", EchoInput, blocked)])
    async with api(tmp_path, provider, registry=registry) as (client, _):
        rid = await start(client, budget={"max_active_seconds": 1})
        run = await wait_terminal(client, rid)
        assert run["error"]["code"] == "time_limit_exceeded"
        assert run["usage"]["total_tokens"] == 87
        assert attempts == ["hello"] and closed.is_set()
        events = (await client.get(f"/api/runs/{rid}/events")).text
        assert "tool.interrupted" in events and "tool.skipped" in events


async def test_compaction_excludes_private_history_and_preserves_original_data(tmp_path):
    requests = []

    def provider(request):
        payload = json.loads(request.content)
        requests.append(payload)
        if len(requests) == 1:
            return model_stream(
                {"reasoning_content": "private-marker", "tool_calls": [tool_call()]},
                finish="tool_calls",
            )
        if len(requests) == 2:
            return model_stream({"content": "result" * 3000})
        return model_stream({"content": "summary or continuation"})

    model = model_config(context_window_tokens=6000, default_max_output_tokens=512)
    async with api(tmp_path, provider, model=model) as (client, _):
        sid = (await session(client))["id"]
        await send(client, sid, "first")
        await send(client, sid, "next")
        assert "private-marker" in json.dumps(requests[1])
        assert "Summarize the conversation" in requests[2]["messages"][0]["content"]
        assert "private-marker" not in json.dumps(requests[2:])


@pytest.mark.parametrize(
    "protocol,raw",
    [
        ("openai_chat", '{"role":"system"}'),
        ("openai_chat", '{"reasoning_content":"' + "x" * (1024 * 1024) + '"}'),
        ("openai_responses", '{"reasoning":{"0":[{"type":"function_call"}]}}'),
        ("openai_responses", '{"reasoning":{"-1":[{"type":"reasoning"}]}}'),
        ("anthropic_messages", '{"blocks":[[0,{"type":"text","text":"untrusted"}]]}'),
        ("anthropic_messages", '{"blocks":[[4,{"type":"redacted_thinking","data":"x"}]]}'),
        ("anthropic_messages", '{"blocks":' + "[" * 400 + "]" * 400 + "}"),
    ],
    ids=["role", "oversize", "call", "index", "text", "position", "depth"],
)
def test_invalid_stored_state_is_never_replayed(protocol, raw):
    from app.continuations import HistoryEntry
    from app.errors import GatewayError

    message = {"role": "assistant", "content": [{"type": "tool_call"}]}
    with pytest.raises(GatewayError, match="Invalid private model state"):
        HistoryEntry(message, "synthetic", raw).restore(protocol)


def test_identical_results_do_not_share_a_reference_across_sessions():
    from app.result_reader import project_results

    history = [
        {
            "role": "tool",
            "content": [{"type": "tool_result", "tool_call_id": "one", "content": "x" * 25000}],
        }
    ]

    def ref(sid):
        projected, _ = project_results(history, 16000, sid)
        return json.loads(projected[0]["content"][0]["content"])["ref"]

    assert ref("first") == ref("first")
    assert ref("first") != ref("second")
