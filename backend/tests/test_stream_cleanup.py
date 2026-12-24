"""Regression coverage for streams opened before the ASGI response starts."""

import anyio
import pytest
from starlette.requests import ClientDisconnect

from app.streaming import OwnedStreamingResponse


def http_scope() -> dict:
    # ASGI 2.4 reports disconnects through send(), without a receive listener.
    return {"type": "http", "asgi": {"version": "3.0", "spec_version": "2.4"}}


async def unexpected_receive() -> dict:
    raise AssertionError("ASGI 2.4 streaming must not start a disconnect listener")


async def test_disconnect_before_body_starts_closes_prefetched_source():
    source_closed = anyio.Event()
    body_started = False

    async def upstream():
        try:
            yield "first delta"
            yield "second delta"
        finally:
            await anyio.sleep(0)
            source_closed.set()

    source = upstream()
    first = await anext(source)

    async def body():
        nonlocal body_started
        body_started = True
        try:
            yield first
            async for delta in source:
                yield delta
        finally:
            await source.aclose()

    async def disconnected_send(message: dict) -> None:
        assert message["type"] == "http.response.start"
        raise OSError("client disconnected before response body")

    response = OwnedStreamingResponse(body(), source=source, media_type="text/event-stream")
    with pytest.raises(ClientDisconnect):
        await response(http_scope(), unexpected_receive, disconnected_send)

    assert not body_started
    assert source_closed.is_set()


async def test_cancellation_during_delta_send_closes_body_and_source():
    source_closed = anyio.Event()
    body_closed = anyio.Event()
    delta_sent = anyio.Event()

    async def upstream():
        try:
            yield "first delta"
            yield "second delta"
        finally:
            # Cleanup must remain executable inside a cancelled task group.
            await anyio.sleep(0)
            source_closed.set()

    source = upstream()
    first = await anext(source)

    async def body():
        try:
            yield first
            async for delta in source:
                yield delta
        finally:
            await anyio.sleep(0)
            await source.aclose()
            body_closed.set()

    async def blocked_send(message: dict) -> None:
        if message["type"] == "http.response.body":
            assert message["body"] == b"first delta"
            delta_sent.set()
            await anyio.sleep_forever()

    response = OwnedStreamingResponse(body(), source=source, media_type="text/event-stream")
    with anyio.fail_after(2):
        async with anyio.create_task_group() as group:
            group.start_soon(response, http_scope(), unexpected_receive, blocked_send)
            await delta_sent.wait()
            group.cancel_scope.cancel()

    assert body_closed.is_set()
    assert source_closed.is_set()
