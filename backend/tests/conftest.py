"""Every test application gets a disposable file-tool workspace by default."""

import pytest


@pytest.fixture(autouse=True)
def isolated_workspace_root(tmp_path, monkeypatch):
    monkeypatch.setenv("R_AGENT_WORKSPACE_ROOT", str(tmp_path / "workspace"))


@pytest.fixture(autouse=True)
def explicit_test_http_authorities(monkeypatch):
    # Test transports have synthetic hostnames; production defaults stay loopback-only.
    monkeypatch.setenv(
        "R_AGENT_ALLOWED_HOSTS", '["localhost","127.0.0.1","::1","test","testserver"]'
    )
    monkeypatch.setenv(
        "R_AGENT_CORS_ORIGINS",
        '["http://test","http://testserver","http://localhost:5173","http://127.0.0.1:5173","http://[::1]:5173","http://localhost:8000","http://127.0.0.1:8000","http://[::1]:8000"]',
    )
