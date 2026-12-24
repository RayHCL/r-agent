"""Explicit HTTP authority and browser-origin boundaries for the local application."""

from urllib.parse import urlsplit

from fastapi import Request

from app.errors import GatewayError


def normalized_origin(value: str) -> tuple[str, str, int] | None:
    try:
        parts = urlsplit(value)
        if (
            parts.scheme not in {"http", "https"}
            or not parts.hostname
            or parts.username
            or parts.password
            or parts.query
            or parts.fragment
            or parts.path not in {"", "/"}
            or any(c.isspace() or ord(c) < 32 for c in value)
        ):
            return None
        return (
            parts.scheme,
            parts.hostname.lower(),
            parts.port or (443 if parts.scheme == "https" else 80),
        )
    except ValueError:
        return None


def check_origin(request: Request) -> None:
    origins = request.headers.getlist("origin")
    if not origins:
        return  # Non-browser clients still need an allowed Host.
    allowed = {normalized_origin(value) for value in request.app.state.settings.cors_origins}
    supplied = normalized_origin(origins[0])
    if len(origins) != 1 or supplied is None or supplied not in allowed:
        raise GatewayError("origin_not_allowed", "This browser origin is not allowed.", 403)


def check_host(request: Request) -> None:
    hosts = request.headers.getlist("host")
    host = hosts[0] if len(hosts) == 1 else ""
    parsed = normalized_origin("http://" + host)
    # Authority must be exactly a host and optional port. Never trust forwarded
    # headers or infer authority from an Origin supplied by the same requester.
    if (
        not host
        or any(c in host for c in "/?#@")
        or parsed is None
        or parsed[1] not in request.app.state.settings.allowed_hosts
    ):
        raise GatewayError("host_not_allowed", "This HTTP host is not allowed.", 403)
