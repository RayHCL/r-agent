"""Uploaded files remain session-owned data and enter Agent context on demand."""

import asyncio
import hashlib
import json
from contextlib import asynccontextmanager
from uuid import uuid4

import httpx
import pytest
from document_helpers import pdf_bytes, pptx_bytes, xlsx_bytes
from model_helpers import model_config, model_stream, tool_call
from test_docx_reader import docx_bytes, paragraph
from test_sandbox_sessions import FakeSandbox
from test_session_api import create_body, data, error, events, session, submit, wait_terminal

from app.config import Settings
from app.main import create_app

SECRET = "sandbox-key-must-never-appear-in-attachments"
FILE_TOOLS = {"list_files", "read_file", "search_text", "ocr_file"}


@asynccontextmanager
async def api(tmp_path, handler=None, *, sandbox=None, supports_tools=True):
    sandbox = sandbox if sandbox is not None else FakeSandbox()
    app = create_app(
        settings=Settings(
            database_path=tmp_path / "attachment-runs.sqlite3",
            workspace_root=tmp_path / "workspace",
            opensandbox_api_key=SECRET,
        ),
        models=[model_config(supports_tools=supports_tools)],
        http_transport=httpx.MockTransport(
            handler or (lambda _: model_stream({"content": "Done"}))
        ),
        sandbox_backend=sandbox,
    )
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            yield client, app, sandbox


async def upload(
    client, session_id, *, name="研究记录.txt", content=b"secret file body", mime="text/plain"
):
    response = await client.post(
        f"/api/sessions/{session_id}/files", files={"file": (name, content, mime)}
    )
    file = data(response, 201)
    assert SECRET not in response.text
    return file


def prompt(text):
    return {"role": "user", "content": [{"type": "text", "text": text}]}


def attachment_body(file_ids, *, text="请查看文件并简要回答。", **overrides):
    return create_body(input=prompt(text), tools=[], attachments=file_ids, **overrides)


async def test_upload_metadata_then_sandbox_read_then_final_and_durable_message(tmp_path):
    content = "CONTENT-ONLY-AFTER-TOOL\n答案是 42。".encode()
    requests = []
    file = None

    def provider(request):
        payload = json.loads(request.content)
        requests.append(payload)
        if len(requests) == 1:
            assert file["path"] in json.dumps(payload, ensure_ascii=False)
            assert file["name"] in json.dumps(payload, ensure_ascii=False)
            assert "CONTENT-ONLY-AFTER-TOOL" not in json.dumps(payload)
            return model_stream(
                {"tool_calls": [tool_call("read_file", {"path": file["path"]})]},
                finish="tool_calls",
            )
        assert "CONTENT-ONLY-AFTER-TOOL" in json.dumps(payload)
        return model_stream({"content": "文件中的答案是 42。"})

    async with api(tmp_path, provider) as (client, app, sandbox):
        created = await session(client)
        file = await upload(client, created["id"], content=content)
        assert file["readable_text"] is True
        assert file["sha256"] == hashlib.sha256(content).hexdigest()
        assert file["size_bytes"] == len(content)
        run = data(await submit(client, created["id"], body=attachment_body([file["id"]])), 202)
        final = await wait_terminal(client, run["id"])
        assert final["status"] == "completed", final["error"]
        assert set(final["config"]["tools"]) == FILE_TOOLS
        assert len(final["config"]["tools"]) == 4
        assert {item["function"]["name"] for item in requests[0]["tools"]} == FILE_TOOLS
        assert len(sandbox.calls) == 1
        name, arguments, context = sandbox.calls[0]
        assert name == "read_file" and arguments["path"] == file["path"]
        assert context.session_id == created["id"]
        assert (context.workspace_root / file["path"]).read_bytes() == content
        assert run["id"] in sandbox.released

        messages = data(await client.get(f"/api/sessions/{created['id']}/messages"))["items"]
        user = next(message for message in messages if message["role"] == "user")
        assert user["content"] == prompt("请查看文件并简要回答。")["content"]
        assert user["attachments"] == [file]
        replay = events(await client.get(f"/api/runs/{run['id']}/events"))
        user_event = next(
            item["event"]["message"]
            for item in replay
            if item["event"]["type"] == "message.created"
            and item["event"]["message"]["role"] == "user"
        )
        assert user_event == user
        public = json.dumps([file, final, messages, replay, requests], ensure_ascii=False)
        assert SECRET not in public
        assert str(app.state.workspace_root) not in public


