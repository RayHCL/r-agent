"""Reject private files without reading their contents or logging paths in CI."""

import argparse
import re
import subprocess
from pathlib import PurePosixPath

PRIVATE_NAMES = {
    ".npmrc",
    ".pypirc",
    ".netrc",
    ".git-credentials",
    ".mcp.json",
    "mcp.json",
    "credentials.json",
    "id_rsa",
    "id_dsa",
    "id_ecdsa",
    "id_ed25519",
    "capture.json",
    "storagestate.json",
    "models.json",
    "opensandbox.toml",
}
PRIVATE_DIRECTORIES = {".ssh", ".aws", ".gnupg", "workspace", "exports", "logs"}
PRIVATE_SUFFIXES = (
    ".pem",
    ".key",
    ".p12",
    ".pfx",
    ".jks",
    ".keystore",
    ".har",
    ".har.gz",
    ".pcap",
    ".pcapng",
    ".log",
)


def is_private(path: str) -> bool:
    file = PurePosixPath(path.casefold())
    name = file.name
    return (
        (name.startswith(".env") and name != ".env.example")
        or name in PRIVATE_NAMES
        or name.endswith(PRIVATE_SUFFIXES)
        or bool(PRIVATE_DIRECTORIES.intersection(file.parts[:-1]))
        or file.is_relative_to("backend/data")
        or file.is_relative_to("frontend/playwright/.auth")
        or (
            name.startswith(("service-account", "live-capture"))
            and name.endswith(".json")
        )
        or bool(re.search(r"\.(?:sqlite3?|db)(?:$|[.-])", name))
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--staged", action="store_true")
    mode.add_argument("--history", action="store_true")
    args = parser.parse_args()
    command = (
        ["git", "diff", "--cached", "--name-only", "--diff-filter=ACMR", "-z"]
        if args.staged
        else ["git", "log", "--all", "--format=", "--name-only", "-z"]
    )
    output = subprocess.check_output(command).decode("utf-8", errors="surrogateescape")
    paths = {path for path in output.split("\0") if path}
    blocked = sorted(path for path in paths if is_private(path))
    if blocked:
        print(f"检测到 {len(blocked)} 个私有文件。请移除并检查是否需要轮换密钥。")
        if args.staged:
            for path in blocked:
                print(f"  {path!r}")
        return 1
    print("未发现禁止提交的本地配置或运行数据路径。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
