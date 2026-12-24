# R-Agent

[简体中文](README.md) · [English](README_EN.md)

[![MIT License](https://img.shields.io/badge/license-MIT-147D64)](LICENSE)
[![Python 3.12+](https://img.shields.io/badge/Python-3.12%2B-366B96)](backend/pyproject.toml)
[![Node.js 22.12+](https://img.shields.io/badge/Node.js-22.12%2B-477A36)](frontend/package.json)

**在自己的电脑上运行 AI Agent，查看它读了哪些文件、调用了哪些工具，并在每次外部工具执行前决定是否放行。**

R-Agent 使用 React + TypeScript 构建界面，以 FastAPI 驱动 Agent 执行，通过 SQLite 保存会话、配置和运行事件。你可以接入自己的模型服务，按会话选择工具与 Skill，查看每一步执行结果，并在刷新页面后继续查看正在进行的任务。

[无密钥体验](#无密钥体验) · [快速开始](#快速开始) · [项目架构](#项目架构) · [路线图](#路线图) · [贡献指南](CONTRIBUTING.md) · [安全政策](SECURITY.md)

> 适用于本地单用户环境。请只监听本机地址。使用远程模型时，消息、选中的上下文和工具输出可能发给服务商。请先用合成数据试用。

![R-Agent 工作台与执行轨迹](frontend/docs/workspace-overview.png)

*当前版本工作台实拍：会话、上下文用量与执行轨迹。使用独立演示会话和本地模拟模型。*

## 核心能力

| 能力 | 说明 |
| --- | --- |
| 多模型接入 | 支持 OpenAI Chat Completions、OpenAI Responses 和 Anthropic Messages 协议；在网页配置模型、凭据、上下文窗口并测试连接 |
| Agent 工具循环 | 可限制轮数、工具调用次数、执行时长和累计 Token。遇到连续故障或重复无进展的读取会停止，并保留已确认结果 |
| 持久化会话 | 会话搜索、置顶、归档、自动标题、Markdown / JSON 导出；支持编辑问题、重新生成并保留历史版本 |
| 流式输出与恢复 | 通过 SSE 展示流式回复和执行事件；断线后按游标续传，刷新页面不会重新执行已完成的工具 |
| 文件与 OCR | 上传附件后按需读取 UTF-8 文本、DOCX、PDF、XLSX、PPTX；通过 PaddleOCR 识别图片和扫描 PDF |
| MCP 扩展 | 管理、测试和批量导入 MCP 服务，支持 stdio、Streamable HTTP、SSE；外部工具调用前逐次确认 |
| Skill 按需加载 | 导入 `SKILL.md` 或单个 Skill 的 ZIP 包，按会话选择；先提供目录，再按需读取说明与参考文件 |
| 系统提示词 | 设置全局默认，也可为当前会话单独配置；保存后持久保留，从下一次运行生效 |
| 上下文管理 | 大结果先看预览，按需分页或检索原文。接近已知窗口上限时可自动摘要，完整历史仍可查看 |
| 服务诊断 | 在网页检查数据库、Docker、工具镜像与 OpenSandbox 状态，查看具体处理建议 |

适合用来搭建个人 AI 工作台、阅读和整理文档、验证 MCP 与 Skill 工作流，以及观察 Agent 的执行过程。模型、工具和 Skill 可分别配置，无需为每个工作流单独开发聊天界面。

## 项目架构

```mermaid
flowchart TD
    UI[React 网页工作台] -->|HTTP / SSE| API[FastAPI API]
    API --> Agent[Agent 执行与上下文管理]
    API --> DB[(SQLite)]
    Agent --> DB
    Agent --> Models[模型协议适配器]
    Models --> Egress[地址与凭据检查]
    Egress --> Provider[配置的模型服务]
    Agent --> Files[内置文件与 OCR 工具]
    Files --> Sandbox[OpenSandbox / Docker]
    Sandbox -->|只读挂载| Workspace[当前会话工作区]
    Agent --> Approval[单次调用确认]
    Approval --> MCP[MCP 服务]
    Agent --> Skills[Skill 说明与资源]
```

后端统一处理消息、工具调用和运行事件，不同模型协议通过适配器接入。一次任务对应一个 Run，提交时冻结模型、工具、Skill 与提示词配置；修改设置用于后续任务。

内置文件和 OCR 工具在 Docker 沙箱内执行，每个会话有独立文件目录。MCP 使用独立的连接与执行机制，不包含在这个文件沙箱里。

## 无密钥体验

在 macOS 或 Linux 上安装 Python 3.12+、uv、Node.js 22.12+ 和 npm。
从 GitHub 的 **Code → Download ZIP** 下载并解压源码，或使用 **Code → HTTPS** 中的地址克隆仓库。项目根目录中应有 `start.sh`。

在项目根目录打开两个终端。第一个终端启动内存数据库和模拟模型。

```bash
uv sync --project backend --locked
backend/.venv/bin/python frontend/tests/mock_backend.py
```

第二个终端启动网页。

```bash
cd frontend
npm ci
API_PROXY_TARGET=http://127.0.0.1:8001 npm run dev
```

打开 [本地工作台](http://127.0.0.1:5173)，选择 `local-test`，启用 `echo` 并发送「展示工具执行步骤」。右侧应出现一次工具调用和两步执行记录。刷新页面后记录仍在，停止模拟后端后内存记录清空。这个示例无需 Docker，两个终端均可按 Ctrl+C 停止。

## 快速开始

### 1. 准备环境

当前开发启动流程面向 macOS / Linux，需要：

| 依赖 | 要求 |
| --- | --- |
| Python | 3.12 或更高版本 |
| uv | 管理 Python 环境、依赖和 OpenSandbox Server |
| Node.js / npm | Node.js 22.12 或更高版本 |
| Docker | Docker Engine 或 Docker Desktop，能够运行本地容器 |
| lsof | 启动脚本用于检查端口与进程 |

完整启动会运行前端、后端和 OpenSandbox。首次构建工具镜像需要下载依赖和 OCR 模型，请预留时间与磁盘空间。

### 2. 初始化配置

按[无密钥体验](#无密钥体验)开头的说明取得源码，进入项目根目录。如果模拟服务仍在运行，请先停止。

```bash
./start.sh init
```

初始化会准备缺失的 Python 环境，生成 `backend/.env` 与 `backend/data/opensandbox.toml`，
为两侧填写同一个随机 Key，并建立只允许会话工作区的路径白名单。新配置权限为 `0600`，
密钥不显示在终端。全新安装默认使用 `backend/workspace/`；macOS 上需允许 Docker Desktop 共享该目录。

重复运行会保留已有密钥与自定义设置，只补齐缺失配置。已有两侧密钥或路径冲突时会停止并提示处理，
不会自动覆盖。初始化不启动 Docker 或服务，也不调用模型；如果初始化写入被中断，可重新运行同一命令。

OpenSandbox Key 用于后端连接本地沙箱服务，与大模型 API Key 分开配置。详细设置和手动启动方式见 [沙箱说明](backend/sandbox/README.md)。

### 3. 启动服务

在项目根目录执行：

```bash
./start.sh
```

启动脚本会检查配置，准备缺失的前端依赖与 Docker 镜像，依次等待三个服务就绪。macOS 上 Docker 未运行时，会尝试启动 Docker Desktop。

| 服务 | 本地地址 |
| --- | --- |
| 网页工作台 | [http://127.0.0.1:5173](http://127.0.0.1:5173) |
| 后端健康检查 | [http://127.0.0.1:8000/health](http://127.0.0.1:8000/health) |
| API 文档 | [http://127.0.0.1:8000/docs](http://127.0.0.1:8000/docs) |
| OpenSandbox Server | `http://127.0.0.1:8080` |

常用管理命令：

```bash
./start.sh status        # 查看服务状态
./start.sh logs backend  # 查看后端日志；也可指定 frontend / opensandbox
./start.sh stop          # 停止本脚本启动的服务，保留会话和文件
```

日志与服务状态保存在 `backend/data/dev-services/`。启动器固定使用 `5173`、`8000` 和 `8080` 端口。

### 4. 配置模型，开始对话

1. 打开网页，在侧栏进入 **模型配置**。
2. 新增模型，填写协议、真实模型 ID、API 基础地址和认证信息；先测试连接，再保存。工具任务需要选择支持工具调用的模型。
3. 新建会话，在 **提示词设置** 中配置全局默认或当前会话指令。
4. 按需上传附件、选择工具或 Skill，然后发送任务。
5. 在执行详情查看过程；遇到 MCP 调用时，核对工具名与完整参数，再决定允许或拒绝。

首次使用无需手动创建 `models.json`，模型可直接通过网页配置。连接测试会实际请求你配置的模型服务。模型服务的协议兼容性与功能支持仍以实际测试为准。

模型服务默认使用公网 HTTPS。修改 API 地址或协议后，需重新填写或清除密钥。若在网页添加本机模型，请先在 `backend/.env` 配置允许的基础地址，例如 `R_AGENT_LOCAL_MODEL_URLS=["http://127.0.0.1:11434/v1"]`，然后重启后端。HTTP 仅用于无需密钥的本机服务。详见[模型配置](backend/README.md#模型配置)。

若只想体验界面和工具流程，可使用不需要模型密钥的 [本地模拟后端](frontend/README.md#无密钥联调与浏览器-qa)。模拟回复仅用于验证交互，不代表真实模型效果。

### 5. 验证工具能力与设置任务预算

在 **管理模型 → 连接测试选项** 勾选 **测试工具调用和结果续接**，再点 **测试连接**。模型需要发起一次测试调用并准确读回随机值。测试最多请求模型两次，可能产生费用。测试工具不会接触真实文件或 MCP 服务。

在 **运行设置 → 单次任务预算** 中配置下一次发送或重新生成的上限。默认最多调用工具 64 次、实际执行 1800 秒，累计 Token 默认不限。等待审批和排队不计时。即使选择“不限制轮数”，这些预算仍生效。模型未返回用量时会使用估算值，实际费用以服务商账单为准。

同一次任务中，沙箱连续两次不可用会停止后续调用。对同一个文件反复得到相同结果也会停止。遇到扫描件时仍可切换到 OCR。执行轨迹会区分工具失败、未执行和结果未知，文件未能读到时聊天区也会提示。

## 提示词与执行边界

全局提示词用于选择继承的会话。取消“使用全局默认”后，可单独保存会话指令；会话提示词留空表示不添加自定义指令。每份最多 16,000 个字符，正在执行的任务继续使用原来的设置。
关闭窗口时会检查两个范围的未保存修改；可以继续编辑，或明确放弃。刷新／离开页面时也会请求浏览器提示。

![全局默认与当前会话提示词设置](frontend/docs/prompt-settings.png)

基础注入防护包括服务端固定安全规则、外部内容来源标记、Skill 目录与系统指令分离，以及摘要中的来源保留。上传的 `AGENTS.md` 或 `CLAUDE.md` 不会自动成为系统指令。

所有外部 MCP 工具调用都需要在页面逐次确认。确认绑定具体运行、工具和精确参数，只消费一次；拒绝、取消或等待超过 10 分钟时，未执行的调用不会放行。文本声称“用户已同意”不能代替确认接口。内置只读文件、OCR、echo 与 Skill 加载沿用既有权限检查。

这些措施用于降低提示词注入和越权操作的风险，不保证模型完全不受恶意内容影响。当前项目面向本地单用户，没有账户登录与多租户鉴权；模型和 MCP 凭据尚未进行静态加密，不应将数据库公开分享或直接将服务暴露到公网。stdio MCP 程序运行在宿主机，需自行信任，调用确认不等同于进程沙箱隔离。

## 数据与运行行为

- **本地保存**：默认数据库为 `backend/data/r-agent.sqlite3`，会话附件保存在配置的工作区目录。备份需要同时包含数据库和工作区文件。
- **按需发送**：对话上下文及读取到的资料会按任务需要发送给配置的模型服务；本地存储不代表所有推理都在本地完成。
- **断线恢复**：浏览器刷新或 SSE 重连只恢复记录和订阅，不重复执行已完成的工具。后端重启会处理未完成运行，不会自动重放外部操作。
- **单执行进程**：每个 SQLite 数据库仅使用一个后端进程、一个 Uvicorn worker。
- **文件只读**：内置文件工具支持阅读、检索和 OCR；不提供任意 shell、文档编辑或文件写入工具。

升级到此版本时，后端首次打开旧版数据库会先备份再迁移至 v6。工具续接所需的供应商状态单独存放在本地数据库中，不进入聊天正文、SSE、自动摘要或会话导出。请保护好数据库和备份。

## 开发与验证

开发前在项目根目录安装提交检查：

```bash
uv sync --project backend --locked
uv run --project backend pre-commit install
```

之后每次提交都会检查暂存区：拦截 `.env`、数据库和工作区文件，并用 Gitleaks 扫描密钥。
首次扫描从官方发布页下载固定版本，核验 SHA-256 后缓存到已忽略的 `backend/data/dev-tools/`；
支持 macOS / Linux 的 x64、ARM64，不需要额外安装 Go。下载失败会阻止检查通过，不会跳过扫描。
扫描输出统一隐藏密钥值；这些检查用于降低误提交风险，不能替代密钥管理。

GitHub Actions 在推送 `main`、提交 PR 或手动触发时运行后端与启动器测试、前端测试和构建，
并扫描完整 Git 历史中的密钥与私有文件路径。工作流仅使用读取权限，不需要提供模型 API Key。
本地也可以执行同样的历史检查：

```bash
uv run --project backend python scripts/check_sensitive_paths.py --history
uv run --project backend pre-commit run gitleaks-history --hook-stage manual --all-files
```

后端常规测试使用模拟模型响应与临时数据库，无需真实模型 API Key。真实 Docker / OCR 集成测试另见沙箱文档。

```bash
# 在项目根目录执行
cd backend
uv run pytest -q
uv run ruff check app tests
uv run pytest -q ../scripts/tests
uv run python -m benchmarks.agent_evals --repeat 2
```

[Agent 评测](backend/README.md#agent-评测)默认离线。脚本用合成报告验证大结果检索和注入防护，输出任务完成情况、证据、工具次数、耗时与用量。CI 同时运行协议、预算、OCR、审批和恢复测试。

在另一个终端，从项目根目录执行前端测试与构建：

```bash
cd frontend
npm ci
npm test
npm run test:ci  # 限制并发，并为完整回归设置较宽的单项超时
npm run build
```

`npm run build` 包含 TypeScript 检查，输出到 `frontend/dist/`。部署静态产物时，需要将 `/api` 同源代理到 FastAPI，并为 SSE 关闭代理缓冲；具体说明见 [前端文档](frontend/README.md#验证与构建)。

## 目录结构

```text
r-agent/
├── backend/
│   ├── app/          # API、模型适配器、Agent、工具与持久化
│   ├── sandbox/      # Docker 工具镜像、OpenSandbox 配置与 OCR
│   ├── tests/        # 协议、执行、安全与持久化测试
│   └── docs/         # 会话与运行设计
├── frontend/
│   ├── src/          # React 工作台、配置页面与事件处理
│   ├── tests/        # 本地模拟后端与浏览器验证支持
│   └── docs/         # 界面预览
├── scripts/          # 本地服务启动器及其测试
└── start.sh          # 一键启动、状态查询、日志与停止入口
```

## 文档

| 文档 | 内容 |
| --- | --- |
| [前端工作台](frontend/README.md) | 界面功能、模型配置、MCP / Skill 管理、无密钥体验与构建 |
| [后端与 API](backend/README.md) | 模型协议、配置、会话与 Run 契约、工具执行、持久化与安全边界 |
| [OpenSandbox 环境](backend/sandbox/README.md) | Docker 镜像、沙箱配置、手动启动、集成验证与故障排查 |
| [OCR 工具](backend/sandbox/OCR.md) | PaddleOCR 配置、分页、资源限制与测试 |
| [会话与运行设计](backend/docs/session-run-design.md) | 数据结构、状态流转与事件设计 |

## 路线图

以下是后续候选方向，欢迎在 Issue 中提供具体使用场景。

- **可复现评测**。增加跨协议工具续接、上下文压缩和异常恢复的离线样例，比较不同配置的结果与消耗。
- **本地凭据保护**。探索系统钥匙串集成，减少数据库中长期保存的密钥。
- **上手体验**。补充本机模型配置与排障示例，逐步完善英文界面。

## 参与项目

查看[贡献指南](CONTRIBUTING.md)、[行为准则](CODE_OF_CONDUCT.md)和[更新记录](CHANGELOG.md)。普通问题欢迎使用中文或英文提交。涉及漏洞、凭据或个人信息时，请先读[安全政策](SECURITY.md)，避免在公开 Issue 中披露细节。

## 许可证

R-Agent 的原创代码与文档采用 [MIT 许可证](LICENSE)。第三方依赖、容器镜像、模型权重和外部服务各自适用其原有许可或条款，详见[第三方组件说明](THIRD_PARTY.md)。