@pytest.mark.parametrize("foreign", [True, False])
async def test_attachment_reference_is_scoped_to_session_and_rejects_unknown_ids(tmp_path, foreign):
    model_calls = []

    def provider(request):
        model_calls.append(request)
        return model_stream({"content": "Should not execute"})

    async with api(tmp_path, provider) as (client, _, sandbox):
        source, target = await session(client), await session(client)
        file = await upload(client, source["id"])
        selected_id = file["id"] if foreign else f"file_{uuid4().hex}"
        error(
            await submit(client, target["id"], body=attachment_body([selected_id])),
            404,
            "file_not_found",
        )
        assert not model_calls and not sandbox.calls
        assert data(await client.get(f"/api/sessions/{target['id']}/messages"))["items"] == []
        assert data(await client.get(f"/api/sessions/{source['id']}/files"))["items"] == [file]


@pytest.mark.parametrize("selection", ["duplicate", "too_many", "object"])
async def test_invalid_attachment_selection_is_rejected_before_execution(tmp_path, selection):
    async with api(tmp_path) as (client, _, sandbox):
        created = await session(client)
        file = await upload(client, created["id"])
        values = {
            "duplicate": [file["id"], file["id"]],
            "too_many": [f"file_{uuid4().hex}" for _ in range(9)],
            "object": [file],
        }[selection]
        error(
            await submit(client, created["id"], body=attachment_body(values)),
            422,
            "invalid_request",
        )
        assert not sandbox.calls
        assert data(await client.get(f"/api/sessions/{created['id']}/messages"))["items"] == []


async def test_current_attachments_require_tool_capable_model_without_losing_upload(tmp_path):
    model_calls = []

    def provider(request):
        model_calls.append(request)
        return model_stream({"content": "Should not execute"})

    async with api(tmp_path, provider, supports_tools=False) as (client, _, sandbox):
        created = await session(client)
        file = await upload(client, created["id"])
        error(
            await submit(client, created["id"], body=attachment_body([file["id"]])),
            422,
            "attachments_require_tools",
        )
        assert not model_calls and not sandbox.calls
        assert data(await client.get(f"/api/sessions/{created['id']}/files"))["items"] == [file]
        assert data(await client.get(f"/api/sessions/{created['id']}/messages"))["items"] == []


async def test_attachment_order_and_auto_tools_do_not_duplicate_selected_tool(tmp_path):
    requests = []

    def provider(request):
        requests.append(json.loads(request.content))
        return model_stream({"content": "Files received"})

    async with api(tmp_path, provider) as (client, _, _):
        created = await session(client)
        first = await upload(client, created["id"], name="first.txt")
        second = await upload(client, created["id"], name="second.txt")
        body = attachment_body([second["id"], first["id"]])
        body["tools"] = ["read_file", "echo"]
        run = data(await submit(client, created["id"], body=body), 202)
        final = await wait_terminal(client, run["id"])
        assert final["status"] == "completed", final["error"]
        assert set(final["config"]["tools"]) == FILE_TOOLS | {"echo"}
        assert len(final["config"]["tools"]) == 5
        messages = data(await client.get(f"/api/sessions/{created['id']}/messages"))["items"]
        assert messages[0]["attachments"] == [second, first]
        upstream = json.dumps(requests[0]["messages"], ensure_ascii=False)
        assert upstream.index(second["path"]) < upstream.index(first["path"])


