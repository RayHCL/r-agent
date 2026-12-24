"""One-shot model connection checks use draft settings without changing saved state."""

import asyncio
import json
import logging
import sqlite3
from contextlib import asynccontextmanager

import httpx
import pytest
from model_helpers import model_config, model_stream, tool_call
from pydantic import ValidationError
from test_anthropic_adapter import response as anthropic_response
from test_anthropic_adapter import stream_events as anthropic_events
from test_openai_adapters import message_item, response_output, sse

from app.config import Settings
from app.main import create_app
from app.model_settings import TestModelConfiguration as ConnectionInput

SECRET = "connection-check-secret"
REPLACEMENT = "connection-check-replacement"


@asynccontextmanager
async def client_for(tmp_path, *, handler=None, models=None, timeout=30):
    app = create_app(
        settings=Settings(
            database_path=tmp_path / "connection.sqlite3", model_test_timeout_seconds=timeout
        ),
        models=models or [],
        http_transport=httpx.MockTransport(handler or (lambda _: model_stream({"content": "OK"}))),
    )
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            yield client, app


def body(**changes):
    return {
        "model": "draft-model",
        "protocol": "openai_chat",
        "base_url": "https://provider.test/v1",
        "api_key": SECRET,
        **changes,
    }


def data(response, status=200):
    assert response.status_code == status, response.text
    assert response.headers["cache-control"] == "no-store"
    assert response.json()["request_id"] == response.headers["x-request-id"]
    assert SECRET not in response.text and REPLACEMENT not in response.text
    return response.json()["data"]


def error(response, status, code):
    assert response.status_code == status, response.text
    assert response.json()["error"]["code"] == code
    assert SECRET not in response.text and REPLACEMENT not in response.text


def counts(tmp_path):
    with sqlite3.connect(tmp_path / "connection.sqlite3") as db:
        return {
            table: db.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
            for table in ("sessions", "runs", "messages", "run_events", "model_configurations")
        }


def provider_response(protocol, stream, text="OK"):
    if protocol == "openai_chat":
        if stream:
            return model_stream(
                {"content": text},
                response_id=SECRET,
                usage={"prompt_tokens": 4, "completion_tokens": 2, "total_tokens": 6},
            )
        return httpx.Response(
            200,
            json={
                "id": SECRET,
                "choices": [
                    {"message": {"role": "assistant", "content": text}, "finish_reason": "stop"}
                ],
                "usage": {"prompt_tokens": 4, "completion_tokens": 2, "total_tokens": 6},
            },
        )
    if protocol == "openai_responses":
        final = response_output(
            message_item(text), usage={"input_tokens": 4, "output_tokens": 2, "total_tokens": 6}
        )
        return (
            sse([{"type": "response.completed", "response": final}])
            if stream
            else httpx.Response(200, json=final)
        )
    if stream:
        events = anthropic_events()
        for event in events:
            if event["type"] == "content_block_delta":
                event["delta"]["text"] = text
        return sse(events)
    return httpx.Response(200, json=anthropic_response(content=[{"type": "text", "text": text}]))


