"""OCR participates in the real Agent loop, snapshot, stop and SSE replay contracts."""

import asyncio
import json

import pytest
from model_helpers import model_stream, tool_call
from test_attachment_runs import api, attachment_body, upload
from test_ocr_tools import scanned_pdf
from test_sandbox_backend import Remote, context, settings
from test_sandbox_sessions import FakeSandbox
from test_session_api import data, events, session, submit, wait_terminal

from app import ocr_tools
from app.errors import GatewayError
from app.ocr_config import OCRConfig
from app.ocr_tools import OCRInput, _ocr_file
from app.sandbox_backend import OpenSandboxBackend
from app.tools import ToolFailure


class OCRSandbox(FakeSandbox):
    def __init__(self, cache_root):
        super().__init__()
        self.cache_root = cache_root
        self.config = OCRConfig()

    def snapshot(self):
        return {**super().snapshot(), "ocr": self.config.model_dump(mode="json")}

    async def execute(self, name, arguments, context):
        self.calls.append((name, arguments, context))
        self.entered.set()
        if self.block_execution:
            await asyncio.Event().wait()
        return _ocr_file(
            OCRInput.model_validate(arguments),
            context,
            self.config,
            cache_root=self.cache_root / context.run_id,
        )


async def test_attachment_ocr_paging_final_snapshot_and_restart_replay(tmp_path, monkeypatch):
    inferred = []

    def recognize(path, config, context):
        inferred.append(path)
        return {
            "content": "会议决议：批准预算。",
            "line_count": 1,
            "mean_confidence": 0.97,
            "filtered_lines": 0,
        }

    monkeypatch.setattr(ocr_tools, "_recognize", recognize)
    calls, output = [], []
    file = None

    def model(request):
        payload = json.loads(request.content)
        calls.append(payload)
        arguments = {"path": file["path"], "max_bytes": 9}
        results = [message for message in payload["messages"] if message["role"] == "tool"]
        if results:
            result = json.loads(json.loads(results[-1]["content"])["content"])
            assert result["ok"], result
            page = result["data"]
            output.append(page["content"])
            if page["document_eof"]:
                return model_stream({"content": "两页纪要均批准预算。"})
            if page["eof"]:
                arguments["page"] = page["next_page"]
            else:
                arguments.update(
                    page=page["page"], byte_offset=page["next_offset"], result_id=page["result_id"]
                )
        else:
            assert "ocr_candidate" in json.dumps(payload)
            assert "批准预算" not in json.dumps(payload, ensure_ascii=False)
            assert "ocr_file" in {tool["function"]["name"] for tool in payload["tools"]}
        return model_stream(
            {"tool_calls": [tool_call("ocr_file", arguments, call_id=f"ocr_{len(calls)}")]},
            finish="tool_calls",
        )

    sandbox = OCRSandbox(tmp_path / "cache")
    async with api(tmp_path, model, sandbox=sandbox) as (client, app, _):
        created = await session(client)
        file = await upload(client, created["id"], name="scan.pdf", content=scanned_pdf())
        run = data(
            await submit(client, created["id"], body=attachment_body([file["id"]], max_steps=None)),
            202,
        )
        terminal = await wait_terminal(client, run["id"])
        assert terminal["status"] == "completed", terminal["error"]
        assert "".join(output) == "会议决议：批准预算。" * 2
        assert len(inferred) == 2 and len(sandbox.calls) > 2
        assert run["id"] in sandbox.released
        _, snapshot = await app.state.repository.load_run(run["id"])
        assert snapshot["sandbox_config"]["ocr"] == OCRConfig().model_dump(mode="json")
        assert any(tool["definition"]["name"] == "ocr_file" for tool in snapshot["tool_configs"])
        before = events(await client.get(f"/api/runs/{run['id']}/events"))
        assert sum(item["event"]["type"] == "tool.completed" for item in before) == len(
            sandbox.calls
        )
        count = len(calls)

    changed = OCRSandbox(tmp_path / "new-cache")
    changed.config = OCRConfig(dpi=200)
    async with api(tmp_path, model, sandbox=changed) as (client, app, _):
        assert events(await client.get(f"/api/runs/{run['id']}/events")) == before
        cursor = before[3]["sequence"]
        suffix = events(
            await client.get(
                f"/api/runs/{run['id']}/events",
                headers={
                    "Last-Event-ID": f"{run['id']}:{cursor}",
                },
            ),
            first=cursor + 1,
        )
        assert suffix == before[cursor + 1 :]
        assert not changed.calls and len(calls) == count and len(inferred) == 2
        saved_run, saved_snapshot = await app.state.repository.load_run(run["id"])
        with pytest.raises(GatewayError) as error:
            app.state.run_manager._validate_snapshot(saved_run, saved_snapshot)
        assert error.value.detail.code == "configuration_unavailable"


