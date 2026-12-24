"""Local development services, with detached process groups and ownership checks."""

from __future__ import annotations

import argparse
import fcntl
import http.client
import json
import os
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import tomllib
import urllib.error
import urllib.request
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote, urlsplit
from uuid import uuid4

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = Path(__file__).resolve()
NAMES = ("opensandbox", "backend", "frontend")


class LaunchError(Exception):
    """A sanitized, actionable local startup failure."""


def config_text(path: Path) -> str | None:
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise LaunchError(f"配置必须是普通文件：{path.name}；未修改已有配置。")
    return path.read_text() if path.exists() else None


def publish_config(path: Path, text: str, previous: str | None) -> bool:
    """Publish private files without overwriting a newly created/external edit."""
    if text == previous:
        return False
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            os.fchmod(stream.fileno(), 0o600)
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        if previous is None:
            # link is exclusive, unlike replace; never clobber a concurrent creation.
            os.link(temporary, path)
        else:
            if config_text(path) != previous:
                raise LaunchError("初始化期间配置发生变化，请重试；未覆盖外部修改。")
            os.replace(temporary, path)
        return True
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def initialize_config(root: Path) -> list[str]:
    """Fill missing local settings; never rotate an existing secret implicitly."""
    from dotenv import dotenv_values

    backend = root.resolve() / "backend"
    env_path, server_path = backend / ".env", backend / "data/opensandbox.toml"
    env_text, server_text = config_text(env_path), config_text(server_path)
    values = dotenv_values(env_path, interpolate=False) if env_text is not None else {}
    try:
        server = tomllib.loads(server_text) if server_text is not None else None
    except ValueError:
        raise LaunchError("OpenSandbox 配置无法解析，请检查 TOML；未修改已有配置。") from None

    key_name = "R_AGENT_OPENSANDBOX_API_KEY"
    workspace_name = "R_AGENT_WORKSPACE_ROOT"
    env_key = values.get(key_name)
    server_key = server.get("server", {}).get("api_key") if server is not None else None
    if env_key and "REPLACE_WITH" in env_key:
        raise LaunchError("后端 API Key 仍是模板占位值，请先清空该项或填写实际值。")
    if server is not None:
        if not isinstance(server_key, str) or not server_key or "REPLACE_WITH" in server_key:
            raise LaunchError("已有 OpenSandbox 配置缺少有效 API Key，请先补齐；未修改配置。")
        if (
            server.get("server", {}).get("host", "127.0.0.1") != "127.0.0.1"
            or server.get("server", {}).get("port", 8080) != 8080
            or server.get("runtime", {}).get("type") != "docker"
            or not server.get("egress", {}).get("image")
        ):
            raise LaunchError("已有 OpenSandbox 配置不适用于本机一键启动；未修改配置。")
    if any("${" in str(value) for value in (env_key, values.get(workspace_name), server_key)):
        raise LaunchError("初始化需要明确的密钥和工作区值，请先展开配置中的变量引用。")
    if env_key and server_key and env_key != server_key:
        raise LaunchError("已有两侧 API Key 不一致，请手动核对；未覆盖任一密钥。")
    if values.get("R_AGENT_OPENSANDBOX_URL", "http://127.0.0.1:8080") not in {
        "http://127.0.0.1:8080",
        "http://localhost:8080",
    }:
        raise LaunchError("已有配置指向其他 OpenSandbox 地址；初始化仅支持本机 8080 服务。")

    allowed = server.get("storage", {}).get("allowed_host_paths", []) if server else []
    if server and (
        not allowed
        or not isinstance(allowed, list)
        or any(
            not isinstance(path, str) or not Path(path).is_absolute() or "/ABSOLUTE/PATH/" in path
            for path in allowed
        )
    ):
        raise LaunchError("已有工作区白名单无效，请先填写绝对路径；未修改配置。")
    workspace_value = values.get(workspace_name)
    if not workspace_value and len(allowed) == 1:
        workspace_value = allowed[0]
        if Path(workspace_value).resolve() == Path("/"):
            raise LaunchError("请明确配置会话工作区，不能把文件系统根目录作为工作区。")
    workspace = Path(workspace_value or "workspace").expanduser()
    if not workspace.is_absolute():
        workspace = backend / workspace
    workspace = workspace.resolve()
    if workspace in {Path("/"), root.resolve(), backend}:
        raise LaunchError("会话工作区必须使用独立子目录，不能使用项目或文件系统根目录。")
    if server and not any(workspace.is_relative_to(Path(path).resolve()) for path in allowed):
        raise LaunchError("已有会话工作区与沙箱白名单不匹配；请手动核对，未修改配置。")
    if workspace.exists() and not workspace.is_dir():
        raise LaunchError("会话工作区路径已存在但不是目录；未修改配置。")

    key = env_key or server_key or secrets.token_hex(32)
    result_env = env_text if env_text is not None else (backend / ".env.example").read_text()
    updates = {}
    if not env_key:
        updates[key_name] = key
    if not values.get(workspace_name):
        updates[workspace_name] = str(workspace)
    for name, value in updates.items():
        assignment = f"{name}={json.dumps(value, ensure_ascii=False)}"
        pattern = rf"(?m)^[ \t]*(?:export[ \t]+)?{name}(?:[ \t]*=.*)?$"
        if re.search(pattern, result_env):
            result_env = re.sub(
                pattern, lambda match, replacement=assignment: replacement, result_env
            )
        else:
            result_env = result_env.rstrip("\n") + "\n" + assignment + "\n"
    result_server = server_text
    if result_server is None:
        result_server = (backend / "sandbox/opensandbox.example.toml").read_text()
        result_server = result_server.replace(
            '"REPLACE_WITH_RANDOM_SERVER_KEY"', json.dumps(key, ensure_ascii=False)
        ).replace('"/ABSOLUTE/PATH/TO/WORKSPACE"', json.dumps(str(workspace), ensure_ascii=False))
        generated = tomllib.loads(result_server)
        if generated["server"]["api_key"] != key or generated["storage"]["allowed_host_paths"] != [
            str(workspace)
        ]:
            raise LaunchError("沙箱配置模板缺少预期字段；未写入配置。")

    # Validate all input before the first write. If publication is interrupted,
    # the next invocation reuses the server key instead of generating a new one.
    workspace.mkdir(parents=True, exist_ok=True, mode=0o700)
    changed = []
    for path, text, previous in (
        (server_path, result_server, server_text),
        (env_path, result_env, env_text),
    ):
        if publish_config(path, text, previous):
            changed.append(str(path.relative_to(root.resolve())))
    return changed