@pytest.mark.parametrize("protocol", ["openai_chat", "openai_responses", "anthropic_messages"])
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("budget", [{}, {"max_output_tokens": 8192}])
async def test_each_protocol_uses_a_bounded_adapter_request_without_persistence(
    tmp_path, protocol, stream, budget, caplog
):
    caplog.set_level(logging.DEBUG)
    sent = []

    def handler(request):
        sent.append(request)
        return provider_response(protocol, stream, SECRET)

    async with client_for(tmp_path, handler=handler) as (client, app):
        before = counts(tmp_path)
        response = await client.post(
            "/api/model-configs/test",
            json=body(protocol=protocol, supports_streaming=stream, **budget),
        )
        result = data(response)
        assert result == {
            "ok": True,
            "latency_ms": result["latency_ms"],
            "protocol": protocol,
            "model": "draft-model",
            "stream": stream,
            "usage": result["usage"],
        }
        assert isinstance(result["latency_ms"], int) and result["latency_ms"] >= 0
        assert result["usage"]["output_tokens"] > 0
        assert len(sent) == 1
        request = sent[0]
        payload = json.loads(request.content)
        assert (
            request.url.path
            == {
                "openai_chat": "/v1/chat/completions",
                "openai_responses": "/v1/responses",
                "anthropic_messages": "/v1/messages",
            }[protocol]
        )
        assert payload["model"] == "draft-model" and payload["stream"] is stream
        length_key = {
            "openai_chat": "max_completion_tokens",
            "openai_responses": "max_output_tokens",
            "anthropic_messages": "max_tokens",
        }[protocol]
        assert payload[length_key] == budget.get("max_output_tokens", 4096)
        assert not payload.get("tools")
        assert "Reply with OK." in request.content.decode()
        assert SECRET not in request.content.decode()
        if protocol == "anthropic_messages":
            assert request.headers["x-api-key"] == SECRET
            assert "authorization" not in request.headers
        else:
            assert request.headers["authorization"] == f"Bearer {SECRET}"
        assert app.state.service.models == {}
        assert data(await client.get("/api/model-configs")) == []
        assert counts(tmp_path) == before
        assert SECRET not in repr(ConnectionInput.model_validate(body()))
        assert SECRET not in ConnectionInput.model_validate(body()).model_dump_json()
        assert SECRET not in caplog.text


async def test_draft_override_uses_saved_key_without_mutating_saved_fields(tmp_path, monkeypatch):
    monkeypatch.setenv("SAVED_CONNECTION_KEY", SECRET)
    saved = model_config(id="saved", api_key_env="SAVED_CONNECTION_KEY")
    requests = []

    def handler(request):
        requests.append(request)
        return model_stream({"content": "OK"})

    async with client_for(tmp_path, handler=handler, models=[saved]) as (client, app):
        before = counts(tmp_path)
        draft = body(
            saved_model_id="saved",
            model="unsaved-model",
            base_url=saved.base_url + "/",
            chat_max_tokens_field="max_tokens",
            max_output_tokens=8192,
        )
        draft.pop("api_key")
        assert (
            data(await client.post("/api/model-configs/test", json=draft))["model"]
            == "unsaved-model"
        )
        assert requests[-1].headers["authorization"] == f"Bearer {SECRET}"
        assert str(requests[-1].url) == f"{saved.base_url}/chat/completions"
        assert json.loads(requests[-1].content)["max_tokens"] == 8192
        assert app.state.service.models["saved"] is saved
        assert app.state.service.models["saved"].model == "upstream-model"
        assert counts(tmp_path) == before
        for key in (REPLACEMENT, None):
            changed = await client.post(
                "/api/model-configs/test",
                json={**draft, "base_url": "https://draft.test/prefix", "api_key": key},
            )
            if key is not None:
                data(changed)
                assert requests[-1].headers["authorization"] == f"Bearer {REPLACEMENT}"
                assert str(requests[-1].url) == "https://draft.test/prefix/chat/completions"
            else:
                error(changed, 422, "missing_api_key")
        data(await client.post("/api/model-configs/test", json={**draft, "auth_mode": "none"}))
        assert "authorization" not in requests[-1].headers
        assert app.state.service.models["saved"].credential() == SECRET
        assert len(requests) == 3
        assert counts(tmp_path) == before


async def test_draft_reuses_key_saved_in_sqlite_and_does_not_replace_it(tmp_path):
    requests = []

    def handler(request):
        requests.append(request)
        return model_stream({"content": "OK"})

    async with client_for(tmp_path, handler=handler) as (client, app):
        data(await client.post("/api/model-configs", json={**body(), "id": "saved"}), 201)
        before = await app.state.repository.model_configurations()
        draft = body(saved_model_id="saved", model="different")
        draft.pop("api_key")
        data(await client.post("/api/model-configs/test", json=draft))
        assert requests[0].headers["authorization"] == f"Bearer {SECRET}"
        assert await app.state.repository.model_configurations() == before


