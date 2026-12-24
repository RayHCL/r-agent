"""The guard checks the staged snapshot and history without reading secrets."""

import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "check_sensitive_paths.py"


@pytest.fixture
def repo(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    return tmp_path


def git(repo, *args):
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


def guard(repo, mode="--staged"):
    return subprocess.run(
        [sys.executable, str(SCRIPT), mode], cwd=repo, capture_output=True, text=True
    )


@pytest.mark.parametrize(
    "name",
    [
        ".env",
        "backend/data/state.sqlite3",
        "backend/models.json",
        "workspace/private.txt",
        "private.pem",
        ".npmrc",
        ".git-credentials",
        "backup/.ssh/config",
        "id_ed25519",
        "backend/.env.local",
        "BACKEND/Data/backup.txt",
        "frontend/playwright/.auth/browser.json",
        "diagnostics/trace.HAR.gz",
        "exports/conversation.md",
        "capture.json",
        "local/.mcp.json",
        "live-capture-01.json",
        "frontend/service-account-demo.json",
        "access.log",
        "state.sqlite3.bak",
    ],
)
def test_rejects_private_staged_files_without_echoing_contents(repo, name):
    path = repo / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("do-not-print-this-private-content")
    git(repo, "add", "--", name)
    result = guard(repo)
    assert result.returncode == 1
    assert name in result.stdout
    assert "do-not-print-this-private-content" not in result.stdout + result.stderr


def test_ignores_untracked_private_files_and_allows_example_templates(repo):
    (repo / ".env").write_text("private untracked value")
    (repo / ".env.example").write_text("API_KEY=\n")
    git(repo, "add", ".env.example")
    assert guard(repo).returncode == 0


def test_removed_private_files_still_fail_history_check(repo):
    (repo / ".env").write_text("old private content")
    git(repo, "add", ".env")
    git(
        repo,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.invalid",
        "commit",
        "-qm",
        "fixture",
    )
    git(repo, "rm", ".env")
    assert guard(repo).returncode == 0
    git(
        repo,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.invalid",
        "commit",
        "-qm",
        "remove fixture",
    )
    result = guard(repo, "--history")
    assert result.returncode == 1
    assert ".env" not in result.stdout + result.stderr


def test_force_added_ignored_capture_cannot_enter_history(repo):
    (repo / ".gitignore").write_text("*.har\n")
    (repo / "trace.har").write_text("synthetic-session-value")
    git(repo, "add", "-f", "--", "trace.har")
    result = guard(repo)
    assert result.returncode == 1
    assert "synthetic-session-value" not in result.stdout + result.stderr


def test_examples_and_source_files_can_be_committed(repo):
    for name in (
        "models.example.json",
        "opensandbox.example.toml",
        "workspace-theme.css",
    ):
        (repo / name).write_text("example")
        git(repo, "add", "--", name)
    assert guard(repo).returncode == 0