@dataclass(frozen=True)
class Service:
    name: str
    port: int
    cwd: Path
    command: list[str]
    health_path: str


def services_for(root: Path) -> list[Service]:
    backend = root / "backend"
    backend_command = [
        str(backend / ".venv/bin/python"),
        "-m",
        "uvicorn",
        "app.main:app",
        "--host",
        "127.0.0.1",
        "--port",
        "8000",
        "--workers",
        "1",
        "--timeout-graceful-shutdown",
        "5",
    ]
    if (backend / ".env").exists():
        backend_command += ["--env-file", ".env"]
    return [
        Service(
            "opensandbox",
            8080,
            backend,
            [
                "uv",
                "tool",
                "run",
                "--from",
                "opensandbox-server==1.1.1",
                "opensandbox-server",
                "--config",
                str(backend / "data/opensandbox.toml"),
            ],
            "/openapi.json",
        ),
        Service("backend", 8000, backend, backend_command, "/health"),
        Service(
            "frontend",
            5173,
            root / "frontend",
            [
                "npm",
                "run",
                "dev",
                "--",
                "--host",
                "127.0.0.1",
                "--port",
                "5173",
                "--strictPort",
            ],
            "/@vite/client",
        ),
    ]


def process_identity(pid: int) -> dict | None:
    if type(pid) is not int or pid <= 1:
        return None
    result = subprocess.run(
        ["ps", "-p", str(pid), "-o", "pgid=", "-o", "lstart=", "-o", "command="],
        capture_output=True,
        text=True,
        check=False,
    )
    fields = result.stdout.strip().split(None, 6)
    if result.returncode or len(fields) != 7 or not fields[0].isdigit():
        return None
    return {
        "pgid": int(fields[0]),
        "started": " ".join(fields[1:6]),
        "command": fields[6],
    }