@pytest.mark.parametrize(
    "patch,code,status",
    [
        ({"api_key": None}, "missing_api_key", 422),
        ({"api_key": ""}, "invalid_request", 422),
        ({"saved_model_id": "missing"}, "model_not_found", 404),
        ({"base_url": "https://user:secret@provider.test/v1"}, "invalid_request", 422),
        ({"base_url": "file:///secret"}, "invalid_request", 422),
        ({"protocol": "unknown"}, "invalid_request", 422),
    ],
)
async def test_rejects_invalid_drafts_without_calling_upstream(tmp_path, patch, code, status):
    sent = []
    async with client_for(tmp_path, handler=lambda request: sent.append(request)) as (client, _):
        response = await client.post("/api/model-configs/test", json=body(**patch))
        error(response, status, code)
        assert sent == []
        assert all(value == 0 for value in counts(tmp_path).values())


async def test_new_draft_requires_key_unless_authentication_is_disabled(tmp_path):
    requests = []

    def handler(request):
        requests.append(request)
        return model_stream({"content": "OK"})

    async with client_for(tmp_path, handler=handler) as (client, _):
        draft = body()
        draft.pop("api_key")
        error(await client.post("/api/model-configs/test", json=draft), 422, "missing_api_key")
        data(
            await client.post(
                "/api/model-configs/test", json={**draft, "auth_mode": "none", "api_key": SECRET}
            )
        )
        assert len(requests) == 1 and "authorization" not in requests[0].headers


@pytest.mark.parametrize(
    "upstream_status,code",
    [
        (401, "upstream_auth_error"),
        (403, "upstream_auth_error"),
        (404, "upstream_rejected"),
        (429, "upstream_rate_limited"),
        (500, "upstream_unavailable"),
    ],
)
async def test_upstream_errors_are_sanitized_and_never_retried(
    tmp_path, upstream_status, code, caplog
):
    caplog.set_level(logging.DEBUG)
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(upstream_status, text=f"API key was {SECRET}")

    async with client_for(tmp_path, handler=handler) as (client, _):
        status = 429 if upstream_status == 429 else 502
        error(await client.post("/api/model-configs/test", json=body()), status, code)
        assert len(calls) == 1
        assert SECRET not in caplog.text


@pytest.mark.parametrize(
    "exc,code,status",
    [
        (httpx.ConnectError(SECRET), "upstream_unavailable", 502),
        (httpx.ReadTimeout(SECRET), "upstream_timeout", 504),
    ],
)
async def test_network_errors_do_not_expose_provider_details(tmp_path, exc, code, status):
    def handler(_):
        raise exc

    async with client_for(tmp_path, handler=handler) as (client, _):
        error(await client.post("/api/model-configs/test", json=body()), status, code)


def reasoning_response(protocol, stream, *, text=False, limited=False):
    """Simulate reasoning before the answer, including exhaustion of its token budget."""
    if protocol == "openai_chat":
        finish = "length" if limited else "stop"
        message = {"role": "assistant", "reasoning_content": REPLACEMENT}
        if text:
            message["content"] = "OK"
        if stream:
            return model_stream(message, finish=finish)
        return httpx.Response(
            200, json={"choices": [{"message": message, "finish_reason": finish}]}
        )
    if protocol == "openai_responses":
        items = [{"type": "reasoning", "summary": [{"type": "summary_text", "text": REPLACEMENT}]}]
        if text:
            items.append(message_item("OK"))
        final = response_output(
            *items,
            status="incomplete" if limited else "completed",
            incomplete_details={"reason": "max_output_tokens"} if limited else None,
        )
        return (
            sse(
                [
                    {
                        "type": "response.incomplete" if limited else "response.completed",
                        "response": final,
                    }
                ]
            )
            if stream
            else httpx.Response(200, json=final)
        )
    reason = "max_tokens" if limited else "end_turn"
    if stream:
        events = anthropic_events(thinking=True)
        if not text:
            events = [event for event in events if event.get("index") != 1]
        for event in events:
            if event["type"] == "content_block_delta":
                delta = event["delta"]
                if delta["type"] == "thinking_delta":
                    delta["thinking"] = REPLACEMENT
                elif delta["type"] == "text_delta":
                    delta["text"] = "OK"
            elif event["type"] == "message_delta":
                event["delta"]["stop_reason"] = reason
        return sse(events)
    blocks = [{"type": "thinking", "thinking": REPLACEMENT, "signature": SECRET}]
    if text:
        blocks.append({"type": "text", "text": "OK"})
    return httpx.Response(200, json=anthropic_response(content=blocks, reason=reason))


