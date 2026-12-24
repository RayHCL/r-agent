import json

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import ModelConfig, Settings
from app.main import create_app


def config(**overrides):
    return ModelConfig(
        **{
            "id": "test",
            "model": "upstream-model",
            "protocol": "openai_chat",
            "base_url": "https://upstream.test/v1",
            **overrides,
        }
    )


def body(**overrides):
    return {
        "model": "test",
        "messages": [{"role": "user", "content": [{"type": "text", "text": "你好"}]}],
        **overrides,
    }


def completion():
    return {
        "id": "chat_1",
        "choices": [
            {"message": {"role": "assistant", "content": "你好！"}, "finish_reason": "stop"}
        ],
        "usage": {"prompt_tokens": 2, "completion_tokens": 3, "total_tokens": 5},
    }


def chunk(delta, finish_reason=None):
    return {
        "id": "chat_1",
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
    }


def sse(*events):
    return "".join(f"data: {json.dumps(event, ensure_ascii=False)}\n\n" for event in events)


def app_client(handler, model=None):
    return TestClient(
        create_app(
            models=[model or config()],
            http_transport=httpx.MockTransport(handler),
            settings=Settings(database_path=":memory:"),
        )
    )


def events(response):
    values = [
        json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")
    ]
    assert all("contract_version" not in value for value in values)
    return values


def test_complete_routes_alias_and_exposes_no_provider_configuration():
    def handler(request):
        sent = json.loads(request.content)
        assert request.url == "https://upstream.test/v1/chat/completions"
        assert sent["model"] == "upstream-model"
        assert sent["messages"][0]["content"] == "你好"
        return httpx.Response(200, json=completion())

    with app_client(handler) as client:
        response = client.post("/api/chat", json=body())
        assert response.status_code == 200
        data = response.json()
        assert "contract_version" not in data
        assert data["request_id"] == response.headers["x-request-id"]
        assert data["model"] == "test"
        assert data["output"]["message"]["content"][0]["text"] == "你好！"
        models = client.get("/api/models").json()
        assert "contract_version" not in models
        assert models["data"][0]["available"] is True
        assert "base_url" not in str(models)
        assert "api_key_env" not in str(models)


def test_stream_emits_sequenced_envelopes_and_authoritative_completion():
    stream = sse(chunk({"content": "你"}), chunk({"content": "好"}), chunk({}, "stop"))
    with app_client(
        lambda _: httpx.Response(
            200, text=stream + "data: [DONE]\n\n", headers={"content-type": "text/event-stream"}
        )
    ) as client:
        response = client.post("/api/chat", json=body(stream=True))
        payloads = events(response)
        assert response.status_code == 200
        assert [event["sequence"] for event in payloads] == list(range(len(payloads)))
        assert {event["request_id"] for event in payloads} == {response.headers["x-request-id"]}
        assert payloads[0]["event"]["type"] == "response.started"
        assert payloads[-1]["event"]["type"] == "response.completed"
        assert payloads[-1]["event"]["output"]["message"]["content"][0]["text"] == "你好"


def test_midstream_failure_is_terminal_error_not_success():
    stream = sse(chunk({"content": "partial"}), {"error": {"message": "SECRET"}})
    with app_client(
        lambda _: httpx.Response(200, text=stream, headers={"content-type": "text/event-stream"})
    ) as client:
        response = client.post("/api/chat", json=body(stream=True))
        types = [payload["event"]["type"] for payload in events(response)]
        assert types == ["response.started", "text.delta", "response.error"]
        assert "SECRET" not in response.text


def test_truncated_stream_is_terminal_error():
    stream = sse(chunk({"content": "partial"}))
    with app_client(
        lambda _: httpx.Response(200, text=stream, headers={"content-type": "text/event-stream"})
    ) as client:
        payloads = events(client.post("/api/chat", json=body(stream=True)))
        assert payloads[-1]["event"]["type"] == "response.error"
        assert payloads[-1]["event"]["error"]["code"] == "upstream_protocol_error"


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("status,expected", [(401, 502), (429, 429), (503, 502), (400, 502)])
def test_upstream_http_failure_before_headers_is_json(status, expected, stream):
    with app_client(lambda _: httpx.Response(status, text="SECRET PROVIDER ERROR")) as client:
        response = client.post("/api/chat", json=body(stream=stream))
        assert response.status_code == expected
        assert response.headers["content-type"] == "application/json"
        assert "SECRET" not in response.text
        assert response.json()["error"]["retryable"] == (status in {429, 503})


@pytest.mark.parametrize("payload", [{}, {"choices": []}, {"choices": [{}]}, ["bad"]])
def test_malformed_upstream_response_is_sanitized_502(payload):
    with app_client(lambda _: httpx.Response(200, json=payload)) as client:
        response = client.post("/api/chat", json=body())
        assert response.status_code == 502
        assert response.json()["error"]["code"] == "upstream_protocol_error"


def test_validation_and_unknown_model_do_not_call_upstream():
    def handler(_):
        pytest.fail("Invalid requests must not reach upstream")

    with app_client(handler) as client:
        invalid = client.post("/api/chat", json=body(api_key="SECRET"))
        assert invalid.status_code == 422
        assert invalid.json()["error"]["code"] == "invalid_request"
        assert "SECRET" not in invalid.text
        assert client.post("/api/chat", json=body(model="missing")).status_code == 404
        unsupported = client.post("/api/chat", json=body(options={"temperature": 0.5}))
        assert unsupported.status_code == 422
        assert unsupported.json()["error"]["code"] == "unsupported_option"


def test_missing_credentials_and_capabilities(monkeypatch):
    monkeypatch.delenv("R_AGENT_TEST_KEY", raising=False)
    with app_client(
        lambda _: pytest.fail("Must not call unavailable model"),
        config(api_key_env="R_AGENT_TEST_KEY"),
    ) as client:
        assert client.get("/api/models").json()["data"][0]["available"] is False
        assert client.post("/api/chat", json=body()).status_code == 503


def test_timeout_is_sanitized():
    def handler(request):
        raise httpx.ReadTimeout("SECRET", request=request)

    with app_client(handler) as client:
        response = client.post("/api/chat", json=body())
        assert response.status_code == 504
        assert response.json()["error"]["retryable"] is True
        assert "SECRET" not in response.text


def test_health_cors_and_openapi():
    with app_client(lambda _: httpx.Response(200, json=completion())) as client:
        assert client.get("/health").json() == {"status": "ok"}
        preflight = client.options(
            "/api/chat",
            headers={
                "origin": "http://localhost:5173",
                "access-control-request-method": "POST",
                "access-control-request-headers": "content-type",
            },
        )
        assert preflight.headers["access-control-allow-origin"] == "http://localhost:5173"
        schema = client.get("/openapi.json").json()
        content = schema["paths"]["/api/chat"]["post"]["responses"]["200"]["content"]
        assert set(content) == {"application/json", "text/event-stream"}
        assert "StreamEvent" in schema["components"]["schemas"]
        assert schema["components"]["schemas"]["StreamEvent"]["properties"]["event"][
            "discriminator"
        ]

        def check_refs(value):
            if isinstance(value, dict):
                if "$ref" in value:
                    assert value["$ref"].split("/")[-1] in schema["components"]["schemas"]
                for child in value.values():
                    check_refs(child)
            elif isinstance(value, list):
                for child in value:
                    check_refs(child)

        check_refs(schema)
