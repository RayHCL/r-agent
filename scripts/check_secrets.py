"""Run pinned Gitleaks locally/CI with verified downloads and redacted output."""

import argparse
import hashlib
import io
import os
import platform
import subprocess
import sys
import tarfile
import tempfile
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
VERSION = "8.30.1"
# Official release asset digests; update version and digests together.
# https://github.com/gitleaks/gitleaks/releases/tag/v8.30.1
CHECKSUMS = {
    "darwin_x64": "dfe101a4db2255fc85120ac7f3d25e4342c3c20cf749f2c20a18081af1952709",
    "darwin_arm64": "b40ab0ae55c505963e365f271a8d3846efbc170aa17f2607f13df610a9aeb6a5",
    "linux_x64": "551f6fc83ea457d62a0d98237cbad105af8d557003051f41f3e7ca7b3f2470eb",
    "linux_arm64": "e4a487ee7ccd7d3a7f7ec08657610aa3606637dab924210b3aee62570fb4b080",
}


def scanner(root: Path = ROOT) -> Path:
    machine = {"x86_64": "x64", "amd64": "x64", "aarch64": "arm64"}.get(
        platform.machine().lower(), platform.machine().lower()
    )
    target = f"{platform.system().lower()}_{machine}"
    if target not in CHECKSUMS:
        raise ValueError("密钥检查目前支持 macOS / Linux 的 x64 与 ARM64。")
    destination = root / "backend/data/dev-tools/gitleaks" / VERSION / target / "gitleaks"
    if destination.is_file() and not destination.is_symlink() and os.access(destination, os.X_OK):
        return destination
    archive_name = f"gitleaks_{VERSION}_{target}.tar.gz"
    url = f"https://github.com/gitleaks/gitleaks/releases/download/v{VERSION}/{archive_name}"
    print(f"首次准备 Gitleaks {VERSION}，正在下载并核验校验和…", flush=True)
    with urllib.request.urlopen(url, timeout=60) as response:
        archive = response.read(32 * 1024 * 1024 + 1)
    if hashlib.sha256(archive).hexdigest() != CHECKSUMS[target]:
        raise ValueError("Gitleaks 下载校验失败，未执行下载内容。")
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as bundle:
        member = bundle.getmember("gitleaks")
        if not member.isfile() or member.size > 64 * 1024 * 1024:
            raise ValueError("Gitleaks 安装包结构无效。")
        with bundle.extractfile(member) as stream:
            executable = stream.read()
    destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=destination.parent, delete=False) as stream:
            temporary = Path(stream.name)
            os.fchmod(stream.fileno(), 0o700)
            stream.write(executable)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, destination)
    finally:
        if temporary:
            temporary.unlink(missing_ok=True)
    return destination


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--staged", action="store_true")
    mode.add_argument("--history", action="store_true")
    args = parser.parse_args()
    try:
        executable = scanner()
    except (OSError, urllib.error.URLError, ValueError, KeyError, tarfile.TarError):
        print(
            "密钥检查工具准备失败，请检查网络/文件权限后重试；本次提交检查未通过。", file=sys.stderr
        )
        return 2
    command = [str(executable), "git", "--redact", "--no-banner"]
    command += ["--pre-commit", "--staged"] if args.staged else ["--log-opts=--all"]
    return subprocess.call(command)


if __name__ == "__main__":
    raise SystemExit(main())