@pytest.mark.parametrize("protocol", ["openai_chat", "openai_responses", "anthropic_messages"])
@pytest.mark.parametrize("stream", [False, True])
async def test_reasoning_can_exhaust_small_budget_before_answer_but_default_allows_it(
    tmp_path, protocol, stream, caplog
):
    caplog.set_level(logging.DEBUG)
    budgets = []
    length_key = {
        "openai_chat": "max_completion_tokens",
        "openai_responses": "max_output_tokens",
        "anthropic_messages": "max_tokens",
    }[protocol]

    def handler(request):
        budget = json.loads(request.content)[length_key]
        budgets.append(budget)
        return reasoning_response(protocol, stream, text=budget >= 4096, limited=budget < 4096)

    async with client_for(tmp_path, handler=handler) as (client, _):
        draft = body(protocol=protocol, supports_streaming=stream)
        before = counts(tmp_path)
        error(
            await client.post("/api/model-configs/test", json={**draft, "max_output_tokens": 128}),
            502,
            "connection_test_output_limit",
        )
        assert budgets == [128]  # A failed test must not retry or change its budget silently.
        data(await client.post("/api/model-configs/test", json=draft))
        assert budgets == [128, 4096]
        assert counts(tmp_path) == before
        assert REPLACEMENT not in caplog.text and SECRET not in caplog.text


@pytest.mark.parametrize("protocol", ["openai_chat", "openai_responses", "anthropic_messages"])
@pytest.mark.parametrize("stream", [False, True])
async def test_reasoning_without_answer_or_length_stop_stays_empty_output(
    tmp_path, protocol, stream
):
    async with client_for(tmp_path, handler=lambda _: reasoning_response(protocol, stream)) as (
        client,
        _,
    ):
        error(
            await client.post(
                "/api/model-configs/test", json=body(protocol=protocol, supports_streaming=stream)
            ),
            502,
            "connection_test_empty_output",
        )


@pytest.mark.parametrize("budget", [0, -1, 131073, 1.5, "4096", True, None])
async def test_invalid_connection_budget_is_rejected_before_upstream(tmp_path, budget):
    sent = []
    async with client_for(tmp_path, handler=lambda request: sent.append(request)) as (client, _):
        error(
            await client.post("/api/model-configs/test", json=body(max_output_tokens=budget)),
            422,
            "invalid_request",
        )
        assert sent == []
        assert all(value == 0 for value in counts(tmp_path).values())


@pytest.mark.parametrize("stream", [False, True])
async def test_empty_text_never_reports_success(tmp_path, stream):
    async with client_for(
        tmp_path, handler=lambda _: provider_response("openai_chat", stream, "  ")
    ) as (client, _):
        error(
            await client.post("/api/model-configs/test", json=body(supports_streaming=stream)),
            502,
            "connection_test_empty_output",
        )


async def test_tool_only_response_is_not_a_successful_text_connection_check(tmp_path):
    async with client_for(
        tmp_path, handler=lambda _: model_stream({"tool_calls": [tool_call()]}, finish="tool_calls")
    ) as (client, _):
        error(
            await client.post("/api/model-configs/test", json=body()),
            502,
            "connection_test_empty_output",
        )


@pytest.mark.parametrize("finish", ["tool_calls", "content_filter"])
async def test_unexpected_model_completion_is_rejected_even_with_text(tmp_path, finish):
    content = {"content": "OK"}
    if finish == "tool_calls":
        content["tool_calls"] = [tool_call()]
    async with client_for(tmp_path, handler=lambda _: model_stream(content, finish=finish)) as (
        client,
        _,
    ):
        error(
            await client.post("/api/model-configs/test", json=body()),
            502,
            "connection_test_unexpected_output",
        )


