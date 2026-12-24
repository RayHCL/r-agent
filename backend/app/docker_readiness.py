"""Wake the local Docker engine before OpenSandbox inspects its image cache."""

import asyncio
from pathlib import Path

import httpx

from app.tools import ToolFailure


async def wait_for_docker(socket_path: Path, timeout: float) -> None:
    # Desktop may answer image/info requests from its cache while Resource Saver
    # has stopped the VM. /_ping reaches the engine before image lookup can return
    # a false 404 and trigger a registry pull of our local-only worker image.
    try:
        async with asyncio.timeout(timeout):
            async with httpx.AsyncClient(
                transport=httpx.AsyncHTTPTransport(uds=str(socket_path)),
                trust_env=False,
                timeout=min(timeout, 5),
            ) as client:
                while True:
                    try:
                        response = await client.get("http://docker/_ping")
                        if response.status_code == 200 and response.content == b"OK":
                            return
                    except httpx.HTTPError:
                        pass
                    await asyncio.sleep(0.25)
    except TimeoutError:
        raise ToolFailure(
            "sandbox_unavailable",
            "Docker is not ready. Start Docker Desktop and retry.",
            True,
        ) from None
