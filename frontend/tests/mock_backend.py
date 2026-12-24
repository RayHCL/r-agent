"""Local browser QA server using the real API, RunManager and SQLite repository.

Run from the repository root:
    backend/.venv/bin/python frontend/tests/mock_backend.py

The server listens on 127.0.0.1:8001. No credentials or network model calls are used.
SQLite lives in memory by default; pass --database /tmp/r-agent-qa.sqlite3 to test
server restart persistence. All application endpoints are the real /api routes.

Select model ``local-test``. Messages containing 工具, 步骤 or echo trigger the
real echo tool, followed by a final model response. 慢速 or 停止 produces a long
stream for cancellation checks. Text containing 工具慢速 delays the tool itself.

POST /__test__/disconnect-next closes the next SSE subscription after five data
frames. GET /__test__/state reports model calls, tool calls and subscriptions,
including Last-Event-ID, so reconnect behavior can be independently verified.
These two endpoints exist only in this test harness.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from uuid import uuid4

import httpx
import uvicorn

BACKEND = Path(__file__).resolve().parents[2] / "backend"
sys.path.insert(0, str(BACKEND))

from app.config import ModelConfig, Settings  # noqa: E402
from app.main import create_app  # noqa: E402
from app.tools import EchoInput, RegisteredTool, ToolRegistry  # noqa: E402


class ProviderStream(httpx.AsyncByteStream):
    """Pace actual provider frames so the real adapter exercises incremental IO."""

    def __init__(self, deltas: list[dict], finish: str, delay: float) -> None:
        self.deltas = deltas
        self.finish = finish
        self.delay = delay

    async def __aiter__(self) -> AsyncIterator[bytes]:
        response_id = f"chat_qa_{uuid4().hex}"
        for delta in self.deltas:
            await asyncio.sleep(self.delay)
            value = {
                "id": response_id,
                "choices": [{"index": 0, "delta": delta, "finish_reason": None}],
            }
            yield f"data: {json.dumps(value, ensure_ascii=False)}\n\n".encode()
        finish = {
            "id": response_id,
            "choices": [{"index": 0, "delta": {}, "finish_reason": self.finish}],
        }
        yield f"data: {json.dumps(finish)}\n\n".encode()
        usage = {
            "id": response_id,
            "choices": [],
            "usage": {"prompt_tokens": 24, "completion_tokens": 36, "total_tokens": 60},
        }
        yield f"data: {json.dumps(usage)}\n\n".encode()
        yield b"data: [DONE]\n\n"


class MockBackend:
    def __init__(self, database: str = ":memory:") -> None:
        self.disconnect_next = False
        self.cut_connections = 0
        self.model_calls = 0
        self.tool_calls = 0
        self.subscriptions: list[dict] = []
        self.app = create_app(
            settings=Settings(
                database_path=Path(database),
                sse_heartbeat_seconds=1,
                cors_origins=["http://localhost:5173", "http://127.0.0.1:5173"],
            ),
            models=[
                ModelConfig(
                    id="local-test",
                    protocol="openai_chat",
                    model="local-deterministic-test",
                    base_url="https://model.invalid/v1",
                    api_key_env=None,
                )
            ],
            http_transport=httpx.MockTransport(self.provider),
            tool_registry=ToolRegistry(
                [
                    RegisteredTool(
                        name="echo",
                        description="返回输入文本，用于验证工具执行流程。",
                        input_model=EchoInput,
                        handler=self.echo,
                    )
                ]
            ),
        )

    async def echo(self, arguments: EchoInput) -> str:
        self.tool_calls += 1
        await asyncio.sleep(12 if "工具慢速" in arguments.text else 0.8)
        return arguments.text

    def provider(self, request: httpx.Request) -> httpx.Response:
        self.model_calls += 1
        payload = json.loads(request.content)
        messages = payload["messages"]
        prompt = next(
            (
                message.get("content", "")
                for message in reversed(messages)
                if message["role"] == "user"
            ),
            "",
        )
        wants_tool = any(word in prompt.lower() for word in ("工具", "步骤", "echo"))
        allowed_tools = {tool["function"]["name"] for tool in payload.get("tools", [])}
        if messages[-1]["role"] == "user" and wants_tool and "echo" in allowed_tools:
            arguments = json.dumps({"text": prompt}, ensure_ascii=False)
            deltas = [
                {"content": "我会调用 echo 工具验证输入，然后整理结果。"},
                {
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": f"call_qa_{uuid4().hex}",
                            "type": "function",
                            "function": {"name": "echo", "arguments": ""},
                        }
                    ]
                },
                *[
                    {"tool_calls": [{"index": 0, "function": {"arguments": chunk}}]}
                    for chunk in (
                        arguments[index : index + 6] for index in range(0, len(arguments), 6)
                    )
                ],
            ]
            stream = ProviderStream(deltas, "tool_calls", 0.12)
        else:
            if messages[-1]["role"] == "tool":
                answer = (
                    "## 执行结果\n\n"
                    "echo 工具已返回输入文本，本次工具流程完成。\n\n"
                    "- 输入已保存到会话\n- 工具调用与结果已记录\n"
                    "- 这是一条本地测试响应\n\n"
                    "你可以继续提问，或刷新页面查看持久化的会话历史。"
                )
            else:
                answer = (
                    "你好，我是 R-Agent。\n\n"
                    "这是一条本地测试响应，用于检查流式展示、会话历史和断线恢复。\n\n"
                    "发送“展示工具执行步骤”可以体验 echo 工具调用。"
                )
            slow = any(word in prompt for word in ("慢速", "停止"))
            if slow:
                answer = (
                    "正在逐步输出测试内容，你可以随时点击停止。\n\n"
                    + "这段文字用于观察流式状态，停止后已生成内容会保留。" * 8
                )
            deltas = [{"content": answer[index : index + 3]} for index in range(0, len(answer), 3)]
            stream = ProviderStream(deltas, "stop", 0.28 if slow else 0.08)
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=stream)

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = scope["path"]
        if path == "/__test__/disconnect-next" and scope["method"] == "POST":
            self.disconnect_next = True
            await self.json(send, {"disconnect_next": True})
            return
        if path == "/__test__/state" and scope["method"] == "GET":
            await self.json(
                send,
                {
                    "model_calls": self.model_calls,
                    "tool_calls": self.tool_calls,
                    "cut_connections": self.cut_connections,
                    "subscriptions": self.subscriptions,
                },
            )
            return
        is_subscription = path.startswith("/api/runs/") and path.endswith("/events")
        if not is_subscription:
            await self.app(scope, receive, send)
            return
        headers = dict(scope.get("headers", []))
        self.subscriptions.append(
            {
                "path": path,
                "last_event_id": headers.get(b"last-event-id", b"").decode(),
                "query": scope.get("query_string", b"").decode(),
            }
        )
        if not self.disconnect_next:
            await self.app(scope, receive, send)
            return
        self.disconnect_next = False
        closed = asyncio.Event()
        data_frames = 0

        async def tracked_send(message):
            nonlocal data_frames
            if closed.is_set():
                return
            if message["type"] == "http.response.body":
                data_frames += message.get("body", b"").count(b"data: ")
                if data_frames >= 5 and message.get("more_body", False):
                    await send({**message, "more_body": False})
                    self.cut_connections += 1
                    closed.set()
                    return
            await send(message)

        async def tracked_receive():
            if closed.is_set():
                return {"type": "http.disconnect"}
            incoming = asyncio.create_task(receive())
            disconnected = asyncio.create_task(closed.wait())
            try:
                done, _ = await asyncio.wait(
                    (incoming, disconnected), return_when=asyncio.FIRST_COMPLETED
                )
                if disconnected in done:
                    return {"type": "http.disconnect"}
                return incoming.result()
            finally:
                for task in (incoming, disconnected):
                    if not task.done():
                        task.cancel()
                await asyncio.gather(incoming, disconnected, return_exceptions=True)

        await self.app(scope, tracked_receive, tracked_send)

    @staticmethod
    async def json(send, value: dict) -> None:
        body = json.dumps(value, ensure_ascii=False).encode()
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"application/json")],
            }
        )
        await send({"type": "http.response.body", "body": body})


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8001)
    parser.add_argument("--database", default=":memory:")
    args = parser.parse_args()
    uvicorn.run(MockBackend(args.database), host="127.0.0.1", port=args.port)