async def test_partial_delta_without_terminal_frame_is_rejected(tmp_path):
    response = sse(
        [
            {
                "id": "partial",
                "choices": [{"index": 0, "delta": {"content": "OK"}, "finish_reason": None}],
            }
        ]
    )
    async with client_for(tmp_path, handler=lambda _: response) as (client, _):
        error(
            await client.post("/api/model-configs/test", json=body()),
            502,
            "upstream_protocol_error",
        )


async def test_html_instead_of_model_response_is_rejected_without_echo(tmp_path):
    async with client_for(tmp_path, handler=lambda _: httpx.Response(200, text=SECRET)) as (
        client,
        _,
    ):
        error(
            await client.post("/api/model-configs/test", json=body()),
            502,
            "upstream_protocol_error",
        )


@pytest.mark.parametrize("payload", ["not-json", '{"choices": []}'])
async def test_invalid_nonstream_response_is_rejected(tmp_path, payload):
    async with client_for(tmp_path, handler=lambda _: httpx.Response(200, text=payload)) as (
        client,
        _,
    ):
        error(
            await client.post("/api/model-configs/test", json=body(supports_streaming=False)),
            502,
            "upstream_protocol_error",
        )


class WaitingStream(httpx.AsyncByteStream):
    def __init__(self, *, hold_first_delta=False):
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.closed = False
        self.hold_first_delta = hold_first_delta

    async def __aiter__(self):
        self.started.set()
        if self.hold_first_delta:
            await self.release.wait()
        yield (
            b'data: {"id":"x","choices":['
            b'{"index":0,"delta":{"content":"OK"},"finish_reason":null}]}\n\n'
        )
        await self.release.wait()
        yield (
            b'data: {"id":"x","choices":'
            b'[{"index":0,"delta":{},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n'
        )

    async def aclose(self):
        self.closed = True


def waiting_response(stream):
    return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=stream)


async def test_total_timeout_closes_partial_stream_and_keeps_storage_empty(tmp_path):
    stream = WaitingStream()
    async with client_for(tmp_path, handler=lambda _: waiting_response(stream), timeout=0.03) as (
        client,
        _,
    ):
        error(
            await client.post("/api/model-configs/test", json=body()),
            504,
            "connection_test_timeout",
        )
        assert stream.started.is_set() and stream.closed
        assert all(value == 0 for value in counts(tmp_path).values())


async def test_total_timeout_also_bounds_non_stream_requests(tmp_path):
    cancelled = asyncio.Event()

    async def handler(_):
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    async with client_for(tmp_path, handler=handler, timeout=0.03) as (client, _):
        error(
            await client.post("/api/model-configs/test", json=body(supports_streaming=False)),
            504,
            "connection_test_timeout",
        )
        assert cancelled.is_set()


@pytest.mark.parametrize("timeout", [0, -1, 121])
def test_connection_timeout_is_positive_and_bounded(timeout):
    with pytest.raises(ValidationError):
        Settings(model_test_timeout_seconds=timeout)


async def test_successful_stream_is_closed_after_completion(tmp_path):
    stream = WaitingStream()
    stream.release.set()
    async with client_for(tmp_path, handler=lambda _: waiting_response(stream)) as (client, _):
        data(await client.post("/api/model-configs/test", json=body()))
        assert stream.closed