def record_matches(record: dict, identity: dict | None) -> bool:
    """Never send a process-group signal using a bare/recycled PID from disk."""
    if not isinstance(record, dict) or not isinstance(identity, dict):
        return False
    pid = record.get("pid")
    token = record.get("token")
    if (
        type(pid) is not int
        or pid <= 1
        or record.get("pgid") != pid
        or identity.get("pgid") != pid
        or not record.get("started")
        or identity.get("started") != record["started"]
        or not isinstance(token, str)
        or len(token) != 32
        or any(char not in "0123456789abcdef" for char in token)
        or record.get("name") not in NAMES
    ):
        return False
    # ps prints argv without shell quoting; match our unique final arguments and
    # the exact script path, including workspaces whose paths contain spaces.
    command = identity.get("command", "")
    expected = f"{SCRIPT} _serve {record['name']} {token}"
    return isinstance(command, str) and command.endswith(expected)


def docker_environment(env: dict[str, str]) -> None:
    """Make the Python SDK use the same daemon and TLS material as Docker CLI."""
    # Docker CLI gives DOCKER_CONTEXT precedence over DOCKER_HOST.
    context = env.get("DOCKER_CONTEXT")
    if env.get("DOCKER_HOST") and not context:
        return
    command = ["docker", "context", "inspect"] + ([context] if context else [])
    try:
        result = subprocess.run(
            command, capture_output=True, text=True, check=True, timeout=5, env=env
        )
        info = json.loads(result.stdout)[0]
        endpoint = info["Endpoints"]["docker"]
        host = endpoint["Host"]
        if not isinstance(host, str) or urlsplit(host).scheme not in {"unix", "tcp", "npipe"}:
            raise ValueError
        env["DOCKER_HOST"] = host
        for key in ("DOCKER_CERT_PATH", "DOCKER_TLS_VERIFY"):
            env.pop(key, None)
        material = info.get("TLSMaterial", {}).get("docker", [])
        if material:
            env["DOCKER_CERT_PATH"] = str(Path(info["Storage"]["TLSPath"]) / "docker")
            if not endpoint.get("SkipTLSVerify", False):
                env["DOCKER_TLS_VERIFY"] = "1"
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, IndexError, TypeError):
        raise LaunchError(
            "无法将当前 Docker context 转为沙箱连接配置；请检查 docker context inspect。"
            "SSH context 暂不支持，请选择本地/TCP context，"
            "或清除 DOCKER_CONTEXT 后显式设置 DOCKER_HOST。"
        ) from None


def service_environment(name: str) -> dict[str, str]:
    if name == "frontend":
        # The browser development process never needs model/server credentials.
        allowed = {
            "PATH",
            "HOME",
            "USER",
            "LOGNAME",
            "SHELL",
            "TMPDIR",
            "TMP",
            "TEMP",
            "LANG",
            "TERM",
            "COLORTERM",
            "NO_COLOR",
            "FORCE_COLOR",
        }
        env = {
            key: value
            for key, value in os.environ.items()
            if key in allowed or key.startswith("LC_")
        }
        env.update(API_PROXY_TARGET="http://127.0.0.1:8000", VITE_API_BASE_URL="/api")
    else:
        env = os.environ.copy()
    if name in {"opensandbox", "backend"}:
        docker_environment(env)
        if name == "backend":
            endpoint = urlsplit(env["DOCKER_HOST"])
            if endpoint.scheme == "unix":
                # Re-check at each container creation, since Resource Saver may
                # stop Docker again long after the launcher's startup preflight.
                env["R_AGENT_OPENSANDBOX_DOCKER_SOCKET"] = unquote(endpoint.path)
    bypass = list(
        dict.fromkeys(
            [
                part.strip()
                for key in ("NO_PROXY", "no_proxy")
                for part in os.environ.get(key, "").split(",")
                if part.strip()
            ]
            + ["localhost", "127.0.0.1", "::1"]
        )
    )
    env["NO_PROXY"] = env["no_proxy"] = ",".join(bypass)
    env["PYTHONUNBUFFERED"] = "1"
    return env


