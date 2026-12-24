"""Opt-in real PaddleOCR inside OpenSandbox; only the conversation model is mocked."""

import asyncio
import io
import json
import os
from pathlib import Path

import pytest
from model_helpers import model_stream, tool_call
from PIL import Image, ImageDraw, ImageFont
from test_attachment_runs import attachment_body, upload
from test_opensandbox_live import ObservedSandbox, api
from test_opensandbox_live import live_settings as live_settings
from test_session_api import data, events, session, submit

pytestmark = pytest.mark.skipif(
    os.environ.get("R_AGENT_TEST_OCR") != "1",
    reason="Set R_AGENT_TEST_OCR=1 after building the PaddleOCR sandbox image",
)


def scan(format, language="en"):
    font = ImageFont.load_default(size=60)
    if language == "zh":
        fonts = [
            os.environ.get("R_AGENT_TEST_OCR_FONT", ""),
            "/System/Library/Fonts/STHeiti Medium.ttc",
            "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
        ]
        path = next((path for path in fonts if path and Path(path).is_file()), None)
        if path is None:
            pytest.fail("Set R_AGENT_TEST_OCR_FONT to a Chinese font for real OCR acceptance")
        font = ImageFont.truetype(path, size=60)
    images = []
    texts = ("会议预算 42 万元", "会议预算 73 万元") if language == "zh" else (
        "OCR BUDGET 42", "OCR BUDGET 73"
    )
    for text in texts:
        image = Image.new("RGB", (1000, 300), "white")
        ImageDraw.Draw(image).text(
            (60, 100), text, fill="black", font=font
        )
        images.append(image)
    buffer = io.BytesIO()
    if format == "pdf":
        images[0].save(
            buffer, format="PDF", resolution=100, save_all=True, append_images=images[1:]
        )
    else:
        images[0].save(buffer, format="PNG")
    return buffer.getvalue()


@pytest.mark.parametrize("format,language", [("png", "en"), ("pdf", "en"),
                                           ("png", "zh"), ("pdf", "zh")])
async def test_real_ocr_upload_pages_final_and_replay(live_settings, format, language):
    sandbox = ObservedSandbox(live_settings)
    file, recognized, calls = None, [], []

    def model(request):
        payload = json.loads(request.content)
        calls.append(payload)
        arguments = {"path": file["path"]}
        results = [message for message in payload["messages"] if message["role"] == "tool"]
        if results:
            result = json.loads(results[-1]["content"])
            assert result["ok"], result
            page = result["data"]
            recognized.append(page["content"])
            assert ("预算" if language == "zh" else "BUDGET") in page["content"]
            if page["document_eof"]:
                return model_stream({"content": "Recognized: " + "; ".join(recognized)})
            arguments["page"] = page["next_page"]
        return model_stream(
            {"tool_calls": [tool_call("ocr_file", arguments, call_id=f"page_{len(calls)}")]},
            finish="tool_calls",
        )

    async with api(live_settings, sandbox, model) as (client, app):
        created = await session(client)
        raw = scan(format, language)
        file = await upload(client, created["id"], name=f"scan.{format}", content=raw)
        run = data(await submit(client, created["id"], body=attachment_body([file["id"]])), 202)
        async with asyncio.timeout(300):
            while True:
                terminal = data(await client.get(f"/api/runs/{run['id']}"))
                if terminal["status"] in {"completed", "failed", "interrupted", "cancelled"}:
                    break
                await asyncio.sleep(0.1)
        assert terminal["status"] == "completed", terminal["error"]
        assert "42" in recognized[0]
        if format == "pdf":
            assert len(recognized) == 2 and "73" in recognized[1]
        assert run["id"] in sandbox.confirmed_deleted
        _, snapshot = await app.state.repository.load_run(run["id"])
        assert snapshot["sandbox_config"]["ocr"]["engine"] == "paddleocr"
        replay = events(await client.get(f"/api/runs/{run['id']}/events"))
        lifecycle = [item["event"] for item in replay if item["event"]["type"] == "sandbox.status"]
        assert [item["status"] for item in lifecycle] == [
            "creating", "running", "releasing", "released"
        ]
        assert lifecycle[-1]["sandbox_id"] == sandbox.created[run["id"]][0]
        command_count = len(sandbox.commands)
        assert events(await client.get(f"/api/runs/{run['id']}/events")) == replay
        assert len(sandbox.commands) == command_count
    restarted = ObservedSandbox(live_settings)
    async with api(live_settings, restarted, model) as (client, _):
        assert events(await client.get(f"/api/runs/{run['id']}/events")) == replay
        download = await client.get(f"/api/sessions/{created['id']}/files/{file['id']}/content")
        assert download.content == raw and not restarted.commands


async def test_real_ocr_stop_confirms_container_deletion(live_settings):
    class RunningOCR(ObservedSandbox):
        def __init__(self, settings):
            super().__init__(settings)
            self.started = asyncio.Event()

        async def _command(self, sandbox, name, arguments):
            self.started.set()
            return await super()._command(sandbox, name, arguments)

    sandbox = RunningOCR(live_settings)
    file, calls = None, []

    def model(request):
        calls.append(request)
        return model_stream(
            {"tool_calls": [tool_call("ocr_file", {"path": file["path"]})]},
            finish="tool_calls",
        )

    async with api(live_settings, sandbox, model) as (client, _):
        created = await session(client)
        raw = scan("png")
        file = await upload(client, created["id"], name="scan.png", content=raw)
        run = data(await submit(client, created["id"], body=attachment_body([file["id"]])), 202)
        await asyncio.wait_for(sandbox.started.wait(), 60)
        # Let the real remote worker enter its cold model startup before cancelling.
        await asyncio.sleep(0.5)
        assert (
            data(await client.post(f"/api/runs/{run['id']}/cancel"), 202)["status"] == "cancelling"
        )
        async with asyncio.timeout(60):
            while True:
                terminal = data(await client.get(f"/api/runs/{run['id']}"))
                if terminal["status"] == "cancelled":
                    break
                assert terminal["status"] not in {"completed", "failed", "interrupted"}, terminal
                await asyncio.sleep(0.1)
        assert run["id"] in sandbox.confirmed_deleted and len(calls) == 1
        replay = events(await client.get(f"/api/runs/{run['id']}/events"))
        assert replay[-1]["event"]["type"] == "agent.cancelled"
        lifecycle = [item["event"] for item in replay if item["event"]["type"] == "sandbox.status"]
        assert lifecycle[-1]["status"] == "released"
        assert lifecycle[-1]["sandbox_id"] == sandbox.created[run["id"]][0]
        assert any(item["event"]["type"] == "tool.interrupted" for item in replay)
        downloaded = await client.get(f"/api/sessions/{created['id']}/files/{file['id']}/content")
        assert downloaded.content == raw
