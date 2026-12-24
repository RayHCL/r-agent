# OpenSandbox Docker 工具运行环境

R-Agent 的 `list_files`、`read_file`、`search_text` 和 `ocr_file` 通过 OpenSandbox Python SDK，在 Docker 沙箱中的固定 Python worker 内执行。生产应用没有宿主文件工具回退：OpenSandbox 不可用时返回结构化工具错误。

`read_file` 支持 UTF-8 文本和 DOCX/PDF/XLSX/PPTX 按需解析。PDF 依赖固定版本 `pypdf==7.4.2`；Office 文件在内存内读取受限 XML 部件，不解压写入工作区，不执行公式、宏或外部关系。更新 worker 后需重新执行下方 `docker build`，已有旧镜像不会因后端重启自动更新。解析范围与分页契约见[后端文件工具说明](../README.md#内置文件工具与工作目录)。

每个会话的文件保存在 `R_AGENT_WORKSPACE_ROOT/sessions/<owner 的 SHA-256>/<session_id>/`。服务端创建并选择目录，模型只提交相对路径，不能指定挂载位置。一个 Run 在第一次文件工具调用时创建沙箱，后续调用复用该沙箱；租期不足以完成下一次调用时，先释放旧容器并创建新容器。Run 完成、停止或失败后释放容器。会话目录独立保留，下次 Run 重新挂载同一目录。

这些工具不会修改会话文件，所以会话目录以只读方式挂载到容器 `/workspace`。聊天输入框的附件按钮可把文件上传到对应会话目录的 `uploads/` 下，也可由开发者放入测试文件；Agent 没有写文件工具。上传限制及 API 见[聊天附件说明](../README.md#聊天附件)。目录持久化不等于保存进程内存，容器内 `/workspace` 之外的临时文件也不保留。

OCR 的安装、配置、分页、限制及快照机制见 [PaddleOCR 工具说明](OCR.md)。

## 本机启动

在项目根目录执行一键启动，三个服务会在后台运行：

```bash
./start.sh init
./start.sh
./start.sh status
./start.sh logs backend
./start.sh stop
```

网页地址是 `http://127.0.0.1:5173`。日志和进程状态保存在 `backend/data/dev-services/`；`logs` 后可指定 `opensandbox`、`backend` 或 `frontend`。

首次使用前需安装 uv、Python 3.12+、Node.js 22.12+ 和 Docker。`./start.sh init` 会自动生成缺失的后端 `.env`、`backend/data/opensandbox.toml`、匹配的随机 API Key 和会话工作区白名单；密钥不回显，新配置权限为 `0600`。重复初始化保留已有密钥和设置；如果两侧配置冲突，会停止并提示手动核对。初始化不启动 Docker 或服务。后续启动时，缺少 Python 环境、前端依赖或所需镜像会自动准备；macOS 上 Docker 未运行时会尝试打开 Docker Desktop。

启动器会将当前 Docker context 的 socket/TCP 地址和 TLS 证书传给 OpenSandbox Python SDK，使预检、镜像操作和运行时访问同一 daemon。显式设置 `DOCKER_HOST` 且未设置 `DOCKER_CONTEXT` 时保留现有连接配置；两者同时存在时遵循 Docker CLI 的 context 优先规则。SSH context 暂不支持，启动器会给出配置提示。

本地 Unix socket 的启动预检使用引擎 `GET /_ping`。Docker Desktop 停止虚拟机时仍可能从缓存返回 `docker info` 和镜像列表，这些结果不能证明引擎就绪。若构建停滞且 `docker desktop status` 为 `stopped`，可执行 `docker desktop restart --timeout 90` 恢复，再确认 `docker image inspect r-agent-tools:latest` 正常后重试。

一键启动还会把当前 Unix socket 配置给后端，每次创建沙箱前先通过 `/_ping` 唤醒并等待 Docker 就绪，避免空闲后省资源模式的镜像缓存误报“镜像不存在”。等待受沙箱就绪超时限制；尚未发出创建请求时，失败会报告 Docker 未就绪，不会误报终止未确认。手动运行本机后端时可设置 `R_AGENT_OPENSANDBOX_DOCKER_SOCKET` 为 Docker context 的绝对 socket 路径；远程 OpenSandbox 不设置此项。该 socket 仅供后端就绪检查，不会挂载进工具容器。

OCR 镜像固定使用 Pillow 13.0.0，以修复 BMP RLE 解码的内存放大问题；图片解码只启用 PNG/JPEG/WebP/BMP 插件。更新后须重新构建镜像，重启后端不会更新已有镜像。像素和容器内存限制继续生效。

脚本固定使用本机 `8080 / 8000 / 5173` 端口，按 OpenSandbox、后端、前端的顺序等待服务就绪。已就绪的外部服务会显示“外部启动，仅复用”；`stop` 只停止本脚本启动的服务，并按相反顺序等待退出，保留 Docker 引擎、会话数据库和文件。启动中失败会清理本次启动的服务。`logs` 持续显示日志，按 Ctrl+C 只退出日志查看。

前端子进程统一使用本地后端和 `/api`，不会修改前端 `.env`；后端和 OpenSandbox 的密钥不会注入前端子进程。

下面保留各服务的手动启动方式。

以下命令在 `backend` 目录执行。需要 Python 3.12+、uv，以及已运行的 Docker Engine / Docker Desktop。FastAPI、OpenSandbox Server 和 Docker daemon 使用同一主机上的工作区路径；macOS Docker Desktop 要允许共享该目录。

```sh
docker info
uv sync
docker build -f sandbox/Dockerfile -t r-agent-tools:latest .
docker pull opensandbox/execd:v1.1.0
docker pull opensandbox/egress:v1.1.7
```

生成仅本机可读的 OpenSandbox 配置，并把同一个随机 API Key 写入当前终端环境。`data/` 已被 Git 忽略；不要把生成的配置提交到仓库。

```sh
export R_AGENT_WORKSPACE_ROOT="$PWD/workspace"
export R_AGENT_OPENSANDBOX_URL='http://127.0.0.1:8080'
export R_AGENT_OPENSANDBOX_IMAGE='r-agent-tools:latest'
export R_AGENT_OPENSANDBOX_API_KEY="$(uv run python -c 'import secrets; print(secrets.token_hex(32))')"
uv run python - <<'PY'
import json
import os
from pathlib import Path

root = Path(os.environ["R_AGENT_WORKSPACE_ROOT"]).expanduser().resolve()
root.mkdir(parents=True, exist_ok=True)
text = Path("sandbox/opensandbox.example.toml").read_text()
text = text.replace('"REPLACE_WITH_RANDOM_SERVER_KEY"', json.dumps(os.environ["R_AGENT_OPENSANDBOX_API_KEY"]))
text = text.replace('"/ABSOLUTE/PATH/TO/WORKSPACE"', json.dumps(str(root)))
target = Path("data/opensandbox.toml")
target.parent.mkdir(parents=True, exist_ok=True)
fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
os.fchmod(fd, 0o600)
with os.fdopen(fd, "w") as stream:
    stream.write(text)
PY
```

使用独立工具环境运行 OpenSandbox Server。终端保持运行：

```sh
NO_PROXY=localhost,127.0.0.1,::1 uvx --from opensandbox-server==1.1.1 opensandbox-server --config "$PWD/data/opensandbox.toml"
```

在另一个终端启动后端；从生成配置读取同一个 Key，不把 Key 打印到终端：

```sh
export R_AGENT_WORKSPACE_ROOT="$PWD/workspace"
export R_AGENT_OPENSANDBOX_URL='http://127.0.0.1:8080'
export R_AGENT_OPENSANDBOX_IMAGE='r-agent-tools:latest'
export R_AGENT_OPENSANDBOX_API_KEY="$(uv run python -c 'import tomllib; from pathlib import Path; print(tomllib.loads(Path("data/opensandbox.toml").read_text())["server"]["api_key"])')"
NO_PROXY=localhost,127.0.0.1,::1 uv run uvicorn app.main:app --host 127.0.0.1 --port 8000 --workers 1
```

如果 8000 已有旧后端运行，先停止旧进程再执行启动命令。前端继续使用原来的 `/api` 和 SSE 接口。OpenSandbox 服务有自己的端口与认证 Key，和大模型的 API 地址、API Key 是两套配置。

## 配置与运行行为

执行详情展示沙箱的创建中、运行中、释放中、已释放、创建失败或状态未确认，以及沙箱 ID 和从开始创建到释放的总耗时。同一 Run 更换过期容器时，各次创建分别保留记录。状态来自后端 `sandbox.status` 事件，与 Run 一起持久化；刷新、重连和历史回放不会创建容器。只有清理确认成功才记录已释放，清理失败或执行进程意外退出显示状态未确认。较早的 Run 没有这些事件时，界面显示暂无状态记录，不推断容器已删除。事件不包含宿主路径、连接地址或密钥。

| 环境变量 | 默认值 | 用途 |
|---|---|---|
| `R_AGENT_WORKSPACE_ROOT` | `workspace` | 所有会话工作区的宿主父目录 |
| `R_AGENT_OPENSANDBOX_URL` | `http://127.0.0.1:8080` | OpenSandbox Server 地址 |
| `R_AGENT_OPENSANDBOX_API_KEY` | 无 | OpenSandbox Server 的认证 Key |
| `R_AGENT_OPENSANDBOX_IMAGE` | `r-agent-tools:latest` | 包含文件 worker 的本地镜像 |
| `R_AGENT_OPENSANDBOX_TIMEOUT_SECONDS` | `300` | 沙箱租期，不是 Agent 迭代轮数限制 |
| `R_AGENT_OPENSANDBOX_REQUEST_TIMEOUT_SECONDS` | `15` | SDK 请求超时 |
| `R_AGENT_OPENSANDBOX_READY_TIMEOUT_SECONDS` | `30` | 沙箱就绪等待时间 |
| `R_AGENT_OPENSANDBOX_TOOL_TIMEOUT_SECONDS` | `20` | 单个 worker 命令执行超时 |

主动停止会取消当前工具并清理执行沙箱，确认清理后才发布 Run 终态；工作区目录仍保留。无法确认沙箱清理时，将 Run 标记为 `interrupted` 并报告 `sandbox_cleanup_failed`，立即停止同批后续工具和后续模型轮次。创建过程发生故障时，额外通过记录的沙箱 ID 或 Run 元数据查询清理；无法确认创建结果时也不会报告停止成功。SSE 断开或重新订阅不会创建新沙箱，也不会重复执行工具。

新会话立即创建独立目录；升级前的旧会话在首次执行时创建目录。旧的共享工作区文件不会自动复制给所有会话，避免把历史文件暴露给不相关会话。归档会话不删除其工作区；备份时需要同时备份 SQLite 和工作区目录。

Run 快照保存工具与沙箱配置和工作区定位，不保存 API Key，也不复制工作区文件内容。正在执行的 Run 使用已冻结的配置；排队的 Run 在配置不再匹配时拒绝执行。

## 验证

常规测试不需要 Docker；沙箱适配器测试也覆盖真实 SDK 的 HTTP 协议。启动上述服务后，可另外运行真实 Docker 集成测试（读取 `data/opensandbox.toml`，创建并清理自己的测试目录，不调用真实大模型）：

```sh
uv run pytest -q
R_AGENT_TEST_OPENSANDBOX=1 uv run pytest -q tests/test_opensandbox_live.py
```

真实测试覆盖三个工具、会话隔离、跨 Run/后端重启文件保留、SSE 回放不执行、主动停止长命令，并通过服务端查询确认容器已删除后才接受 Run 终态。

## 部署边界与排查

- `allowed_host_paths` 必须显式限制到工作区父目录。当前客户端只挂载一个会话目录，不挂载父目录、SQLite、模型配置或 Docker socket。
- 示例配置只在 `127.0.0.1` 发布 Server 和容器端口。SDK 使用 Server 代理访问 execd；`resolve_internal=false` 让 macOS 主机通过 Docker 发布端口访问容器。
- 启动 Server 和 FastAPI 时都要保留上述 `NO_PROXY`。macOS 的 Python HTTP 客户端可能从系统设置继承代理，即使终端没有设置 `HTTP_PROXY`；若只有 Server 代理路径返回 502、直接访问映射端口成功，先检查 Server 自己的代理环境，而不只检查 SDK 客户端。
- 这里使用 Docker 容器隔离，没有启用 microVM。文件 worker 请求默认拒绝出站访问，Server 配置使用 `dns+nft` egress sidecar 执行网络策略；删除示例的 `[egress]` 配置会导致沙箱创建失败。开放外网访问属于后续工具能力设计，需要同时审查应用策略和 Server 配置。
- `host.path` 指的是 **Docker daemon 所在主机** 的绝对路径。当前版本假定它和 FastAPI 可见的目录一致。远端 Docker 或远端 OpenSandbox 不能直接使用开发机路径；需先部署共享存储/一致路径，并验证目录和权限，再修改连接地址。
- `echo` 仍是无文件访问的内存工具；MCP 服务及 Skill 资源读取保留原执行机制，内置文件工具与 OCR 在沙箱中执行。不要把本次接入理解为 MCP 进程也已进入沙箱。
- 出现连接错误时先检查 `docker info`、Server 是否监听 8080，以及两侧 API Key 是否一致。出现挂载错误时检查目录绝对路径、Server 白名单和 Docker Desktop 文件共享。镜像不存在时重新运行构建命令，worker 代码修改后也需重新构建。
- 当前固定 `opensandbox` SDK 1.1.x、Server 1.1.1 和 execd v1.1.0。这个 execd 版本接收字符串 `command`；适配器用 `shlex.join` 编码固定 worker 命令，工具名来自白名单，模型参数只作为 Base64 JSON 传入，不把原始参数拼接进 shell。Python `-I` 隔离导入防止工作区同名包替换 worker。
- 超时或服务崩溃可能留下尚未确认清理的容器。应用会尽力清理，有限租期作为残留资源回收边界；不能把 TTL 到期前的容器视作已确认停止。

官方参考：[Server 配置](https://github.com/opensandbox-group/OpenSandbox/blob/main/server/configuration.md)、[Python SDK](https://github.com/opensandbox-group/OpenSandbox/blob/main/docs/sdks/python.md)、[Docker 配置示例](https://github.com/opensandbox-group/OpenSandbox/blob/main/server/opensandbox_server/examples/example.config.toml)。