class Controller:
    def __init__(self, root: Path, services: list[Service] | None = None):
        self.root = root.resolve()
        self.services = services if services is not None else services_for(self.root)
        self.runtime_dir = self.root / "backend/data/dev-services"
        self.log_dir = self.runtime_dir
        self.state_path = self.runtime_dir / "state.json"
        self.runtime_dir.mkdir(parents=True, exist_ok=True, mode=0o700)

    def init(self) -> None:
        changed = initialize_config(self.root)
        for path in changed:
            print(f"已初始化：{path}")
        print(
            "配置已就绪，已有密钥和自定义设置已保留。"
            if not changed
            else "配置初始化完成，密钥不会显示在终端。"
        )
        print("下一步：./start.sh")

    def load_state(self) -> dict:
        if not self.state_path.exists():
            return {}
        try:
            state = json.loads(self.state_path.read_text())
            if not isinstance(state, dict) or any(
                key not in NAMES or not isinstance(value, dict) or value.get("name") != key
                for key, value in state.items()
            ):
                raise ValueError
            return state
        except (OSError, ValueError):
            raise LaunchError(
                "进程记录损坏，无法安全管理；请检查 backend/data/dev-services/state.json。"
            ) from None

    def save_state(self, state: dict) -> None:
        temp = self.state_path.with_suffix(".tmp")
        with temp.open("w") as stream:
            os.fchmod(stream.fileno(), 0o600)
            json.dump(state, stream)
        temp.replace(self.state_path)

    def probe(self, service: Service) -> str:
        try:
            with socket.create_connection(("127.0.0.1", service.port), timeout=0.3):
                pass
        except OSError:
            return "down"
        if service.name != "opensandbox" and not self._listener_belongs_here(service):
            return "occupied"
        try:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open(
                f"http://127.0.0.1:{service.port}{service.health_path}", timeout=2
            ) as r:
                body = r.read(1024 * 1024)
                if r.status != 200:
                    return "occupied"
            if service.name == "frontend":
                return "ready" if b"vite" in body.lower() else "occupied"
            value = json.loads(body)
            if service.name == "backend":
                if value != {"status": "ok"}:
                    return "occupied"
                with opener.open(f"http://127.0.0.1:{service.port}/openapi.json", timeout=2) as r:
                    schema = json.load(r)
                return (
                    "ready"
                    if schema.get("info", {}).get("title") == "R-Agent Model Gateway"
                    else "occupied"
                )
            paths = value.get("paths", {})
            if "/sandboxes" not in paths and "/v1/sandboxes" not in paths:
                return "occupied"
            config = tomllib.loads((self.root / "backend/data/opensandbox.toml").read_text())
            key = config.get("server", {}).get("api_key")
            if not isinstance(key, str) or not key:
                return "occupied"
            request = urllib.request.Request(
                f"http://127.0.0.1:{service.port}/v1/sandboxes?pageSize=1",
                headers={"OPEN-SANDBOX-API-KEY": key},
            )
            with opener.open(request, timeout=2) as response:
                return "ready" if response.status == 200 else "occupied"
        except (OSError, ValueError, TypeError, AttributeError):
            return "occupied"

    @staticmethod
    def _listener_belongs_here(service: Service) -> bool:
        try:
            listeners = subprocess.run(
                ["lsof", "-nP", f"-iTCP:{service.port}", "-sTCP:LISTEN", "-t"],
                capture_output=True,
                text=True,
                check=False,
                timeout=3,
            )
            pids = set(listeners.stdout.split())
            if not pids or not all(pid.isdigit() for pid in pids):
                return False
            for pid in pids:
                result = subprocess.run(
                    ["lsof", "-a", "-p", pid, "-d", "cwd", "-Fn"],
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=3,
                )
                directories = [
                    Path(line[1:]).resolve()
                    for line in result.stdout.splitlines()
                    if line.startswith("n")
                ]
                if directories != [service.cwd.resolve()]:
                    return False
            return True
        except (OSError, subprocess.TimeoutExpired):
            return False

    def is_owned(self, record: dict) -> bool:
        return record_matches(record, process_identity(record.get("pid")))

    def spawn(self, service: Service) -> dict:
        token = uuid4().hex
        log = self.log_dir / f"{service.name}.log"
        with log.open("ab") as output:
            os.fchmod(output.fileno(), 0o600)
            output.write(f"\n--- {time.strftime('%Y-%m-%d %H:%M:%S')} start ---\n".encode())
            output.flush()
            process = subprocess.Popen(
                [sys.executable, str(SCRIPT), "_serve", service.name, token],
                cwd=self.root,
                env=service_environment(service.name),
                stdin=subprocess.DEVNULL,
                stdout=output,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        for _ in range(20):
            identity = process_identity(process.pid)
            if identity and identity["command"].endswith(f"{SCRIPT} _serve {service.name} {token}"):
                return {
                    "name": service.name,
                    "pid": process.pid,
                    "pgid": process.pid,
                    "started": identity["started"],
                    "token": token,
                }
            if process.poll() is not None:
                break
            time.sleep(0.05)
        # This direct Popen handle is still ours, even if ps could not inspect it.
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGTERM)
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                raise LaunchError(f"{service.name} 启动进程无法确认，请查看日志。") from None
        raise LaunchError(f"{service.name} 启动失败，请查看 {log}。")

    def stop_record(self, record: dict, timeout: float = 90) -> bool:
        if not self.is_owned(record):
            return False
        try:
            os.killpg(record["pgid"], signal.SIGTERM)
        except ProcessLookupError:
            return True
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if not self.is_owned(record):
                return True
            time.sleep(0.2)
        return False

    def preflight(self) -> None:
        for executable in ("uv", "node", "npm", "docker", "lsof"):
            if not shutil.which(executable):
                raise LaunchError(f"缺少 {executable}，请安装后重试。")
        version = subprocess.run(["node", "--version"], capture_output=True, text=True, check=False)
        try:
            major, minor = map(int, version.stdout.strip().lstrip("v").split(".")[:2])
            if (major, minor) < (22, 12):
                raise ValueError
        except ValueError:
            raise LaunchError("前端需要 Node.js 22.12 或更新版本。") from None
        self._check_config()
        if not self._docker_ready():
            if sys.platform != "darwin":
                raise LaunchError("Docker 未运行，请先启动 Docker Engine。")
            print("正在启动 Docker Desktop…", flush=True)
            result = subprocess.run(["open", "-a", "Docker"], capture_output=True, check=False)
            if result.returncode:
                raise LaunchError("无法打开 Docker Desktop，请先安装并启动它。")
            deadline = time.monotonic() + 90
            while not self._docker_ready():
                if time.monotonic() >= deadline:
                    raise LaunchError(
                        "等待 Docker 引擎启动超时；若 Desktop 已打开但引擎停止，"
                        "请执行 docker desktop restart 后重试。"
                    )
                time.sleep(1)
        if not (self.root / "frontend/node_modules/.bin/vite").exists():
            print("正在安装前端依赖…", flush=True)
            self._setup(["npm", "ci"], self.root / "frontend")
        for image in dict.fromkeys((self._image, *self._runtime_images)):
            found = subprocess.run(
                ["docker", "image", "inspect", image],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
            if found.returncode:
                print(f"准备镜像 {image}…", flush=True)
                command = (
                    ["docker", "build", "-f", "sandbox/Dockerfile", "-t", image, "."]
                    if image == "r-agent-tools:latest"
                    else ["docker", "pull", image]
                )
                self._setup(command, self.root / "backend")

    @staticmethod
    def _docker_ready() -> bool:
        env = os.environ.copy()
        docker_environment(env)
        endpoint = urlsplit(env["DOCKER_HOST"])
        if endpoint.scheme == "unix":
            # Desktop can serve cached `docker info` while its VM is stopped.
            # GET /_ping reaches the actual engine and also wakes Resource Saver.
            connection = http.client.HTTPConnection("localhost", timeout=5)
            try:
                connection.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                connection.sock.settimeout(5)
                connection.sock.connect(unquote(endpoint.path))
                connection.request("GET", "/_ping")
                response = connection.getresponse()
                return response.status == 200 and response.read(16) == b"OK"
            except (OSError, http.client.HTTPException):
                return False
            finally:
                connection.close()
        try:
            return (
                subprocess.run(
                    ["docker", "info"], capture_output=True, timeout=5, check=False, env=env
                ).returncode
                == 0
            )
        except (OSError, subprocess.TimeoutExpired):
            return False

    def _setup(self, command: list[str], cwd: Path) -> None:
        log = self.log_dir / "setup.log"
        with log.open("ab") as output:
            os.fchmod(output.fileno(), 0o600)
            result = subprocess.run(
                command,
                cwd=cwd,
                stdout=output,
                stderr=subprocess.STDOUT,
                check=False,
                env=service_environment(
                    "frontend" if cwd == self.root / "frontend" else "opensandbox"
                ),
            )
        if result.returncode:
            raise LaunchError(f"依赖准备失败，请查看 {log}。")

    def _check_config(self) -> None:
        backend = self.root / "backend"
        config_path = backend / "data/opensandbox.toml"
        if not config_path.exists():
            raise LaunchError(
                "缺少 backend/data/opensandbox.toml，"
                "请先运行 ./start.sh init，或按 backend/sandbox/README.md 手动配置。"
            )
        try:
            sys.path.insert(0, str(backend))
            from app.config import Settings

            settings = Settings(_env_file=backend / ".env")
            config = tomllib.loads(config_path.read_text())
            server = config["server"]
            if server.get("host", "127.0.0.1") != "127.0.0.1" or server.get("port", 8080) != 8080:
                raise LaunchError(
                    "一键脚本使用本机 127.0.0.1:8080，请检查 OpenSandbox Server 配置。"
                )
            if settings.opensandbox_url not in {
                "http://127.0.0.1:8080",
                "http://localhost:8080",
            }:
                raise LaunchError("一键脚本使用本机 OpenSandbox，请检查 R_AGENT_OPENSANDBOX_URL。")
            key = settings.opensandbox_api_key
            if not key or not server.get("api_key") or key.get_secret_value() != server["api_key"]:
                raise LaunchError("OpenSandbox 的服务端与后端 API Key 未配置或不一致，请检查配置。")
            workspace = settings.workspace_root.expanduser()
            if not workspace.is_absolute():
                workspace = backend / workspace
            workspace = workspace.resolve()
            allowed = config.get("storage", {}).get("allowed_host_paths", [])
            if not any(
                workspace.is_relative_to(Path(path).expanduser().resolve()) for path in allowed
            ):
                raise LaunchError("会话工作目录不在 OpenSandbox allowed_host_paths 白名单内。")
            workspace.mkdir(parents=True, exist_ok=True)
            if not workspace.is_dir():
                raise LaunchError("会话工作目录必须是目录。")
            if config.get("runtime", {}).get("type") != "docker":
                raise LaunchError("本启动脚本需要 OpenSandbox Docker 后端。")
            if not config.get("egress", {}).get("image"):
                raise LaunchError("缺少 OpenSandbox egress 镜像配置，请参考沙箱配置模板。")
            self._image = settings.opensandbox_image
            self._runtime_images = (
                config["runtime"].get("execd_image", "opensandbox/execd:v1.1.0"),
                config["egress"]["image"],
            )
        except LaunchError:
            raise
        except (ImportError, OSError, ValueError, KeyError, TypeError):
            # Validation errors may include submitted secrets; never print them.
            raise LaunchError(
                "配置读取失败，请检查 backend/.env 和 data/opensandbox.toml。"
            ) from None

    def start(self) -> None:
        self.preflight()
        state = self.load_state()
        started: list[tuple[Service, dict]] = []
        try:
            for service in self.services:
                record = state.get(service.name)
                if record and not self.is_owned(record):
                    del state[service.name]
                    self.save_state(state)
                status = self.probe(service)
                if status == "ready":
                    label = "本脚本管理" if service.name in state else "外部启动，仅复用"
                    print(f"{service.name}: 已就绪（{label}）", flush=True)
                    continue
                if status == "occupied":
                    raise LaunchError(
                        f"端口 {service.port} 被占用，且不是已就绪的 {service.name}；"
                        "未结束占用进程。"
                    )
                if service.name in state:
                    raise LaunchError(
                        f"{service.name} 进程仍在运行但未就绪，请检查日志或先执行 stop。"
                    )
                print(f"启动 {service.name}…", flush=True)
                record = self.spawn(service)
                started.append((service, record))
                state[service.name] = record
                self.save_state(state)
                deadline = time.monotonic() + 90
                while True:
                    if not self.is_owned(record):
                        raise LaunchError(
                            f"{service.name} 已退出，"
                            f"请查看 {self.log_dir / (service.name + '.log')}。"
                        )
                    if self.probe(service) == "ready":
                        break
                    if time.monotonic() >= deadline:
                        raise LaunchError(f"{service.name} 就绪超时，请查看日志。")
                    time.sleep(0.2)
                print(f"{service.name}: 已就绪", flush=True)
        except BaseException:
            for service, record in reversed(started):
                if self.is_owned(record) and not self.stop_record(record):
                    print(
                        f"{service.name} 尚未退出，保留依赖服务以便完成清理。",
                        file=sys.stderr,
                    )
                    break
                state.pop(service.name, None)
                self.save_state(state)
            raise
        print(f"\n网页：http://127.0.0.1:5173/\n日志：{self.log_dir}\n停止：./start.sh stop")

    def stop(self) -> None:
        state = self.load_state()
        for service in reversed(self.services):
            record = state.get(service.name)
            if record is None:
                if self.probe(service) != "down":
                    print(f"{service.name}: 外部启动，本脚本不停止。")
                continue
            if not self.is_owned(record):
                print(f"{service.name}: 原进程已退出，移除过期记录。")
            else:
                print(f"停止 {service.name}…", flush=True)
                if not self.stop_record(record):
                    raise LaunchError(
                        f"{service.name} 尚未退出；保留其依赖服务，请检查日志后重试 stop。"
                    )
            del state[service.name]
            self.save_state(state)
        print("已停止本脚本管理的服务；会话、文件和 Docker 引擎保留。")

    def status(self) -> None:
        state = self.load_state()
        for service in self.services:
            status = self.probe(service)
            managed = service.name in state and self.is_owned(state[service.name])
            label = {
                "ready": "运行中",
                "occupied": "端口占用 / 未就绪",
                "down": "未启动",
            }[status]
            print(
                f"{service.name:12} {service.port}  {label}"
                + ("（本脚本管理）" if managed else "（外部启动）" if status != "down" else "")
            )


@contextmanager
def control_lock(controller: Controller):
    with (controller.runtime_dir / "control.lock").open("a") as lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise LaunchError("另一个启动/停止操作正在进行，请稍后重试。") from None
        try:
            yield
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def serve(name: str, token: str) -> int:
    # A stable Python group leader prevents uv/npm execs from invalidating the
    # recorded identity. SIGTERM is delivered to its whole group, including the
    # real service; wait for graceful child shutdown before the leader exits.
    stopping = False

    def stop_requested(*_):
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, stop_requested)
    signal.signal(signal.SIGINT, stop_requested)
    service = next(item for item in services_for(ROOT) if item.name == name)
    if stopping:
        return 143
    child = subprocess.Popen(
        service.command,
        cwd=service.cwd,
        env=service_environment(name),
        stdin=subprocess.DEVNULL,
    )
    if stopping and child.poll() is None:
        child.terminate()
    code = child.wait()
    # uv/npm may exit before their child finishes shutting down. Keep the stable
    # group leader alive until all descendants in this group have actually exited.
    while group_has_children(os.getpgrp()):
        time.sleep(0.2)
    return code