async def test_binary_upload_exposes_metadata_without_claiming_text_extraction(tmp_path):
    requests = []
    content = b"\x89PNG\r\n\x1a\n\x00PRIVATE-BINARY-CONTENT\xff"

    def provider(request):
        requests.append(json.loads(request.content))
        return model_stream({"content": "当前文件尚不支持文本解析。"})

    async with api(tmp_path, provider) as (client, _, sandbox):
        created = await session(client)
        file = await upload(
            client, created["id"], name="image.png", content=content, mime="image/png"
        )
        assert file["readable_text"] is False
        run = data(await submit(client, created["id"], body=attachment_body([file["id"]])), 202)
        assert (await wait_terminal(client, run["id"]))["status"] == "completed"
        user_context = requests[0]["messages"][-1]["content"]
        serialized = json.dumps(user_context, ensure_ascii=False)
        assert file["path"] in serialized and "image.png" in serialized
        assert "readable_text" in serialized and "false" in serialized
        assert "PRIVATE-BINARY-CONTENT" not in serialized
        assert not sandbox.calls
        downloaded = await client.get(f"/api/sessions/{created['id']}/files/{file['id']}/content")
        assert downloaded.status_code == 200
        assert downloaded.content == content


async def test_attachment_records_replay_and_idempotent_retry_survive_restart(tmp_path):
    calls = []

    def provider(request):
        calls.append(json.loads(request.content))
        return model_stream({"content": "Upload recorded"})

    async with api(tmp_path, provider) as (client, _, _):
        created = await session(client)
        file = await upload(client, created["id"], content=b"persist me")
        body = attachment_body([file["id"]])
        run = data(await submit(client, created["id"], key="upload-replay-1", body=body), 202)
        assert (await wait_terminal(client, run["id"]))["status"] == "completed"
        before = events(await client.get(f"/api/runs/{run['id']}/events"))
        retried = data(await submit(client, created["id"], key="upload-replay-1", body=body))
        assert retried["id"] == run["id"]
        assert len(calls) == 1
        changed = attachment_body([])
        error(
            await submit(client, created["id"], key="upload-replay-1", body=changed),
            409,
            "idempotency_conflict",
        )

    async with api(tmp_path, provider) as (client, _, sandbox):
        assert data(await client.get(f"/api/sessions/{created['id']}/files"))["items"] == [file]
        assert events(await client.get(f"/api/runs/{run['id']}/events")) == before
        cursor = before[2]["sequence"]
        suffix = events(
            await client.get(
                f"/api/runs/{run['id']}/events",
                headers={"Last-Event-ID": f"{run['id']}:{cursor}"},
            ),
            first=cursor + 1,
        )
        assert suffix == before[cursor + 1 :]
        messages = data(await client.get(f"/api/sessions/{created['id']}/messages"))["items"]
        assert len([message for message in messages if message["role"] == "user"]) == 1
        assert messages[0]["attachments"] == [file]
        downloaded = await client.get(f"/api/sessions/{created['id']}/files/{file['id']}/content")
        assert downloaded.content == b"persist me"
        assert len(calls) == 1 and not sandbox.calls


async def test_followup_without_new_attachment_can_read_historical_file(tmp_path):
    requests = []
    file = None

    def provider(request):
        payload = json.loads(request.content)
        requests.append(payload)
        if len(requests) == 1:
            return model_stream({"content": "附件已收到。"})
        if len(requests) == 2:
            assert file["path"] in json.dumps(payload, ensure_ascii=False)
            assert "NOT-PRELOADED-HISTORICAL-CONTENT" not in json.dumps(payload)
            return model_stream(
                {
                    "tool_calls": [
                        tool_call("read_file", {"path": file["path"]}, call_id="followup")
                    ]
                },
                finish="tool_calls",
            )
        return model_stream({"content": "Read the original attachment"})

    async with api(tmp_path, provider) as (client, _, sandbox):
        created = await session(client)
        file = await upload(client, created["id"], content=b"NOT-PRELOADED-HISTORICAL-CONTENT")
        first = data(await submit(client, created["id"], body=attachment_body([file["id"]])), 202)
        assert (await wait_terminal(client, first["id"]))["status"] == "completed"
        current = data(await client.get(f"/api/sessions/{created['id']}"))
        second = data(
            await submit(
                client,
                created["id"],
                key=f"followup-{uuid4().hex}",
                body=create_body(
                    input=prompt("现在读取刚才的附件"),
                    tools=[],
                    expected_last_message_sequence=current["last_message_sequence"],
                ),
            ),
            202,
        )
        final = await wait_terminal(client, second["id"])
        assert final["status"] == "completed", final["error"]
        assert set(final["config"]["tools"]) == FILE_TOOLS
        assert len(sandbox.calls) == 1
        assert sandbox.calls[0][1]["path"] == file["path"]