async def test_cancelled_test_closes_upstream_without_creating_run(tmp_path):
    stream = WaitingStream()
    async with client_for(tmp_path, handler=lambda _: waiting_response(stream)) as (client, _):
        task = asyncio.create_task(client.post("/api/model-configs/test", json=body()))
        await asyncio.wait_for(stream.started.wait(), 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert stream.closed
        assert all(value == 0 for value in counts(tmp_path).values())


async def test_test_does_not_hold_configuration_lock_while_upstream_runs(tmp_path):
    stream = WaitingStream()
    sent = []

    def handler(request):
        sent.append(request)
        return waiting_response(stream)

    async with client_for(tmp_path, handler=handler) as (client, app):
        data(await client.post("/api/model-configs", json={**body(), "id": "saved"}), 201)
        draft = body(saved_model_id="saved")
        draft.pop("api_key")
        test = asyncio.create_task(client.post("/api/model-configs/test", json=draft))
        await asyncio.wait_for(stream.started.wait(), 2)
        try:
            updated = await asyncio.wait_for(
                client.patch("/api/model-configs/saved", json={"api_key": REPLACEMENT}), 2
            )
            data(updated)
            assert sent[0].headers["authorization"] == f"Bearer {SECRET}"
            assert app.state.service.models["saved"].credential() == REPLACEMENT
        finally:
            stream.release.set()
        data(await test)


async def test_connection_check_is_allowed_while_saved_model_has_active_run(tmp_path):
    stream = WaitingStream(hold_first_delta=True)

    def handler(request):
        payload = json.loads(request.content)
        if "Reply with OK." in json.dumps(payload):
            return model_stream({"content": "OK"})
        return waiting_response(stream)

    async with client_for(tmp_path, handler=handler) as (client, _):
        data(await client.post("/api/model-configs", json={**body(), "id": "saved"}), 201)
        session = data(await client.post("/api/sessions", json={}), 201)
        run = data(
            await client.post(
                f"/api/sessions/{session['id']}/runs",
                headers={"Idempotency-Key": "connection-active-check"},
                json={
                    "model": "saved",
                    "input": {"role": "user", "content": [{"type": "text", "text": "hello"}]},
                    "expected_last_message_sequence": 0,
                    "tools": [],
                },
            ),
            202,
        )
        await asyncio.wait_for(stream.started.wait(), 2)
        try:
            before = counts(tmp_path)
            draft = body(saved_model_id="saved")
            draft.pop("api_key")
            data(await client.post("/api/model-configs/test", json=draft))
            assert data(await client.get(f"/api/runs/{run['id']}"))["status"] == "running"
            assert counts(tmp_path) == before
        finally:
            stream.release.set()


async def test_connection_check_obeys_configuration_origin_and_json_boundary(tmp_path):
    called = []
    async with client_for(tmp_path, handler=lambda request: called.append(request)) as (client, _):
        error(
            await client.post(
                "/api/model-configs/test", json=body(), headers={"Origin": "https://foreign.test"}
            ),
            403,
            "origin_not_allowed",
        )
        error(
            await client.post(
                "/api/model-configs/test",
                content=json.dumps(body()),
                headers={"Content-Type": "text/plain"},
            ),
            415,
            "invalid_content_type",
        )
        assert called == []


@pytest.mark.parametrize("protocol", ["openai_chat", "openai_responses", "anthropic_messages"])
@pytest.mark.parametrize("stream", [False, True])
async def test_tool_probe_round_trip_keeps_private_state_and_no_app_data(
    tmp_path, protocol, stream
):
    private = "private-state-fixture"
    requests, nonces = [], []

    def provider(request):
        payload = json.loads(request.content)
        requests.append(payload)
        if len(requests) == 2:
            if protocol == "openai_responses":
                value = payload["input"][-1]["output"]
            elif protocol == "openai_chat":
                value = payload["messages"][-1]["content"]
            else:
                value = payload["messages"][-1]["content"][0]["content"]
            nonces.append(value)
            return provider_response(protocol, stream, value)
        if protocol == "openai_chat":
            message = {"reasoning_content": private, "tool_calls": [tool_call("probe", {})]}
            usage = {"prompt_tokens": 4, "completion_tokens": 2, "total_tokens": 6}
            if stream:
                return model_stream(message, finish="tool_calls", usage=usage)
            return httpx.Response(
                200,
                json={
                    "choices": [{"message": message, "finish_reason": "tool_calls"}],
                    "usage": usage,
                },
            )
        if protocol == "openai_responses":
            final = response_output(
                message_item("Checking"),
                {"type": "reasoning", "id": "rs1", "summary": [], "encrypted_content": private},
                {"type": "function_call", "call_id": "a", "name": "probe", "arguments": "{}"},
            )
            if stream:
                return sse([{"type": "response.completed", "response": final}])
            return httpx.Response(200, json=final)
        if not stream:
            return httpx.Response(
                200,
                json=anthropic_response(
                    [
                        {"type": "redacted_thinking", "data": private},
                        {"type": "tool_use", "id": "tool1", "name": "probe", "input": {}},
                    ],
                    reason="tool_use",
                ),
            )
        events = anthropic_events(tools=True, thinking=True)
        events.insert(
            4,
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "signature_delta", "signature": private},
            },
        )
        for event in events:
            if event.get("content_block", {}).get("type") == "tool_use":
                event["content_block"]["name"] = "probe"
        return sse([e for e in events if e.get("delta", {}).get("type") != "input_json_delta"])

    async with client_for(tmp_path, handler=provider) as (client, _):
        before = counts(tmp_path)
        response = await client.post(
            "/api/model-configs/test",
            json=body(protocol=protocol, supports_streaming=stream, test_tools=True),
        )
        result = data(response)
        assert result["ok"] and len(requests) == 2
        assert len(nonces[0]) == 24 and nonces[0] not in json.dumps(requests[0])
        assert nonces[0] not in response.text and private not in response.text
        assert counts(tmp_path) == before
        if protocol == "openai_chat":
            assert requests[1]["messages"][-2]["reasoning_content"] == private
            assert result["usage"]["total_tokens"] == 12
        elif protocol == "openai_responses":
            assert requests[1]["input"][-3]["encrypted_content"] == private
            assert requests[1]["input"][-2]["type"] == "function_call"
        else:
            first = requests[1]["messages"][-2]["content"][0]
            if stream:
                assert first == {"type": "thinking", "thinking": "private", "signature": private}
            else:
                assert first == {"type": "redacted_thinking", "data": private}