async def test_stop_ocr_waits_for_sandbox_cleanup_and_does_not_answer(tmp_path):
    sandbox = OCRSandbox(tmp_path / "cache")
    sandbox.block_execution = True
    sandbox.release_allowed.clear()
    file, calls = None, []

    def model(request):
        calls.append(request)
        return model_stream(
            {"tool_calls": [tool_call("ocr_file", {"path": file["path"]})]}, finish="tool_calls"
        )

    async with api(tmp_path, model, sandbox=sandbox) as (client, _, _):
        created = await session(client)
        file = await upload(client, created["id"], name="scan.pdf", content=scanned_pdf())
        run = data(await submit(client, created["id"], body=attachment_body([file["id"]])), 202)
        await asyncio.wait_for(sandbox.entered.wait(), 2)
        try:
            response = await client.post(f"/api/runs/{run['id']}/cancel")
            assert response.status_code == 202
            await asyncio.wait_for(sandbox.release_entered.wait(), 2)
            assert data(await client.get(f"/api/runs/{run['id']}"))["status"] == "cancelling"
        finally:
            sandbox.release_allowed.set()
        assert (await wait_terminal(client, run["id"]))["status"] == "cancelled"
        assert len(calls) == 1 and run["id"] in sandbox.released
        replay = events(await client.get(f"/api/runs/{run['id']}/events"))
        assert not any(item["event"]["type"] == "agent.completed" for item in replay)
        assert len(sandbox.calls) == 1


async def test_ocr_remote_timeout_and_stop_destroy_container(tmp_path):
    for cancel in (True, False):
        peer = Remote()
        peer.command_release = asyncio.Event()
        backend = OpenSandboxBackend(
            settings(ocr=OCRConfig(timeout_seconds=0.05)), sandbox_factory=peer.create
        )
        task = asyncio.create_task(
            backend.execute("ocr_file", {"path": "scan.pdf"}, context(tmp_path))
        )
        await asyncio.wait_for(peer.entered.wait(), 1)
        if cancel:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            with pytest.raises(ToolFailure) as error:
                await task
            assert error.value.code == "sandbox_timeout"
        assert peer.kills == [0] and not backend._runs


async def test_disabled_execution_is_rejected_before_sandbox_creation(tmp_path):
    peer = Remote()
    backend = OpenSandboxBackend(settings(), sandbox_factory=peer.create)
    with pytest.raises(ToolFailure) as error:
        await backend.execute("ocr_file", {"path": "scan.pdf"}, context(tmp_path))
    assert error.value.code == "ocr_disabled" and not peer.creates


async def test_ocr_config_and_timeout_are_server_owned(tmp_path):
    import base64
    import shlex

    peer = Remote()
    config = OCRConfig(dpi=200, timeout_seconds=1)
    backend = OpenSandboxBackend(settings(ocr=config), sandbox_factory=peer.create)
    await backend.execute("ocr_file", {"path": "scan.pdf"}, context(tmp_path))
    argv = shlex.split(peer.commands[0][1])
    assert json.loads(base64.b64decode(argv[-1])) == config.model_dump(mode="json")
    assert peer.commands[0][2].timeout.total_seconds() == 1
    snapshot = backend.snapshot()
    snapshot["ocr"]["dpi"] = 72
    assert backend.snapshot()["ocr"]["dpi"] == 200
    await backend.close()