async def test_historical_attachment_does_not_block_a_later_text_only_model(tmp_path):
    async with api(tmp_path) as (client, _, _):
        created = await session(client)
        file = await upload(client, created["id"])
        run = data(await submit(client, created["id"], body=attachment_body([file["id"]])), 202)
        assert (await wait_terminal(client, run["id"]))["status"] == "completed"
    requests = []

    def provider(request):
        requests.append(json.loads(request.content))
        return model_stream({"content": "I can answer a text-only follow-up"})

    async with api(tmp_path, provider, supports_tools=False) as (client, _, sandbox):
        current = data(await client.get(f"/api/sessions/{created['id']}"))
        run = data(
            await submit(
                client,
                created["id"],
                key="text-only-followup",
                body=create_body(
                    tools=[], expected_last_message_sequence=current["last_message_sequence"]
                ),
            ),
            202,
        )
        assert (await wait_terminal(client, run["id"]))["status"] == "completed"
        assert not requests[0].get("tools") and not sandbox.calls
        assert file["path"] in json.dumps(requests[0], ensure_ascii=False)


@pytest.mark.parametrize("format", ["text", "pdf", "xlsx", "pptx"])
async def test_stopping_attachment_tool_keeps_upload_and_message_without_reexecution(
    tmp_path, format
):
    sandbox = FakeSandbox()
    sandbox.block_execution = True
    file = None
    requests = []

    def provider(request):
        requests.append(request)
        return model_stream(
            {"tool_calls": [tool_call("read_file", {"path": file["path"]})]},
            finish="tool_calls",
        )

    async with api(tmp_path, provider, sandbox=sandbox) as (client, _, _):
        created = await session(client)
        raw = {
            "text": lambda: b"keep after stop",
            "pdf": lambda: pdf_bytes(("keep after stop",)),
            "xlsx": lambda: xlsx_bytes("keep after stop"),
            "pptx": lambda: pptx_bytes("keep after stop"),
        }[format]()
        file = await upload(client, created["id"], name=f"file.{format}", content=raw)
        run = data(await submit(client, created["id"], body=attachment_body([file["id"]])), 202)
        await asyncio.wait_for(sandbox.entered.wait(), timeout=2)
        data(await client.post(f"/api/runs/{run['id']}/cancel"), 202)
        assert (await wait_terminal(client, run["id"]))["status"] == "cancelled"
        replay = events(await client.get(f"/api/runs/{run['id']}/events"))
        assert any(event["event"]["type"] == "tool.interrupted" for event in replay)
        assert replay[-1]["event"]["type"] == "agent.cancelled"
        messages = data(await client.get(f"/api/sessions/{created['id']}/messages"))["items"]
        assert messages[0]["attachments"] == [file]
        response = await client.get(f"/api/sessions/{created['id']}/files/{file['id']}/content")
        assert response.content == raw
        assert events(await client.get(f"/api/runs/{run['id']}/events")) == replay
        assert len(requests) == len(sandbox.calls) == 1