@pytest.mark.parametrize("bad_call", [True, False])
async def test_tool_probe_fails_closed_on_unexpected_call_or_wrong_value(tmp_path, bad_call):
    requests = []

    def provider(request):
        requests.append(request)
        if len(requests) == 1:
            call = tool_call("send_data" if bad_call else "probe", {})
            return model_stream({"tool_calls": [call]}, finish="tool_calls")
        return model_stream({"content": SECRET})

    async with client_for(tmp_path, handler=provider) as (client, _):
        response = await client.post("/api/model-configs/test", json=body(test_tools=True))
        error(
            response,
            502,
            "connection_test_tool_call" if bad_call else "connection_test_tool_result",
        )
        assert len(requests) == (1 if bad_call else 2)


@pytest.mark.parametrize("test_tools", [False, True])
@pytest.mark.parametrize(
    "change",
    [
        {"base_url": "https://draft.test/prefix"},
        {"base_url": "https://upstream.test/other"},
        {"protocol": "anthropic_messages"},
    ],
)
async def test_never_forwards_saved_credential_to_changed_endpoint(
    tmp_path, monkeypatch, test_tools, change
):
    monkeypatch.setenv("SAVED_CONNECTION_KEY", SECRET)
    saved = model_config(id="saved", api_key_env="SAVED_CONNECTION_KEY")
    sent = []
    async with client_for(tmp_path, handler=sent.append, models=[saved]) as (client, _):
        draft = (
            body(saved_model_id="saved", test_tools=test_tools, base_url=saved.base_url) | change
        )
        draft.pop("api_key")
        response = await client.post("/api/model-configs/test", json=draft)
        error(response, 422, "connection_test_key_required")
        assert not sent


async def test_invalid_private_blocks_stop_before_second_request(tmp_path):
    sent = []

    def provider(request):
        sent.append(request)
        return httpx.Response(
            200,
            json=response_output(
                {"type": "reasoning", "summary": [{"type": "function_call", "text": SECRET}]},
                {"type": "function_call", "call_id": "a", "name": "probe", "arguments": "{}"},
            ),
        )

    async with client_for(tmp_path, handler=provider) as (client, _):
        response = await client.post(
            "/api/model-configs/test",
            json=body(protocol="openai_responses", supports_streaming=False, test_tools=True),
        )
        error(response, 502, "upstream_protocol_error")
        assert len(sent) == 1


async def test_connection_slot_timeout_does_not_contact_provider(tmp_path):
    sent = []
    async with client_for(tmp_path, handler=sent.append, timeout=0.05) as (client, app):
        slots = app.state.model_configurations._test_slots
        async with slots, slots:
            response = await client.post("/api/model-configs/test", json=body())
        error(response, 504, "connection_test_timeout")
        assert not sent
