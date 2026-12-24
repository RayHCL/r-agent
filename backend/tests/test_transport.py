import asyncio

import httpx
import pytest

from app.config import ModelConfig
from app.errors import GatewayError
from app.transport import HTTPTransport


class ByteStream(httpx.AsyncByteStream):
    def __init__(self, chunks):
        self.chunks = chunks
        self.closed = False

    async def __aiter__(self):
        for chunk in self.chunks:
            yield chunk

    async def aclose(self):
        self.closed = True


def config(protocol="openai_chat", **values):
    return ModelConfig(
        id="test", model="model", protocol=protocol, base_url="https://provider.test/v1", **values
    )


async def test_sse_multiline_crlf_utf8_split_and_comments():
    data = "\r\n".join(
        [
            ": comment",
            "event: custom",
            'data: {"text":',
            'data: "你好"}',
            "",
            "data: [DONE]",
            "",
            "",
        ]
    ).encode()
    stream = ByteStream([data[i : i + 1] for i in range(len(data))])
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _: httpx.Response(
                200, stream=stream, headers={"content-type": "text/event-stream"}
            )
        )
    ) as client:
        values = [value async for value in HTTPTransport(client).stream(config(), "/test", {})]
    assert values == [{"text": "你好"}]
    assert stream.closed


@pytest.mark.parametrize(
    "payload",
    [b'data: {"x": 1}', b"data: invalid\n\n", b"data: []\n\n", b"data: \xff\n\n", b"x" * 2048],
)
async def test_invalid_or_unbounded_frames_close_connection(payload):
    stream = ByteStream([payload])
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _: httpx.Response(
                200, stream=stream, headers={"content-type": "text/event-stream"}
            )
        )
    ) as client:
        with pytest.raises(GatewayError, match="invalid response"):
            _ = [value async for value in HTTPTransport(client, 1024).stream(config(), "/test", {})]
    assert stream.closed


async def test_provider_auth_headers_and_redirects(monkeypatch):
    monkeypatch.setenv("TEST_PROVIDER_KEY", "a-secret")
    captured = []

    def handler(request):
        captured.append(request)
        return httpx.Response(307, headers={"location": "https://elsewhere.test"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        transport = HTTPTransport(client)
        for protocol in ("openai_chat", "anthropic_messages"):
            with pytest.raises(GatewayError):
                await transport.post(config(protocol, api_key_env="TEST_PROVIDER_KEY"), "/test", {})
    assert len(captured) == 2
    assert captured[0].headers["authorization"] == "Bearer a-secret"
    assert captured[1].headers["x-api-key"] == "a-secret"
    assert captured[1].headers["anthropic-version"] == "2023-06-01"
    assert "authorization" not in captured[1].headers


@pytest.mark.parametrize("streaming", [False, True])
async def test_aggregate_response_limit_closes_stream(streaming):
    frame = b'data: {"text":"small"}\n\n' if streaming else b" " * 32
    source = ByteStream([frame] * 20)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _: httpx.Response(
                200, stream=source, headers={"content-type": "text/event-stream"}
            )
        )
    ) as client:
        transport = HTTPTransport(client, max_response_bytes=len(frame) * 3)
        with pytest.raises(GatewayError) as error:
            if streaming:
                _ = [item async for item in transport.stream(config(), "/test", {})]
            else:
                await transport.post(config(), "/test", {})
        assert error.value.detail.code == "upstream_response_too_large"
    assert source.closed


async def test_event_limit_bounds_many_small_deltas():
    source = ByteStream([b"data: {}\n\n"] * 4)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _: httpx.Response(
                200, stream=source, headers={"content-type": "text/event-stream"}
            )
        )
    ) as client:
        with pytest.raises(GatewayError) as error:
            _ = [
                item
                async for item in HTTPTransport(client, max_events=3).stream(config(), "/t", {})
            ]
        assert error.value.detail.code == "upstream_event_limit"
    assert source.closed


@pytest.mark.parametrize("streaming", [False, True])
async def test_total_deadline_stops_a_provider_that_keeps_sending(streaming):
    class TimelyStream(ByteStream):
        async def __aiter__(self):
            while True:
                await asyncio.sleep(0.005)
                yield b"data: {}\n\n" if streaming else b" "

    source = TimelyStream([])
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _: httpx.Response(
                200, stream=source, headers={"content-type": "text/event-stream"}
            )
        )
    ) as client:
        transport = HTTPTransport(client, step_timeout_seconds=0.04)
        with pytest.raises(GatewayError) as error:
            async with asyncio.timeout(2):
                if streaming:
                    _ = [item async for item in transport.stream(config(), "/t", {})]
                else:
                    await transport.post(config(), "/t", {})
        assert error.value.detail.code == "upstream_timeout"
    assert source.closed


async def test_deadline_does_not_cancel_consumer_between_deltas():
    source = ByteStream([b"data: {}\n\n", b"data: {}\n\n"])
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _: httpx.Response(
                200, stream=source, headers={"content-type": "text/event-stream"}
            )
        )
    ) as client:
        stream = HTTPTransport(client, step_timeout_seconds=0.01).stream(config(), "/t", {})
        assert await anext(stream) == {}
        await asyncio.sleep(0.03)  # Simulate persistence outside the transport.
        with pytest.raises(GatewayError) as error:
            await anext(stream)
        assert error.value.detail.code == "upstream_timeout"
    assert source.closed


async def test_large_single_chunk_of_comments_yields_to_cancellation():
    source = ByteStream([b":heartbeat\n\n" * 10_000])
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _: httpx.Response(
                200, stream=source, headers={"content-type": "text/event-stream"}
            )
        )
    ) as client:

        async def consume():
            return [item async for item in HTTPTransport(client).stream(config(), "/t", {})]

        task = asyncio.create_task(consume())
        await asyncio.sleep(0)
        assert not task.done()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert source.closed