def group_has_children(pgid: int) -> bool:
    result = subprocess.run(
        ["ps", "-axo", "pgid=,pid=,stat="], capture_output=True, text=True, check=False
    )
    if result.returncode:
        return True
    for line in result.stdout.splitlines():
        fields = line.split()
        if (
            len(fields) >= 3
            and fields[0] == str(pgid)
            and fields[1] != str(os.getpid())
            and not fields[2].startswith("Z")
        ):
            # The short-lived ps process itself shares the group; it is already
            # reaped when subprocess.run returns and must not prevent shutdown.
            try:
                os.kill(int(fields[1]), 0)
            except ProcessLookupError:
                continue
            return True
    return False


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="初始化、启动、停止和查看 R-Agent 本地服务")
    parser.add_argument(
        "action",
        nargs="?",
        default="start",
        choices=["init", "start", "stop", "status", "logs", "_serve"],
    )
    parser.add_argument("service", nargs="?", choices=NAMES)
    parser.add_argument("token", nargs="?")
    args = parser.parse_args(argv)
    if args.action == "_serve":
        if args.service is None or args.token is None:
            parser.error("_serve requires service and token")
        return serve(args.service, args.token)
    if args.token is not None or (args.service is not None and args.action != "logs"):
        parser.error("只有 logs 命令可以指定单个服务")
    try:
        controller = Controller(ROOT)
        if args.action == "logs":
            names = [args.service] if args.service else list(NAMES)
            paths = [
                str(controller.log_dir / f"{name}.log")
                for name in names
                if (controller.log_dir / f"{name}.log").exists()
            ]
            if not paths:
                print(f"暂无日志。日志目录：{controller.log_dir}")
                return 0
            return subprocess.call(["tail", "-n", "60", "-f", *paths])
        with control_lock(controller):
            getattr(controller, args.action)()
        return 0
    except KeyboardInterrupt:
        print("\n操作已取消。", file=sys.stderr)
        return 130
    except LaunchError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1
    except Exception:  # noqa: BLE001 - raw configuration/process errors may contain credentials.
        print("错误：服务管理失败，请检查权限、配置和日志。", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
