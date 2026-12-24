"""Local MCP demo: no external services or credentials required."""

import argparse
import asyncio

from mcp.server.fastmcp import FastMCP

parser = argparse.ArgumentParser()
parser.add_argument("--http", action="store_true", help="Serve Streamable HTTP instead of stdio")
parser.add_argument("--port", type=int, default=8790)
options = parser.parse_args()
server = FastMCP("R-Agent demo", host="127.0.0.1", port=options.port)


@server.tool(structured_output=True)
def add(a: float, b: float) -> dict[str, float]:
    """Add two numbers and return their sum."""
    return {"sum": a + b}


@server.tool()
async def delayed_echo(text: str, seconds: float = 1) -> str:
    """Return text after waiting 0–30 seconds; useful for testing cancellation."""
    if not 0 <= seconds <= 30:
        raise ValueError("seconds must be between 0 and 30")
    await asyncio.sleep(seconds)
    return text


if __name__ == "__main__":
    server.run(transport="streamable-http" if options.http else "stdio")
