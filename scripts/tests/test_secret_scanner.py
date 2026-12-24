"""Verify executable integrity and fail-closed behavior without network access."""

import hashlib
import importlib.util
import io
import sys
import tarfile
from pathlib import Path

import pytest


@pytest.fixture
def scanner_module(monkeypatch):
    path = Path(__file__).resolve().parents[1] / "check_secrets.py"
    spec = importlib.util.spec_from_file_location("test_secret_scanner_module", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module.platform, "system", lambda: "Linux")
    monkeypatch.setattr(module.platform, "machine", lambda: "x86_64")
    return module


def archive(payload=b"test scanner binary", member_type=tarfile.REGTYPE):
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w:gz") as bundle:
        member = tarfile.TarInfo("gitleaks")
        member.type = member_type
        member.size = len(payload) if member.isfile() else 0
        bundle.addfile(member, io.BytesIO(payload) if member.isfile() else None)
    return data.getvalue()


def test_verified_scanner_is_published_and_reused(scanner_module, monkeypatch, tmp_path):
    data = archive()
    monkeypatch.setitem(scanner_module.CHECKSUMS, "linux_x64", hashlib.sha256(data).hexdigest())
    calls = []

    def download(url, timeout):
        calls.append(url)
        return io.BytesIO(data)

    monkeypatch.setattr(scanner_module.urllib.request, "urlopen", download)
    path = scanner_module.scanner(tmp_path)
    assert path.read_bytes() == b"test scanner binary"
    assert path.stat().st_mode & 0o777 == 0o700
    assert scanner_module.scanner(tmp_path) == path
    assert len(calls) == 1
    assert calls[0].startswith("https://github.com/gitleaks/gitleaks/releases/download/")


def test_checksum_failure_never_publishes_an_executable(scanner_module, monkeypatch, tmp_path):
    monkeypatch.setattr(
        scanner_module.urllib.request, "urlopen", lambda *a, **kw: io.BytesIO(archive())
    )
    with pytest.raises(ValueError, match="校验失败"):
        scanner_module.scanner(tmp_path)
    assert not list(tmp_path.rglob("gitleaks"))


def test_downloaded_symlink_is_never_extracted(scanner_module, monkeypatch, tmp_path):
    data = archive(member_type=tarfile.SYMTYPE)
    monkeypatch.setitem(scanner_module.CHECKSUMS, "linux_x64", hashlib.sha256(data).hexdigest())
    monkeypatch.setattr(scanner_module.urllib.request, "urlopen", lambda *a, **kw: io.BytesIO(data))
    with pytest.raises(ValueError, match="安装包结构"):
        scanner_module.scanner(tmp_path)
    assert not list(tmp_path.rglob("gitleaks"))


def test_install_failure_blocks_check_and_sanitizes_error(scanner_module, monkeypatch, capsys):
    def failure():
        raise OSError("private-network-detail")

    monkeypatch.setattr(scanner_module, "scanner", failure)
    monkeypatch.setattr(sys, "argv", ["check_secrets.py", "--staged"])
    assert scanner_module.main() == 2
    assert "private-network-detail" not in capsys.readouterr().err


@pytest.mark.parametrize(
    "mode,expected",
    [("--staged", ["--pre-commit", "--staged"]), ("--history", ["--log-opts=--all"])],
)
def test_scan_modes_always_redact_and_propagate_failure(
    scanner_module, monkeypatch, mode, expected
):
    monkeypatch.setattr(scanner_module, "scanner", lambda: Path("/test/gitleaks"))
    monkeypatch.setattr(sys, "argv", ["check_secrets.py", mode])
    calls = []

    def run(command):
        calls.append(command)
        return 1

    monkeypatch.setattr(scanner_module.subprocess, "call", run)
    assert scanner_module.main() == 1
    assert calls == [["/test/gitleaks", "git", "--redact", "--no-banner", *expected]]
