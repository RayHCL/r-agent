"""Session bindings stay private and cannot redirect through host symlinks."""

from pathlib import Path

import pytest
from pydantic import ValidationError

from app.config import Settings
from app.errors import GatewayError
from app.workspaces import SessionWorkspaces


def test_session_and_owner_directories_are_distinct_and_stable(tmp_path):
    workspaces = SessionWorkspaces(tmp_path.resolve())
    first = workspaces.ensure("owner", "ses_one")
    other_session = workspaces.ensure("owner", "ses_two")
    other_owner = workspaces.ensure("other", "ses_one")
    assert len({first, other_session, other_owner}) == 3
    (first / "keep.txt").write_text("persistent")
    restarted = SessionWorkspaces(tmp_path.resolve())
    assert restarted.ensure("owner", "ses_one") == first
    assert (first / "keep.txt").read_text() == "persistent"
    assert first.stat().st_mode & 0o777 == 0o700


@pytest.mark.parametrize("session_id", ["../escape", "/tmp/escape", "", "a/b", "a\\b"])
def test_invalid_session_identifiers_cannot_select_paths(tmp_path, session_id):
    with pytest.raises(GatewayError, match="workspace is unavailable"):
        SessionWorkspaces(tmp_path.resolve()).ensure("local", session_id)


@pytest.mark.parametrize("level", ["sessions", "owner", "session"])
def test_symlink_at_any_managed_level_is_rejected(tmp_path, level):
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    workspaces = SessionWorkspaces(root.resolve())
    target = workspaces.path_for("local", "ses_one")
    link = {"sessions": root / "sessions", "owner": target.parent, "session": target}[level]
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(outside, target_is_directory=True)
    with pytest.raises(GatewayError) as exc:
        workspaces.ensure("local", "ses_one")
    assert exc.value.detail.code == "workspace_unavailable"
    assert list(outside.iterdir()) == []


def test_root_replaced_with_symlink_after_startup_is_rejected(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    workspaces = SessionWorkspaces(root.resolve())
    root.rmdir()
    root.symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(GatewayError):
        workspaces.ensure("local", "ses_one")
    assert not (tmp_path / "sessions").exists()


def test_relative_root_is_rejected():
    with pytest.raises(ValueError):
        SessionWorkspaces(Path("relative"))


@pytest.mark.parametrize(
    "url",
    [
        "file:///tmp/x",
        "http://user:secret@host",
        "http://host/path",
        "http://host?key=x",
        "http://host#secret",
        "http://host:99999",
        "http://host\n",
    ],
)
def test_invalid_sandbox_urls_are_rejected(url):
    with pytest.raises(ValidationError):
        Settings(opensandbox_url=url)


def test_sandbox_configuration_is_bounded_and_secret_is_redacted():
    settings = Settings(opensandbox_url="https://sandbox.test:8443/", opensandbox_api_key="secret")
    assert settings.opensandbox_url == "https://sandbox.test:8443"
    assert "secret" not in repr(settings)
    with pytest.raises(ValidationError):
        Settings(opensandbox_timeout_seconds=60)
    with pytest.raises(ValidationError):
        Settings(opensandbox_tool_timeout_seconds=-1)
    with pytest.raises(ValidationError):
        Settings(opensandbox_image="image with space")
