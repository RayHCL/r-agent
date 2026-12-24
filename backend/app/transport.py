"""Shared async HTTP transport and bounded SSE framing."""

import asyncio
import json
from collections.abc import AsyncIterator

import httpx

from app.config import ModelConfig
from app.errors import GatewayError


def protocol_error() -> GatewayError:
    return GatewayError("upstream_protocol_error", "The model returned an invalid response.")


class HTTPTransport:
    def __init__(
        self,
        client: httpx.AsyncClient,
        max_frame_bytes: int = 1048576,
        *,
        max_response_bytes: int = 32 * 1024 * 1024,
        max_events: int = 200_000,
        step_timeout_seconds: float = 600,
    ) -> None:
        self.client = client
        self.max_frame_bytes = max_frame_bytes
        self.max_response_bytes = max_response_bytes
        self.max_events = max_events
        self.step_timeout_seconds = step_timeout_seconds

    async def _open(self, config, path, payload, deadline, *, stream=False):
        headers = self.headers(config)
        if stream:
            headers["accept"] = "text/event-stream"
        request = self.client.build_request(
            "POST", config.base_url + path, headers=headers, json=payload
        )
        async with asyncio.timeout_at(deadline):
            return await self.client.send(request, stream=True, follow_redirects=False)

    def _check_deadline(self, deadline: float) -> None:
        if asyncio.get_running_loop().time() >= deadline:
            raise TimeoutError

    async def _chunks(self, response, deadline):
        total = 0
        source = response.aiter_bytes().__aiter__()
        while True:
            # No timeout scope survives a yield: it must never cancel the caller
            # while the caller is persisting a delta or closing this generator.
            self._check_deadline(deadline)
            try:
                async with asyncio.timeout_at(deadline):
                    chunk = await anext(source)
            except StopAsyncIteration:
                return
            total += len(chunk)
            if total > self.max_response_bytes:
                raise GatewayError(
                    "upstream_response_too_large", "The model response exceeds the size limit.", 502
                )
            yield chunk

    def headers(self, config: ModelConfig) -> dict[str, str]:
        headers = {"content-type": "application/json"}
        key = config.credential()
        if not config.is_available():
            raise GatewayError("model_unavailable", "This model is not configured.", 503)
        if config.protocol == "anthropic_messages":
            headers["anthropic-version"] = "2023-06-01"
            if key:
                headers["x-api-key"] = key
        elif key:
            headers["authorization"] = f"Bearer {key}"
        return headers

    @staticmethod
    def check_status(response: httpx.Response) -> None:
        if 200 <= response.status_code < 300:
            return
        if response.status_code == 429:
            raise GatewayError(
                "upstream_rate_limited", "The model rate limit was reached.", 429, True
            )
        if response.status_code in {401, 403}:
            raise GatewayError("upstream_auth_error", "The model credentials were rejected.", 502)
        if response.status_code >= 500:
            raise GatewayError(
                "upstream_unavailable", "The model service is unavailable.", 502, True
            )
        raise GatewayError("upstream_rejected", "The model rejected this request.", 502)

    @staticmethod
    def check_payload(data: object) -> dict:
        if not isinstance(data, dict):
            raise protocol_error()
        if data.get("error") or data.get("type") == "error":
            raise GatewayError("upstream_error", "The model reported an error.", 502)
        return data

    async def post(self, config: ModelConfig, path: str, payload: dict) -> dict:
        response = None
        try:
            deadline = asyncio.get_running_loop().time() + self.step_timeout_seconds
            response = await self._open(config, path, payload, deadline)
            self.check_status(response)
            data = bytearray()
            async for chunk in self._chunks(response, deadline):
                data.extend(chunk)
            return self.check_payload(json.loads(data))
        except (httpx.TimeoutException, TimeoutError) as exc:
            raise GatewayError(
                "upstream_timeout", "The model request timed out.", 504, True
            ) from exc
        except httpx.RequestError as exc:
            raise GatewayError(
                "upstream_unavailable", "Cannot connect to the model service.", 502, True
            ) from exc
        except (ValueError, RecursionError) as exc:
            raise protocol_error() from exc
        finally:
            if response is not None:
                await response.aclose()

    async def stream(self, config: ModelConfig, path: str, payload: dict) -> AsyncIterator[dict]:
        response = None
        try:
            deadline = asyncio.get_running_loop().time() + self.step_timeout_seconds
            response = await self._open(config, path, payload, deadline, stream=True)
            self.check_status(response)
            content_type = response.headers.get("content-type", "").split(";")[0].strip()
            if content_type != "text/event-stream":
                raise protocol_error()
            count = 0
            async for data in self._frames(response, deadline):
                if data.strip() == "[DONE]":
                    return
                count += 1
                if count > self.max_events:
                    raise GatewayError(
                        "upstream_event_limit", "The model response exceeds the event limit.", 502
                    )
                try:
                    yield self.check_payload(json.loads(data))
                except (ValueError, RecursionError) as exc:
                    raise protocol_error() from exc
        except (httpx.TimeoutException, TimeoutError) as exc:
            raise GatewayError(
                "upstream_timeout", "The model stream timed out.", 504, True
            ) from exc
        except httpx.RequestError as exc:
            raise GatewayError(
                "upstream_unavailable", "The model connection was interrupted.", 502, True
            ) from exc
        finally:
            if response is not None:
                await response.aclose()

    async def _frames(self, response: httpx.Response, deadline: float) -> AsyncIterator[str]:
        # Parse bytes so a server cannot make aiter_lines buffer an unbounded line.
        buffer = b""
        data: list[str] = []
        frame_bytes = 0
        lines = 0
        async for chunk in self._chunks(response, deadline):
            buffer += chunk
            offset = 0
            while (newline := buffer.find(b"\n", offset)) != -1:
                self._check_deadline(deadline)
                # Scan a chunk once instead of copying its remaining tail per
                # line. Large batches of comments must also allow cancellation.
                line = buffer[offset:newline]
                offset = newline + 1
                lines += 1
                if lines % 128 == 0:
                    await asyncio.sleep(0)
                frame_bytes += len(line) + 1
                if frame_bytes > self.max_frame_bytes:
                    raise protocol_error()
                line = line.removesuffix(b"\r")
                if not line:
                    if data:
                        yield "\n".join(data)
                    data = []
                    frame_bytes = 0
                elif line.startswith(b"data:"):
                    try:
                        data.append(line[5:].removeprefix(b" ").decode("utf-8"))
                    except UnicodeError as exc:
                        raise protocol_error() from exc
            buffer = buffer[offset:]
            if frame_bytes + len(buffer) > self.max_frame_bytes:
                raise protocol_error()
        # SSE events are dispatched only after a blank line, never on an abrupt EOF.
        if buffer or data:
            raise protocol_error()