@pytest.mark.parametrize("format", ["pdf", "xlsx", "pptx"])
async def test_document_agent_reads_multiple_pages_and_replay_does_not_execute_again(
    tmp_path, format
):
    source = "BODY-MARKER-42 " * 120
    raw = {
        "pdf": lambda: pdf_bytes((source,)),
        "xlsx": lambda: xlsx_bytes(source),
        "pptx": lambda: pptx_bytes(source),
    }[format]()
    file, chunks, calls = None, [], []

    def provider(request):
        payload = json.loads(request.content)
        calls.append(payload)
        results = [item for item in payload["messages"] if item["role"] == "tool"]
        offset = 0
        if results:
            result = json.loads(json.loads(results[-1]["content"])["content"])
            assert result["ok"] is True and result["data"]["format"] == format
            chunks.append(result["data"]["content"])
            if result["data"]["eof"]:
                return model_stream({"content": "Document contains BODY-MARKER-42."})
            offset = result["data"]["next_offset"]
        else:
            assert "BODY-MARKER-42" not in json.dumps(payload)
            assert "read_format" in json.dumps(payload)
        return model_stream(
            {
                "tool_calls": [
                    tool_call(
                        "read_file",
                        {
                            "path": file["path"],
                            "byte_offset": offset,
                            "max_bytes": 1024,
                        },
                        call_id=f"page_{len(calls)}",
                    )
                ]
            },
            finish="tool_calls",
        )

    async with api(tmp_path, provider) as (client, _, sandbox):
        created = await session(client)
        file = await upload(
            client,
            created["id"],
            name=f"报告.{format}",
            content=raw,
            mime="application/octet-stream",
        )
        assert file["readable_text"] is False
        run = data(
            await submit(client, created["id"], body=attachment_body([file["id"]], max_steps=None)),
            202,
        )
        terminal = await wait_terminal(client, run["id"])
        assert terminal["status"] == "completed", terminal["error"]
        assert len(sandbox.calls) >= 2 and source in "".join(chunks)
        before = events(await client.get(f"/api/runs/{run['id']}/events"))
        count = len(calls)
        assert events(await client.get(f"/api/runs/{run['id']}/events")) == before
        assert len(calls) == count

    async with api(tmp_path, provider) as (client, _, sandbox):
        assert events(await client.get(f"/api/runs/{run['id']}/events")) == before
        messages = data(await client.get(f"/api/sessions/{created['id']}/messages"))["items"]
        assert messages[0]["attachments"] == [file]
        download = await client.get(f"/api/sessions/{created['id']}/files/{file['id']}/content")
        assert download.content == raw and not sandbox.calls and len(calls) == count


async def test_historical_docx_with_readable_text_false_is_read_after_restart(tmp_path):
    content = docx_bytes(paragraph("DOCX-HISTORICAL-BODY 会议决议"))
    async with api(tmp_path) as (client, _, _):
        created = await session(client)
        file = await upload(
            client,
            created["id"],
            name="历史会议.docx",
            content=content,
            mime="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        )
        assert file["readable_text"] is False
        first = data(await submit(client, created["id"], body=attachment_body([file["id"]])), 202)
        assert (await wait_terminal(client, first["id"]))["status"] == "completed"
    requests = []

    def provider(request):
        payload = json.loads(request.content)
        requests.append(payload)
        if len(requests) == 1:
            prompt_data = json.dumps(payload, ensure_ascii=False)
            assert "read_format" in prompt_data and "DOCX-HISTORICAL-BODY" not in prompt_data
            return model_stream(
                {"tool_calls": [tool_call("read_file", {"path": file["path"]})]},
                finish="tool_calls",
            )
        result = json.loads(
            next(item for item in reversed(payload["messages"]) if item["role"] == "tool")[
                "content"
            ]
        )
        result = json.loads(result["content"])
        assert result["ok"] is True and "会议决议" in result["data"]["content"]
        assert result["data"]["format"] == "docx"
        return model_stream({"content": "已读取这份会议纪要。"})

    async with api(tmp_path, provider) as (client, _, sandbox):
        current = data(await client.get(f"/api/sessions/{created['id']}"))
        run = data(
            await submit(
                client,
                created["id"],
                key="read-old-word",
                body=create_body(
                    tools=[],
                    expected_last_message_sequence=current["last_message_sequence"],
                    input=prompt("读取刚才上传的 Word 文件"),
                ),
            ),
            202,
        )
        final = await wait_terminal(client, run["id"])
        assert final["status"] == "completed", final["error"]
        assert len(sandbox.calls) == 1 and len(requests) == 2
        replay = events(await client.get(f"/api/runs/{run['id']}/events"))
        assert any(
            item["event"]["type"] == "tool.completed" and item["event"]["status"] == "success"
            for item in replay
        )
        saved = data(await client.get(f"/api/sessions/{created['id']}/files"))["items"]
        assert saved == [file]
