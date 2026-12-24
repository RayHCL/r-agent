# R-Agent 后端

FastAPI 模型网关与 Agent 执行层：React 使用统一输入输出契约，由适配器转换成模型供应商协议。支持单轮模型调用、多轮 Agent 工具执行，以及基于 SQLite 的会话持久化、SSE 重连和主动停止。

```text
React
  ├─ POST /api/chat              → 单轮模型调试 → JSON / 模型 SSE
  └─ /api/sessions + /api/runs    → 独立 Agent 任务 → SQLite 消息 / 运行 / 事件
                                               ↓
                                    GET /api/runs/{id}/events
                                    SSE 实时订阅与历史回放
```

| 协议配置 | 上游接口 | 说明 |
| --- | --- | --- |
| `openai_chat` | `/chat/completions` | OpenAI Chat Completions 及遵守该格式的兼容服务 |
| `openai_responses` | `/responses` | 无状态 Responses 调用，发送 `store=false` |
| `anthropic_messages` | `/messages` | Anthropic Messages 文本及客户端函数工具 |

协议兼容不代表每个模型支持相同参数。能力由服务端配置，并在发起上游请求前检查。

## 启动

在项目根目录执行一键启动，三个服务会在后台运行：

```bash
./start.sh init
./start.sh
./start.sh status
./start.sh logs backend
./start.sh stop
```

网页地址是 `http://127.0.0.1:5173`。日志和进程状态保存在 `backend/data/dev-services/`；`logs` 后可指定 `opensandbox`、`backend` 或 `frontend`。

首次使用前需安装 uv、Python 3.12+、Node.js 22.12+ 和 Docker。先运行 `./start.sh init` 自动准备后端 `.env`、OpenSandbox 配置、匹配的随机 API Key 和工作区白名单；密钥不回显，新配置权限为 `0600`。初始化保留已有密钥和设置，只补齐缺失内容；配置冲突时会报错，不自动覆盖。也可按沙箱说明手动配置。缺少 Python 环境、前端依赖或所需镜像时会自动准备；macOS 上 Docker 未运行时会尝试打开 Docker Desktop。

脚本固定使用本机 `8080 / 8000 / 5173` 端口，按 OpenSandbox、后端、前端的顺序等待服务就绪。已就绪的外部服务会显示“外部启动，仅复用”；`stop` 只停止本脚本启动的服务，并按相反顺序等待退出，保留 Docker 引擎、会话数据库和文件。启动中失败会清理本次启动的服务。`logs` 持续显示日志，按 Ctrl+C 只退出日志查看。

前端子进程统一使用本地后端和 `/api`，不会修改前端 `.env`；后端和 OpenSandbox 的密钥不会注入前端子进程。

下面保留各服务的手动启动方式。

需要 Python 3.12+ 和 [uv](https://docs.astral.sh/uv/)。在项目根目录执行：

```bash
cd backend
uv sync
cp .env.example .env
cp models.example.json models.json
```

编辑 `models.json`，将 `YOUR_OPENAI_MODEL_ID`、`YOUR_ANTHROPIC_MODEL_ID` 换成账户可用的模型 ID；只保留需要的配置。在 `.env` 填入对应 API 密钥，然后启动：

```bash
uv run uvicorn app.main:app --workers 1 --host 127.0.0.1 --env-file .env
```

`.env` 和 `models.json` 已被 Git 忽略。`--env-file .env` 必须保留，或提前将配置和密钥导出为进程环境变量。修改模型配置后重启服务。

每个数据库只运行一个执行进程、一个 Uvicorn worker。启动时持有数据库旁的 `.lock` 文件锁，第二个实例不能同时接管该数据库。开发时可将 `--workers 1` 换成 `--reload`；代码重载同样会中断已开始的 Run，并按下文的重启规则记录状态。当前文件锁使用 `fcntl`，运行环境为 macOS/Linux。

| 地址 | 用途 |
| --- | --- |
| `GET /health` | 进程健康检查，返回 `{"status":"ok"}`；不探测模型服务 |
| `GET /api/models` | 查询模型别名、协议、能力和配置可用状态 |
| `POST /api/chat` | 单次模型生成，支持 JSON 或 SSE |
| `GET /api/tools` | 查询服务端已注册工具的名称、描述和参数定义 |
| `/api/sessions` | 创建、查询、改名和归档持久化会话 |
| `/api/sessions/{session_id}/runs` | 创建与查询会话中的独立 Agent 运行 |
| `POST /api/sessions/{session_id}/context-usage` | 估算完整会话当前上下文用量，不发起模型调用 |
| `GET /api/runs/{run_id}/events` | SSE 订阅，支持事件游标重连 |
| `POST /api/runs/{run_id}/cancel` | 主动停止运行，重复调用不重复写终态 |
| `/docs` | Swagger UI，可交互查看输入输出模型 |
| `/openapi.json` | OpenAPI 文档，包含 SSE 事件的联合类型 |

默认监听 `http://127.0.0.1:8000`；默认允许 React 开发地址 `http://localhost:5173` 和 `http://127.0.0.1:5173` 跨域访问。

React 工作台位于 `frontend/`。后端启动后，在另一个终端从项目根目录执行 `cd frontend`、`npm ci`、`npm run dev`，访问 `http://127.0.0.1:5173`；Vite 默认将统一 `/api` 请求代理到本后端的 8000 端口。前端支持会话管理、流式聊天、步骤和工具展示、主动停止及断线重连。完整配置、构建与无密钥联调方式见 [前端说明](../frontend/README.md)。

## 系统提示词与基础注入防护

侧栏 **提示词设置**（或 **运行设置 → 系统提示词**）支持全局默认与会话覆盖。
全局默认用于所有选择继承的会话；取消“使用全局默认”后，可单独保存当前会话的指令。
每份提示词最多 16,000 个 Unicode 字符，保存到 SQLite，刷新和重启后保留。
会话值为 `null` 时继承全局，空字符串表示不添加自定义指令。
修改从下一次 Run 生效，已入队和正在运行的任务使用提交时冻结的自定义提示词；
重复提交同一幂等请求不会重新读取提示词。上下文估算包含固定安全规则、自定义提示词、
Skill 目录和工具结果的来源标记。这里是网页管理的持久指令，不会自动读取上传文件中的
`AGENTS.md` 或 `CLAUDE.md` 作为系统指令。

接口：`GET /api/settings/prompt` 和 `PUT /api/settings/prompt` 读取／保存
`{"system_prompt":"…"}`；`POST /api/sessions`、`PATCH /api/sessions/{id}` 接受
`system_prompt: string | null`。全局默认修改也会影响既有的继承会话的下一次运行。
这些设置适用于持久化 Agent；`/api/chat` 保持调用方提供完整上下文的单轮调试契约，
不使用这些设置，也不执行服务端工具，因此不能通过该接口绕过工具确认。

基础防护采用多层边界：

- 每轮 Agent 调用均添加服务端固定安全规则，自定义指令不能删除它们。
- Skill 名称和描述放入低信任目录消息，不再拼入 system 消息；正文仍按需加载。
- 文件、OCR、MCP 和 Skill 工具返回在发给模型时包入带来源和信任标签的 JSON。
  原始结果及历史记录保持原样；标签用于区分资料与指令，不是内容已经安全的证明。
- 自动摘要明确保留来源与信任级别，摘要重新进入上下文时仍被标为参考数据。
- **所有外部 MCP 工具调用逐次确认**，不信任服务自称“只读”或文本声称“已批准”。
  页面显示工具名和完整参数；允许只授权此 Run 的这个调用，拒绝会停止运行。
  内置只读文件/OCR 工具、echo 和 Skill 加载不新增确认步骤，继续执行已有白名单、
  参数校验和沙箱限制。

`GET /api/runs/{run_id}/approvals` 返回当前待确认调用；
`POST /api/runs/{run_id}/approvals/{approval_id}` 接受
`{"decision":"approved"}` 或 `{"decision":"denied"}`。
确认记录绑定运行、调用 ID、工具和精确参数并持久化，一次消费；取消、终态或重启恢复后
不能通过旧确认重放工具。等待超过 10 分钟会停止 Run，未确认的工具不执行。
等待期间 Run 仍为 running，可停止；它占用一个并发运行名额。确认接口沿用 Host、Origin
和会话所有者检查，当前应用仍是本地单用户模式。

这些措施降低提示词注入和越权操作的风险，不保证模型绝不会受恶意文本影响。
MCP 服务本身仍须可信：stdio 服务在宿主机运行，初始化／发现也可能执行其程序，
逐次工具确认不等于对 MCP 进程的沙箱隔离。真实模型的对抗测试需要另行运行；
本仓库测试主要验证上下文边界和即使模拟模型被诱导时也不能绕过工具确认。
设计参考 [OWASP 提示词注入防护指南](https://cheatsheetseries.owasp.org/cheatsheets/LLM_Prompt_Injection_Prevention_Cheat_Sheet.html)。

## 从网页管理模型

**模型配置 → 自动获取模型** 支持仅填写 Base URL 与 API Key 获取服务商返回的模型列表，然后搜索、全选并一次添加多个对话模型。已有连接可复用后端保存的密钥。默认使用 OpenAI 兼容协议，也可选择 Responses 或 Anthropic；本地无密钥服务可在连接高级设置中切换验证方式。获取列表只做读取，不逐个发起生成测试。

后端优先读取 `{base_url}/models`，支持 `has_more` / `last_id` 游标分页；对于百炼官方 `/compatible-mode/v1` 地址，若兼容列表接口返回 404、405 或 501，会使用**同一域名**的 `/api/v1/models`，按 `output.total` 和 `page_no` 读取全部页面。该兼容路径参见 [百炼模型列表接口](https://help.aliyun.com/zh/model-studio/list-models)。方舟兼容 `/models` 已在当前配置实测可用；与仅支持 Access Key 鉴权的 [基础模型管理接口](https://docs.volcengine.com/docs/ark/list-foundation-models-api?lang=zh) 不同。服务商返回目录不等于每个模型都已开通，具体调用仍受账户权限、地域与额度限制。未提供列表接口的服务会明确提示，保留手动配置入口。

`POST /api/model-discovery` 接受 `{base_url, api_key?, saved_model_id?, protocol?: "openai_chat", auth_mode?: "api_key"}`，返回 `discovery_id` 和模型信息。省略 `api_key` 可复用指定已保存模型的密钥，但必须保持地址与协议一致；更改地址后需重新输入密钥。`POST /api/model-discovery/import` 接受 `{discovery_id, model_ids}`，只导入这次发现的模型，返回新增与跳过的配置 ID。预览在后端保留 10 分钟，服务重启后需重新获取；一次最多处理 5,000 个模型、100 页和 8 MiB 响应，整次获取沿用连接测试超时。不会跟随重定向或服务商返回的任意下一页 URL。

批量添加在同一数据库事务内完成，重复提交会跳过相同地址、协议和上游模型 ID 的配置，保留已有密钥和高级设置。别名冲突会自动生成不同的本地 ID。接口明确标注的向量、图片生成及停用模型不会加入对话配置；能力未知时显示待确认，工具调用默认关闭，可手动调整。已声明的上下文窗口和工具能力会自动带入，单次输出额度继续使用应用默认策略。新增模型立即出现在聊天及自动命名的选择列表中。

侧栏 **模型配置 → 会话命名** 可以选择独立的命名模型。先在模型列表中添加并保存账户可用的小参数量文本模型，再选择它并点击 **保存命名设置**。它复用该模型的协议、地址与密钥，支持非流式模型，不要求工具调用能力，也不会切换主聊天模型。

首条消息提交后，后端立即以消息前 24 个字符生成临时名称，并在后台调用命名模型概括标题。命名任务只接收首条用户消息的前 2,000 个字符，不带工具、Skill 或完整历史；默认输出上限 128 tokens、超时 15 秒，最多同时执行 2 个命名请求。命名结果独立于 Agent Run 保存，不写入聊天消息或 Run usage。侧栏会继续同步标题，即使命名晚于聊天回复完成。失败、空输出或截断时保留临时标题，下次发送、保存命名配置或重启时可重试；手动命名不会被覆盖。启动及保存命名配置时也会处理已有消息的默认名称会话，空会话保留“新会话”。

未配置命名模型时只截取首条消息，不会自动调用主聊天模型。`GET /api/title-config` 读取配置，`PATCH /api/title-config` 保存 `{model: "模型别名" | null, max_output_tokens?: 128, timeout_seconds?: 15}`；省略额度或超时字段使用默认值，`model: null` 关闭模型命名。输出额度范围 16–4096，超时范围大于 0 且不超过 120 秒。设置保存到 SQLite 并立即生效，重启后保留；若命名模型被删除或缺少密钥，则回退到消息摘要。初始化也可使用 `R_AGENT_TITLE_MODEL`、`R_AGENT_TITLE_MAX_OUTPUT_TOKENS`、`R_AGENT_TITLE_TIMEOUT_SECONDS`，网页保存的配置优先。

会话输入框上方显示当前上下文估算 token 数和模型窗口占比，展开可查看规则与 Skill 目录、消息与工具调用、工具结果、工具定义，以及单次输出上限。页面不再要求用户配置工作预算或安全余量。当前自动管理容量预留与超限校验，**接近上限时自动总结较早上下文**，原始消息与执行事件完整保留。

持久化 Agent 的提交校验、每轮调用和 `/context-usage` 统计共用 `app/context_builder.py`。`app/context_policy.py` 负责模型能力预设及自动策略；两者不会调用外部模型做估算。

模型管理仅保留两个可选的高级覆盖项：

| 字段 | 默认值 | 含义 |
| --- | --- | --- |
| `context_window_tokens` | `null` | 自动使用已知模型预设；未知模型仍显示未知。可填写 1–100,000,000 覆盖应用侧容量校验 |
| `default_max_output_tokens` | `null` | 自动使用 Agent 输出预设；可填写 1–131072 覆盖单次输出上限，清空或 PATCH null 恢复自动 |

首个能力预设为方舟官方端点的精确模型 ID `doubao-seed-2-1-pro-260915`：窗口 1,048,576，Agent 单次输出上限 16,384。窗口及能力上限核对自 [官方模型列表](https://console.volcengine.com/ark/region:cn-beijing/docs/model-list)（2026-10-28）；16K 是应用预设，不是供应商的默认回答长度。匹配真实模型 ID、协议及官方端点，不凭前端别名、代理地址或 `ep-*` 推断容量。其他模型暂用 8K 输出预设，窗口未知时不编造容量；已知较小窗口时，自动输出预留最多取窗口的 1/8。显式覆盖值保持原值，超出可用空间时拒绝请求，不静默缩小它。

当前 `auto_v1` 策略按已知窗口的 5% 向上取整留出估算余量，可用输入 = `max(0, 窗口 - 本轮输出上限 - 余量)`。达到可用输入的 85% 提示接近上限，超过可用输入或完全没有输入空间时拦截。比例为应用的初始策略，不是供应商规定，也不保证估算覆盖真实分词误差；后续应结合实测校准。取消统一的固定 128K 工作预算，1M 模型不会在 128K 时显示超预算。

`POST /api/sessions/{session_id}/context-usage` 接受 `{model, tools: [], options?: {max_output_tokens}}`。空闲时使用所选模型、工具及会话 Skill；有活动 Run 时使用冻结的模型、容量策略、生成参数和工具/Skill 快照。后端在一次数据库事务中读取完整有效历史与活动 Run，包含附件元数据和按需读取后保存的结果，不受页面历史分页影响。未读取的文件原文、未发送草稿、流式草稿和 `context_eligible=false` 消息不计入；实际提交检查会计入本轮输入。

响应区分 `input_tokens`、`output_reserved_tokens` 和 `context_window_tokens`；`window_source` 为 `preset`、`override` 或 `unknown`，`compaction` 为 `automatic`、`compacting` 或 `compacted`，摘要生效时附带 `compressed_messages` 和 `summary`。`budget` 返回 `input_limit_tokens`、`safety_margin_tokens`、`remaining_tokens`、`warning_threshold_tokens`，未知容量时均为 null；状态为 `unknown`、`within_budget`、`near_limit` 或 `window_exceeded`。这些内部诊断字段不作为用户必填设置。估算使用文本及 JSON 结构的字符权重，不等同于供应商实际分词或累计计费 usage。

单条新输入或固定上下文无法压缩到窗口内时，提交返回 `422 context_window_exceeded`。存在可压缩历史时允许入队，每轮模型调用前在接近容量上限时用当前模型生成摘要。只在完整工具组边界压缩，保留最近内容及当前问题；摘要匹配原文摘要指纹才会复用。最多 8 次摘要请求、总计 90 秒，摘要 token 计入 Run usage；取消会中断摘要调用。摘要失败或仍超限时保留完整历史并明确报错，不静默丢弃内容。未知窗口不自动压缩，需先设置容量。可在上下文面板查看摘要。

输出优先级为：本轮显式 `options.max_output_tokens` → 模型高级覆盖 → 自动预设。解析后的生成参数及 `context_policy` 冻结到 Run；活动 Run 期间仍禁止修改该模型。旧 Run 保留其已存储输出与窗口设置，不套用新的预设。旧配置中的 `working_context_tokens`、`context_safety_margin_tokens` 仅为读档兼容接受，新 Run 不应用它们，管理 API 不再暴露或接受这两个字段。单轮调试 `/api/chat` 和连接测试仍沿用各自参数契约。

也可以直接启动空配置后端，在 React 侧栏 **模型配置** 中填写模型协议、别名、真实模型 ID、API 基础地址及密钥。没有 `.env` 时可直接运行：

```bash
uv run uvicorn app.main:app --workers 1 --host 127.0.0.1 --port 8000
```

网页通过统一 `/api/model-configs` 管理配置：

| 方法与路径 | 行为 |
| --- | --- |
| `GET /api/model-configs` | 返回配置列表和 `api_key_configured`，不返回密钥 |
| `POST /api/model-configs` | 新增配置，返回 201 |
| `POST /api/model-configs/test` | 默认测试文本连接，传入 `test_tools: true` 可测试两轮工具续接，不保存配置 |
| `PATCH /api/model-configs/{id}` | 局部更新，别名 ID 不可更改 |
| `DELETE /api/model-configs/{id}` | 删除配置，保留删除标记以防启动文件重新引入 |

以上响应采用 `{request_id, data}`。普通聊天仍只使用 `GET /api/models` 的能力目录，不接收供应商地址或密钥。

测试、保存和发现模型时，只有基础地址（含路径，忽略尾部斜线）及协议均不变，才允许省略 `api_key` 复用旧凭据。更改地址或协议后，需显式填写新值或传入 `null` 清除。导入发现结果时会重新核对预览有效期及所复用的凭据。环境变量只保存名称，导入后仍随变量轮换。`auth_mode` 为 `api_key` 时需有可用密钥；为 `none` 时不向上游发送认证密钥。响应、错误、Run 快照与 SSE 不包含保存的 API Key。

配置保存到当前 SQLite 数据库，优先于同别名的 `models.json` 启动配置，保存后立即更新模型目录；重启后仍恢复。使用中的模型（queued/running/cancelling）不可修改或删除，返回 `409 model_in_use`，防止多轮执行过程中变更目标或凭据。

“测试连接”请求使用完整模型配置字段（不包含 `id`），可附带 `saved_model_id` 复用已有配置的密钥；省略 `api_key` 才会复用，显式 `null` 不回退到旧密钥。`auth_mode=none` 不发送密钥。测试不会修改模型目录、配置表、会话、Run 或事件，外部请求也不持有配置写锁。

默认测试使用现有协议适配器发送 `Reply with OK.`，无工具、无自动重试。请求可携带 `max_output_tokens`（默认 `4096`，整数范围 `1–131072`），仅控制本次连接测试，不保存到模型配置，也不改变聊天的输出额度。该值按协议映射为对应的输出长度参数；对于将推理计入输出额度的模型，额度过小可能导致模型还未生成正文就被截断。上限不是实际消耗量，实际用量由响应 `usage` 返回。

可选参数 `test_tools: true` 要求配置支持工具。测试只声明本地无参函数 `probe`，校验首轮调用的名称、数量和空参数。第二轮必须准确返回新生成的随机值。失败码 `connection_test_tool_call` 和 `connection_test_tool_result` 分别表示调用与结果续接失败。两轮共享总超时，分别应用测试输出上限，合计已知用量和耗时。每个后端进程最多同时执行两次连接测试，等待空位也计入超时。测试不会执行注册工具或保存消息。

按 `supports_streaming` 选择流式或普通请求，确认返回有效的非空文本；不回传上游生成内容。成功返回 `{request_id, data: {ok, latency_ms, protocol, model, stream, usage}}`，失败沿用统一错误结构。空正文且结束原因为 `length` 时返回 `502 connection_test_output_limit`，提示调高测试输出上限；其他空正文仍返回 `connection_test_empty_output`，推理内容不视为正文。鉴权、限流、无法连接、上游协议错误和总超时可区分。`R_AGENT_MODEL_TEST_TIMEOUT_SECONDS` 默认 `30`，允许大于 0 且不超过 120 秒。

本地保存的 API Key 尚未进行静态加密，不应把数据库当成可公开分享的普通会话导出文件。配置 API 沿用当前单用户本地应用范围；它会校验浏览器来源，尚未提供账户鉴权。`available=true` 仅表示必需凭据存在，配置保存不会验证上游连通性或账户权限。

## 内置文件工具与工作目录

默认工具目录包含 `echo`、`list_files`、`read_file` 和 `search_text`。在前端「运行设置 → 可用工具」中勾选后，Agent 可以调用；会话消息带有附件时，支持工具调用的模型还会自动获得文件工具和已启用的 OCR 工具。三种文件工具共用现有 Run、消息持久化、工具开始/完成事件、主动停止与 SSE 重连流程。没有额外的模型协议接口。

通过后端环境变量配置文件访问根目录：

```dotenv
R_AGENT_WORKSPACE_ROOT=/absolute/path/to/your/workspace
```

默认值是 `workspace`，相对**启动后端进程的目录**解析；按本文从 `backend` 启动时，对应 `backend/workspace/`。这是所有会话工作区的父目录，每个会话使用 `sessions/<SHA256(owner_id)>/<session_id>/` 独立目录。创建会话时建立目录，已有会话首次 Run 时补建；旧共享目录里的文件不会自动复制到任何会话。使用 `.env` 时需在 Uvicorn 命令中加 `--env-file .env`。

三个文件工具统一通过 **OpenSandbox Docker 后端**执行。请先按 [沙箱部署说明](sandbox/README.md) 构建工具镜像、启动 OpenSandbox 服务并配置后端连接。没有本地执行回退：沙箱不可用时返回结构化错误。每个 Run 首次调用文件工具时创建临时沙箱，只将该会话目录只读挂载到 `/workspace`；同一 Run 复用沙箱，结束时销毁容器。宿主会话目录独立保留，因此后续 Run 和后端重启仍能读取文件。模型请求、Key、SQLite 不会挂载进去。

输入框的附件按钮可将本地文件上传到当前会话目录，也可由管理员将文件放进对应目录；Agent 仍只有三个只读工具。OpenSandbox Server、Docker daemon 和 FastAPI 必须能看到相同绝对宿主路径；不能将本机路径直接交给另一台 Docker 主机。会话归档、Run 停止及服务关闭不删除工作区文件。

工具参数使用工作目录内的相对路径，目录根为 `.`；拒绝绝对路径、`..` 和符号链接，不读取设备、管道等特殊文件。这三个工具只读。`list_files` 和目录搜索会跳过隐藏项及常见依赖目录，结果中的 `skipped` 和 `exclusions` 会说明跳过情况。

文件工具在 Linux 工具镜像内执行，使用描述符相对路径和禁止跟随链接的打开方式检查每一级目录；固定 worker 启用 Python isolated mode，工作区内的同名 Python 包不能替换 worker。

| 工具 | 常用输入 | 结果与续读 |
| --- | --- | --- |
| `list_files` | `path`（默认 `.`）、`recursive`（默认 false）、`max_depth`、`limit`、`cursor` | `entries` 包含相对路径、类型和大小；`next_cursor` 用于下一页 |
| `read_file` | `path`、`byte_offset`（默认 0）、`max_bytes`（默认 16384） | UTF-8 `content`、`bytes_read`、`eof`；把 `next_offset` 作为下一次 `byte_offset` 续读 |
| `search_text` | `query`、`path`（默认 `.`）、`case_sensitive`、`limit`、`cursor`、`max_depth` | 按普通文本匹配，返回路径、行号、列号、片段和字节位置；`next_cursor` 用于下一页 |

`search_text` 不使用正则表达式，仅搜索 UTF-8 纯文本；不会搜索 Office/PDF 容器的原始字节。`read_file` 还支持 `.docx`、`.pdf`、`.xlsx` 和 `.pptx`：仅在模型调用工具时，在沙箱内解析，原文件不会改写或解压到工作区。上传和构造提示词时不解析正文。读取保持完整 UTF-8 字符，其他二进制或不支持的编码返回结构化错误或计入搜索跳过项。目录分页和搜索分页要求文件树保持稳定；Run 快照固定的是工作目录与工具配置，不会复制或冻结磁盘文件内容。

Word 结果额外含 `format: "docx"`、`offset_basis: "extracted_utf8"`、`source_size_bytes`、`extracted_parts`、`limitations`。`size_bytes`、`byte_offset` 和 `next_offset` 均针对**提取文本的 UTF-8 字节**，不表示 Word 原文件偏移，也不表示页码。表格用制表符分隔单元格、换行分隔行；修订中的新增文字保留、删除文字忽略。图片、图表、嵌入对象、批注、自动列表编号及精确版式不提取；页眉页脚按部件附加一次，不重建每页排版。

DOCX 解析限制：原文件 ≤10 MiB、ZIP 条目 ≤2048、单个读取的 XML 部件 ≤8 MiB、读取的 XML 总量 ≤16 MiB、提取文本 ≤4 MiB；每个 XML 部件节点 ≤100000、深度 ≤128。DTD/实体声明会拒绝，外部关系、宏与域指令不会执行。格式损坏或加密返回 `invalid_document` / `unsupported_document`，解析超限返回 `document_limit_exceeded`，不把部分解析结果当作完整正文。模型使用 `read_file` 读取 DOCX，`search_text` 仍跳过它。

PDF、Excel、PowerPoint 共用上述 `byte_offset` / `max_bytes` 契约：先在预算内提取文本，再按 UTF-8 字节返回当前页；`next_offset` 对应提取文本，不是原文件偏移、PDF 页码、Excel 行号或幻灯片编号。每次调用重新读取原文件，不生成宿主缓存。返回的 `format`、`offset_basis`、`source_size_bytes`、`size_bytes`、`limitations` 说明格式、偏移含义和解析边界。

| 格式 | 内容与额外字段 | 限制 |
| --- | --- | --- |
| PDF | 文字层，正文带 `[PDF page N/总页数]`；`page_count`、`pages_without_text` | 不做 OCR，不保证复杂表格/多栏阅读顺序，不解析图片、批注或嵌入对象 |
| XLSX | 按工作簿顺序输出工作表和有存储记录的单元格 JSON 行，包含坐标、类型、值、格式代码、合并区域；`sheet_count`、`cell_count`、`formula_count`、`date_system` | 不展开稀疏空白区域，不渲染格式；日期序列值保持原值并附工作簿日期系统和格式信息 |
| PPTX | 按演示文稿关系顺序输出文字、表格、备注，带 `[Slide N/总页数]`；`slide_count`、`notes_count` | 隐藏幻灯片标注后仍读取；按 XML 形状顺序，不读取母版文字、SmartArt、图表数据、图片和动画 |

Excel 公式返回 `formula`（保留共享/数组公式属性）、`cached_value`、`cached_value_available`。不执行公式，不刷新外部链接，也不重新计算；没有缓存时明确返回 null/false，`formulas_without_cached_values` 汇总缺失数量。已有缓存可能过期。数字保留原始精度字符串，日期/货币等格式不自动转换为显示文本。隐藏工作表和行会标注后读取。PDF 部分页无文字时在正文和元数据提示；整份没有可提取文字时返回 `document_needs_ocr`，不会据文件名编造内容。

新格式共同限制：原文件 ≤10 MiB、提取文本 ≤4 MiB。XLSX/PPTX 读取的 ZIP 条目 ≤2048、XML 部件 ≤256、单部件 ≤8 MiB、总读取 XML ≤16 MiB、部件路径 UTF-8 ≤128 字节，XML 节点/深度同上；Excel 最多 50 个工作表、100000 个存储单元格，PPT 最多 200 页（同时受部件数限制）。PDF 最多 200 页，单页内容流 ≤2 MiB、累计页面内容流 ≤16 MiB，并配置 [pypdf 的解析与解压预算](https://pypdf.readthedocs.io/en/latest/user/security.html)。文档解析超限返回 `document_limit_exceeded`；加密 PDF 返回 `encrypted_document`；损坏返回 `invalid_document`；非法外部部件引用/DTD 返回 `unsafe_document`。超时和主动停止继续由现有工具超时、取消及沙箱销毁流程处理。

列表每页最多 500 项，搜索每页最多 200 条匹配行；同一行多次匹配返回一项，行号和字符列号从 1 开始。读取每页最多 32 KiB；目录扫描最多 5000 项、递归最多 8 层；搜索最多读取 1000 个文件、每文件 1 MiB、累计 8 MiB，单条片段最多 2048 字节。这些限制覆盖实际扫描量，返回条数较少也不会无限遍历。

每次结构化工具结果的完整 JSON 最多 64 KiB。工具同时限制返回数量、遍历深度、扫描量和读取量；触及限制时返回 `truncated: true` 与 `data.truncation_reasons`。有续读位置时可继续调用；扫描上限等情况需缩小目录或查询范围，不能将截断结果视为完整枚举。搜索片段还可通过 `text_truncated` 标识单条片段被截断。

`ToolResultPart.content` 继续是字符串，其中成功结果采用以下 JSON 结构：

```json
{
  "ok": true,
  "data": {
    "path": "notes.txt",
    "content": "hello",
    "size_bytes": 10,
    "byte_offset": 0,
    "next_offset": 5,
    "bytes_read": 5,
    "eof": false,
    "truncation_reasons": ["byte_limit"]
  },
  "truncated": true
}
```

失败结果为 `{ "ok": false, "error": { "code": "...", "message": "...", "retryable": false }, "truncated": false }`，并同时设置 `ToolResultPart.is_error=true` 和 `tool.completed.status="error"`。模型可以根据业务错误码修正后继续执行；原始异常、绝对磁盘路径不会作为错误信息回传。模型提交的参数不符合 Schema 时，仍使用现有参数校验失败语义。

主动停止或工具超时会终止沙箱执行并销毁 Run 的临时容器，确认清理后再记录 Run 终态。无法确认终止时返回 `interrupted` 与 `sandbox_cleanup_failed`，不会误报正常停止；沙箱另设有限 TTL。已经完成的结果保留；尚未取得完整结果的工具沿用 `tool.interrupted` 事件。SSE 重连仅回放保存的事件，不创建容器或重新执行工具。后端异常退出后的容器最终受 OpenSandbox TTL 回收，会话文件保留。

### OCR 工具

新增 `ocr_file`，在沙箱内通过 PaddleOCR 按页识别扫描 PDF 和图片；支持同页 UTF-8 分页、配置快照、停止和 SSE 回放。安装、参数、分页示例及限制见 [OCR 说明](sandbox/OCR.md)。

### ToolContext 与自定义工具

`ToolContext` 是服务端注入的单次调用上下文，包含 `owner_id`、`session_id`、`run_id`、`tool_call_id` 和绝对 `workspace_root`，以及线程安全的 `cancel()` / `check_cancelled()`。这些字段不出现在模型参数 Schema 中，也不接受客户端或模型指定。

Run 私有快照保存会话工作目录及沙箱非敏感配置；运行中的工具使用该快照。恢复排队任务时，如果工作目录、镜像或沙箱连接配置已改变，任务会以 `configuration_unavailable` 失败。旧共享工作区的排队 Run 不会静默切换到新目录执行。快照不含 OpenSandbox API Key；文件内容本身不会被快照冻结。

新工具可以注册 `RegisteredTool(..., requires_context=True)`，使用 `async handler(arguments, context)`，返回 `ToolOutput(data=..., truncated=False)`。可预期的业务失败抛出 `ToolFailure(code, message, retryable=False)`，其中消息必须由工具编写者明确整理为可公开文本；其他异常仍统一脱敏。已有单参数、返回字符串的工具继续可用。三个内置工具定义见 `app/file_tools.py`，上下文见 `app/tool_context.py`，执行器见 `app/tools.py`。

## 聊天附件

前端输入框的回形针按钮支持多选文件，上传完成后可附带文字发送，也可直接发送附件。每个文件最多 **10 MiB**，每条消息最多 **8 个附件**，每个会话累计最多 **100 个文件、100 MiB**。上传只允许在未归档且没有活动 Run 的会话中进行；文件保存不依赖 OpenSandbox 在线，但 Agent 读取时需要沙箱服务可用。

| 接口 | 契约 |
| --- | --- |
| `POST /api/sessions/{session_id}/files` | multipart 的单个 `file` 字段；返回 `201 {request_id, data: SessionFileRecord}` |
| `GET /api/sessions/{session_id}/files` | 返回 `{request_id, data: {items, usage, deleting_ids}}`；`usage` 含 `used_bytes`、`file_count`、`max_bytes`、`max_files` |
| `DELETE /api/sessions/{session_id}/files/{file_id}` | 删除当前会话上传原文件，返回更新后的列表和用量；运行中或已归档返回 409 |
| `GET /api/sessions/{session_id}/files/{file_id}/content` | 下载原文件；强制附件下载，不在浏览器内执行上传内容 |

`SessionFileRecord` 含 `id`、`session_id`、`name`、`path`、`size_bytes`、`content_type`、`sha256`、`readable_text` 和 `created_at`。`path` 是服务器生成的相对路径 `uploads/<file_id>/<name>`，不会暴露宿主绝对路径；同名文件使用不同目录保存。上传拒绝目录路径、符号链接和非法文件名。

创建 Run 时传 `attachments: ["file_<32位十六进制ID>"]`，只能引用当前会话的文件，重复 ID 或超过 8 个返回 `422 invalid_request`，其他会话或不存在的 ID 返回 `404 file_not_found`。`MessageRecord.attachments` 保存对应的元数据快照；刷新页面、重启、SSE 重放后可恢复已发送附件与下载链接。原始用户消息正文不变。上传超限返回 `413 file_too_large`，会话总量超限返回 `413 file_quota_exceeded`。

传给模型的是附件名称、相对路径和能力说明，**不会自动把完整文件放入提示词**。当当前消息或历史消息包含附件时，支持工具调用的模型会自动获得文件工具和已启用的 OCR 工具，再按需读取。UTF-8 文本、代码、JSON、CSV 和 `.docx/.pdf/.xlsx/.pptx` 文件可以读取；PNG/JPEG/WebP/BMP 图片与扫描 PDF 可使用已启用的 `ocr_file` 按需识别；旧版 `.doc/.xls/.ppt` 等仅保存和下载。`readable_text` 只表示原文件是否为 UTF-8 纯文本，文档文件仍是 false；模型清单另外提供当前 `read_format`（`text` / `docx` / `pdf` / `xlsx` / `pptx` / null）以区分读取能力。旧消息和已上传文档会直接使用新解析器，无需重传或重写历史事件。发送新附件时选择不支持工具调用的模型会返回 `422 attachments_require_tools`。

文件保存在宿主会话目录，沙箱只读挂载；停止 Run、销毁沙箱或归档会话不会删除文件。移除输入框附件仅取消本次消息的选择，已上传文件仍占用会话配额。会话文件管理支持查看列表和用量、下载、删除。用量仅统计上传原文件，不包含运行产物和历史消息。未发送的附件选择只在当前页面内存中保存，刷新后可在会话文件中找到原文件。

删除与上传、Run 提交共用配置锁；只删除当前文件，不递归删除目录或跟随符号链接。SQLite 先记录删除意图，再移除磁盘文件，最后删除元数据并释放配额；请求取消也等待这一步完成后再释放锁。重启会恢复未完成的删除。磁盘删除失败返回 `503 file_delete_failed`，列表 `deleting_ids` 标识需重试的文件并继续保留额度；这些文件不能下载或作为附件使用，新的 Run 返回 `409 session_files_pending_deletion`。历史消息和事件保持原样，新的模型上下文将已删除附件标记为 `available=false`，不再自动授予其读取能力。

## MCP 服务与工具

前端「MCP 管理」支持保存、编辑、粘贴 JSON 批量导入、测试连接、查看工具及参数、刷新工具、启用/禁用和删除服务。配置及凭据持久化在 SQLite，服务默认禁用；保存禁用的配置不会启动进程或访问远程服务。启用时执行 MCP 初始化和分页工具发现，成功后加入 `/api/tools`；禁用或删除后立即移出可选工具目录。

接入使用 [官方 Python MCP SDK](https://github.com/modelcontextprotocol/python-sdk)，支持 `stdio`、`streamable_http` 和旧式 `sse`。`stdio` 使用命令与参数数组直接创建子进程，不经过 shell；命令在 **FastAPI 所在机器** 执行。请先安装服务所需的可执行程序，管理页负责配置和运行服务，不代替系统包管理器。HTTP 填写服务的完整 MCP 端点，如 `http://127.0.0.1:8790/mcp`；旧式 SSE 填写其 SSE 端点。

| 方法与路径 | 行为 |
| --- | --- |
| `GET /api/mcp-servers` | 查看服务、启用状态、缓存工具和凭据字段名 |
| `POST /api/mcp-servers` | 保存服务；启用时同时验证并发现工具 |
| `POST /api/mcp-servers/import/preview` | 解析 JSON，预览禁用配置及已有标识冲突，不保存或连接 |
| `POST /api/mcp-servers/import` | 原子批量新增禁用配置，不覆盖已有服务或连接服务 |
| `PATCH /api/mcp-servers/{id}` | 修改配置或通过 `enabled` 启停 |
| `POST /api/mcp-servers/test` | 测试当前草稿，不保存配置或创建 Run |
| `GET /api/mcp-servers/{id}/tools` | 查看已保存的工具及 JSON Schema |
| `POST /api/mcp-servers/{id}/refresh` | 重新发现并保存工具目录 |
| `DELETE /api/mcp-servers/{id}` | 移除配置、凭据及可选工具 |

响应统一为 `{request_id, data}`。POST/PATCH 使用 JSON；刷新工具发送 `{}`。服务字段为 `id`、`name`、`transport`、`url`、`command`、`args`、`timeout_seconds`（1–120 秒，默认 30）及 `enabled`。HTTP 请求头通过 `headers` 对象设置，stdio 环境变量通过 `env` 对象设置；这些值不返回前端。省略表示保留已保存值、`null` 表示清除、对象表示整体替换。测试请求不带 `id`，可带 `saved_server_id` 复用凭据，但仍使用表单中当前的其他字段。URL 不接受内嵌账号、密码或查询参数，请将认证放在请求头中。

每个远程工具都有稳定且按服务隔离的调用名，同时管理页保留原始工具名和参数说明。执行前用 JSON Schema 校验参数，不解析外部 schema 引用。文本结果直接回传；结构化或多媒体结果保留为 JSON 文本，不做图片/音频展示。MCP `isError` 保持工具失败语义，产生现有 `tool.started` / `tool.completed` 事件供模型和前端使用。MCP 请求不自动重试工具调用，避免重复副作用；主动停止会传播取消，远程工具最终是否停止仍取决于服务端实现。

运行中的 MCP 会话由后端持有，同一服务可跨工具调用保留进程及会话状态。修改、禁用、刷新或删除服务前，会检查使用其工具的 queued/running/cancelling Run；存在时返回 `409 mcp_server_in_use`，请先停止或等待结束。网络发现期间不持有全局配置锁，提交配置前再次检查，避免与新 Run 竞争。启动恢复缓存工具，不会批量连接服务；首次调用时连接，服务能力变更后可手动刷新工具。

### JSON 批量导入

两个导入接口都接收 `{ "configuration": "JSON 配置文本" }`。配置文本支持以下形式：

```json
{
  "mcpServers": {
    "local-demo": {
      "command": "/absolute/path/to/backend/.venv/bin/python",
      "args": ["/absolute/path/to/backend/examples/mcp_demo.py"]
    },
    "remote-demo": {
      "type": "http",
      "url": "http://127.0.0.1:8790/mcp",
      "headers": { "Authorization": "Bearer your-api-key" }
    }
  }
}
```

也接受去掉 `mcpServers` 外层的服务映射，或带 `id`/`name` 的单服务对象。`type`/`transport` 接受 `stdio`、`http`、`streamable_http`、`streamable-http`、`sse`，其中 HTTP 别名归一为 `streamable_http`；省略时根据 `command`/`url` 推断。可以配置 `args`、`env`、`headers`、`name`、`id`、`timeout_seconds`。`enabled`/`disabled` 字段可读取，但导入时统一禁用并返回提示，待用户测试后启用。

服务映射的键默认同时作为标识和显示名；符合现有 ASCII 标识规则的键原样保留，其他键生成确定性的 `mcp-<SHA256 前12位>` 标识，显示名仍保留原名（最多 100 字符）。显式 `id` 优先且必须符合现有规则，显式 `name` 可覆盖显示名。

预览成功返回 HTTP 200、`data: {servers, conflicts, warnings}`；确认导入重新解析与检查，成功返回 HTTP 201、`data: {servers, warnings}`。`servers` 使用现有公开服务结构，凭据仅返回字段名。预览不写数据库；导入使用单次 SQLite 事务插入所有服务，并更新内存目录。已有标识导致 `409 mcp_server_exists`，整批不写；批内重复标识属于无效输入。接口不会自动连接、发现工具或启动进程，也不会创建聊天或 Run。

每次最多 20 个服务、配置文本 UTF-8 编码最多 256 KiB。输入须为严格 JSON，重复键、非有限数、无效 Unicode、过深嵌套、未知字段、`${...}` 变量占位符，以及混合或不匹配的传输字段都拒绝。`cwd`、OAuth 和外部配置变量解析尚不支持。无效配置返回 `422 mcp_import_invalid`，超出字节限制返回 `413 mcp_import_too_large`；错误不回显配置值。导入沿用管理 API 的来源校验和 JSON 请求要求。此功能不会安装可执行程序或依赖。

### 无需密钥的本地示例

项目包含 `examples/mcp_demo.py`，提供加法与可取消的延时回显工具。运行 `uv sync` 后在管理页添加 stdio 服务：

```json
{
  "id": "local-demo",
  "name": "本地 MCP 示例",
  "transport": "stdio",
  "command": "/你的项目绝对路径/backend/.venv/bin/python",
  "args": ["/你的项目绝对路径/backend/examples/mcp_demo.py"],
  "timeout_seconds": 30,
  "enabled": true
}
```

将示例中的两处项目路径换为实际绝对路径。也可从后端目录运行 `uv run python examples/mcp_demo.py --http --port 8790`，然后添加 Streamable HTTP 服务，地址为 `http://127.0.0.1:8790/mcp`。测试并启用后，在「运行设置 → 可用工具」中勾选所需工具，再让 Agent 使用它们。测试连接只做握手和工具发现，不执行工具本身。

## Skill 导入与会话选择

前端「Skill 管理」支持导入、查看说明与文件、启用/禁用和删除，内容保存到 SQLite。支持 [Agent Skills 的 SKILL.md 格式](https://agentskills.io/specification)：UTF-8 文件以 YAML frontmatter 开始，必填 `name` 和 `description`，后面是 Markdown 指令。例如：

```markdown
---
name: structured-answer
description: 用中文整理结论、依据和可执行的后续步骤。
---
先回答用户的核心问题，再按需要说明依据和下一步。事实不足时明确说明。
```

可直接上传 `SKILL.md`，或上传单个 Skill 的 ZIP（根目录含 `SKILL.md`，或只有一个与 `name` 同名的顶层文件夹）。包内可包含 `references/`、`scripts/` 和 `assets/`；管理页可查看文本，二进制文件保留原始数据。名称作为唯一 ID，使用 1–64 个小写字母、数字及单个连字符；重复导入返回 `409 skill_exists`，不会覆盖。导入默认禁用，也可在导入时启用。

| 方法与路径 | 行为 |
| --- | --- |
| `GET /api/skills` | 返回 Skill 摘要数组、启用状态、文件清单及内容摘要 `digest` |
| `POST /api/skills/import` | multipart 上传 `file`，可带 `enabled=true/false`；返回 201 和详情 |
| `GET /api/skills/{id}` | 查看原始 SKILL.md、正文 `instructions`、frontmatter `metadata` |
| `GET /api/skills/{id}/files?path=references/guide.md` | 查看文件；文本返回 `content`，二进制返回 `base64` |
| `PATCH /api/skills/{id}` | JSON `{"enabled":true}` 或 `false`，返回摘要 |
| `DELETE /api/skills/{id}` | 删除包及未来会话选择，返回 `{id,deleted:true}` |

响应统一为 `{request_id,data}`。创建/修改会话接受 `skill_ids: string[]`，会话查询返回其默认选择。创建 Run 的 `skills` **省略**时使用会话默认值；显式 `[]` 本次不使用技能；显式列表仅覆盖本次运行。最多选择 8 个启用的 Skill，合计正文不超过 128 KiB；不存在、已禁用或超限的选择会在创建消息/Run 前拒绝。

创建 Run 时完整复制所选指令和资源，公开 `Run.config.skills` 仅返回 `{id,name,digest}`。模型首先只看到 Skill 的名称和描述目录；正文、文件清单和资源内容按需加载。每轮上下文都保持带低信任标记的目录，system 消息只包含固定使用说明，不自动附加完整正文，兼容三个模型协议。禁用/删除会清理会话默认选择，正在执行或已排队的 Run 继续使用原有快照；同名重新导入也不会改变旧任务。重复幂等提交返回原 Run，不重新选择技能。

选择 Skill 后，该 Run 自动提供 `skill_load`。模型判断任务需要某项技能时调用 `{"skill_id":"structured-answer"}`，工具返回 JSON 文本，包含 `{id,name,description,digest,instructions,files:[{path,kind,size}]}`；文件清单不包含资源正文。加载结果作为普通工具结果写入消息历史，后续步骤继续携带它，无需自动重复加载，也不会再次把正文加入 system prompt。已读取的正文和资源保留在原始历史中；模型上下文接近窗口上限时可能被自动摘要。

包内有 SKILL.md 以外的文本资源时，还会提供 `skill_read_resource`，参数为 `{skill_id,path}`。模型必须先在**当前 Run** 成功加载对应 Skill，再读取其资源；未加载返回 `skill_not_loaded` 工具错误，Agent 可随后加载再重试。读不到的文件、选外 Skill、二进制文件和非法路径返回 `skill_resource_unavailable`。两个辅助工具均使用本次运行的持久化快照，不访问当前目录或后端任意文件，沿用现有工具开始/完成、错误、SSE 回放与主动停止流程。新 Run 的加载状态重新开始，使用本次提交时保存的快照；上次 Run 的工具结果仍属于会话历史，不代表本次已加载。

加载和读取沿用正常工具调用循环：发出这些工具调用的模型响应同样计入 `max_steps`，工具执行本身不额外计作模型轮数。选择 Skill 要求模型支持工具调用，否则创建 Run 返回 `422 skills_require_tools`，不会写入用户消息或回退为全文注入。SKILL.md 中的 `allowed-tools` 等元数据不会自动授予 MCP/原生工具权限，仍需在运行设置勾选。包内脚本可作为文本查看，始终只读，不提供执行器；目前不支持 Git/URL 安装。模型可根据名称和描述决定是否加载，勾选本身不会将正文注入模型上下文。

导入限制：上传文件 ≤1 MiB；ZIP 解压后总量 ≤4 MiB、文件数 ≤128；单文件 ≤256 KiB，SKILL.md ≤64 KiB。归档仅在内存解析，不解压到服务器目录；拒绝路径穿越、链接、重名/歧义路径及不安全 YAML。示例见 [structured-answer/SKILL.md](examples/skills/structured-answer/SKILL.md)，可直接上传；完整示例包见 [structured-answer.zip](examples/structured-answer.zip)。

## 模型配置

模型聊天、测试和自动发现默认使用公网 HTTPS。建立连接前检查所有解析地址，任一地址不可用于公网连接就拒绝请求。连接只使用已核验的 IP，保留原始主机名进行 TLS 校验。请求不使用环境代理、不跟随重定向、不共享 Cookie。

本机模型限 `127.0.0.1`、`localhost`（连接 `127.0.0.1`）或 `[::1]`。HTTP 仅可用于本机无密钥模型。启动时 `models.json` 中的本机服务会自动允许。通过网页添加或之前已保存到 SQLite 的本机服务，请把允许的完整基础地址加入 `backend/.env` 并重启后端。主机名、端口和 API 前缀要与网页中一致。仅填写可信的模型服务地址。

```dotenv
R_AGENT_LOCAL_MODEL_URLS=["http://127.0.0.1:11434/v1"]
```

`models.json` 是配置数组，每项例如：

```json
{
  "id": "local-chat",
  "protocol": "openai_chat",
  "model": "your-upstream-model",
  "base_url": "http://127.0.0.1:11434/v1",
  "api_key_env": null,
  "supported_options": ["max_output_tokens", "temperature", "top_p", "stop"],
  "supports_tools": true,
  "supports_streaming": true,
  "context_window_tokens": null,
  "default_max_output_tokens": null,
  "chat_max_tokens_field": "max_tokens"
}
```

- `id` 是唯一的前端模型别名；`model` 是上游真实模型 ID。
- `base_url` 包含服务的 API 前缀，例如 `/v1`；适配器会追加接口路径。地址不能包含用户名、密码、查询参数或片段。
- `api_key_env` 指定保存密钥的环境变量名称；`null` 表示该服务不需要密钥。请求体不接收密钥或上游地址。
- `supported_options` 默认只有 `max_output_tokens`，且必须包含它。按实际模型能力添加其他参数；不支持的参数返回 422，不会被静默忽略。
- `supports_tools`、`supports_streaming` 默认 `true`；不支持时应明确设为 `false`。
- `chat_max_tokens_field` 仅用于 Chat Completions，默认 `max_completion_tokens`；兼容服务若使用旧字段，可配置 `max_tokens`。

Responses 不接受 `stop`，即使配置中加入也会拒绝。Anthropic 的 `temperature` 范围是 0–1，网关要求 `temperature` 和 `top_p` 二选一；其对话必须以用户消息开始，以用户消息或工具结果结束。

`GET /api/models` 返回 `{"data":[...]}`，每项含 `id`、`protocol`、`available`、`supports_tools`、`supports_streaming`、`supported_options` 及解析后的窗口和单次输出上限。`available` 只表示所需密钥是否已配置，不代表凭据已通过验证或上游在线。

环境变量使用 `R_AGENT_` 前缀。常用项是 `R_AGENT_MODELS_FILE`、`R_AGENT_CORS_ORIGINS`（JSON 数组）、`R_AGENT_REQUEST_TIMEOUT_SECONDS`、`R_AGENT_CONNECT_TIMEOUT_SECONDS`、`R_AGENT_MAX_UPSTREAM_FRAME_BYTES` 和 `R_AGENT_DEFAULT_MAX_STEPS`。上游 SSE 单帧默认限制为 1 MiB。`R_AGENT_DEFAULT_MAX_STEPS` 设置 Agent 的默认步骤上限，默认 `8`，可设为任意正整数或 `null`（不限制轮数）。

每次模型请求还受三项服务端限制：`R_AGENT_MAX_UPSTREAM_RESPONSE_BYTES` 默认 `33554432`（32 MiB，按解压后的完整响应计数，包含 SSE 协议开销）；`R_AGENT_MAX_UPSTREAM_EVENTS` 默认 `200000`（不含 `[DONE]`）；`R_AGENT_MODEL_STEP_TIMEOUT_SECONDS` 默认 `600` 秒。总时长从请求开始累计，持续收到小片段也不会重置。字节和时间限制同时覆盖普通 JSON 与 SSE，超限分别返回 `upstream_response_too_large`、`upstream_event_limit` 或 `upstream_timeout`；持久化 Run 以失败终态保存并释放会话。它们是服务端资源保护，与模型的 `max_output_tokens` 配合使用。

## SQLite 与运行配置

`.env.example` 中提供以下配置：

```dotenv
R_AGENT_DATABASE_PATH=data/r-agent.sqlite3
R_AGENT_MAX_CONCURRENT_RUNS=4
R_AGENT_SSE_HEARTBEAT_SECONDS=15
R_AGENT_DEFAULT_MAX_STEPS=8
```

| 配置 | 默认值 | 含义 |
| --- | --- | --- |
| `R_AGENT_DATABASE_PATH` | `data/r-agent.sqlite3` | 相对于启动目录的 SQLite 路径，也支持绝对路径；启动时自动创建目录和表 |
| `R_AGENT_MAX_CONCURRENT_RUNS` | `4` | 单进程可同时执行的 Run 数量；超出后保持 queued，同一会话始终最多一个活动 Run |
| `R_AGENT_SSE_HEARTBEAT_SECONDS` | `15` | 运行事件空闲订阅的心跳间隔，单位秒；心跳不保存、不占事件序号 |
| `R_AGENT_DEFAULT_MAX_STEPS` | `8` | Agent 默认模型调用次数上限；正整数或 `null` |

SQLite 使用 WAL、外键、条件唯一索引和事务保存消息、运行状态及事件；新数据库自动初始化 schema version 6；已有数据库启动时自动整理事件结构，保留会话、运行、事件 ID、序号和历史。消息和 RunEvent 保留在数据库中，重启后仍可查询。`data/` 及 SQLite 辅助文件应留在持久化磁盘上；测试可使用 `R_AGENT_DATABASE_PATH=:memory:`，该模式退出即丢失数据。

## 会话、运行与可重连 SSE

会话与运行的创建、查询响应为 `{"request_id":"...","data":...}`。前端只提交本次用户输入，历史由后端读取。Agent 执行任务独立于 HTTP 请求，关闭页面、断开 SSE 或终止 `curl` 都不会主动停止运行。

| 接口 | 用途 |
| --- | --- |
| `POST /api/sessions` | 创建会话，可选 `title`，默认“新会话” |
| `GET /api/sessions?status=active&limit=50` | 置顶优先、更新时间倒序查询；支持 `active/archived` 筛选及 `cursor` 分页 |
| `GET /api/sessions/search?q=关键词&status=active` | 标题及用户/助手正文子串搜索，返回会话、摘要和匹配消息 ID；支持 `cursor/limit` |
| `GET /api/sessions/{session_id}/export?format=markdown` | 下载 Markdown（默认）或 JSON 会话快照 |
| `GET /api/sessions/{session_id}` | 查询会话元数据、活动 Run 和末尾消息序号 |
| `PATCH /api/sessions/{session_id}` | 修改 `title`、`status`、`pinned` 或 `skill_ids`；有活动 Run 时不能归档 |
| `GET /api/sessions/{session_id}/messages` | 按消息序号升序查询；支持 `after_sequence`、排他上界 `before_sequence` 和 `limit` |
| `POST /api/sessions/{session_id}/runs` | 以必需的 `Idempotency-Key` 提交一次运行，首次返回 202，重试返回 200 |
| `GET /api/sessions/{session_id}/runs` | 查询运行列表，支持 `cursor` 和 `limit` |
| `GET /api/runs/{run_id}` | 查询运行状态、最终结果、累计用量和事件末尾序号 |
| `GET /api/runs/{run_id}/events` | 读取持久化 SSE；无游标时从事件 0 回放 |
| `POST /api/runs/{run_id}/cancel` | queued 立即取消并返回 200；running 接受停止后返回 202 |

搜索参数 `q` 为 1–200 字符（去除首尾空白后不能为空），按 Unicode casefold 进行字面子串匹配。搜索包含完整、流式草稿和未完成的用户/助手正文，以及旧对话版本；不检索工具参数、工具结果、附件文件或私有执行快照。分页游标绑定所有者、分类和规范化关键词，置顶状态为首排序键。当前采用本地 SQLite 文本扫描，未引入全文索引或外部检索服务。

`pinned` 默认为 `false`，保存在独立 `session_pins` 表，启动时为已有 v4 数据库补建该表，原会话、消息和版本关系不变。归档保留置顶状态；仅置顶/取消置顶不改变 `updated_at`。旧版本分页游标需从第一页重新获取。

导出接口直接返回下载文件（非 API envelope），设置 `Content-Disposition`、`no-store` 和 `nosniff`。JSON 使用 `format=r-agent.conversation`、`version=1`，包含 `exported_at/session/messages/runs/files`。全部消息按序输出，保留 `revision_of` 关系；`files` 仅列出未处于上传/删除中的附件元数据，历史消息中的附件引用保留。附件二进制、配置凭据、执行快照和事件日志不在导出文件中；聊天或工具记录自身包含的内容不会额外脱敏。消息与运行数据在同一 SQLite 事务中读取，运行中的导出是当时快照。原始消息与公开运行记录合计超过 32 MiB 时返回 `413 session_export_too_large`；JSON 当前不提供重新导入或恢复接口。

下面的命令使用 Python 读取响应中的 ID；`openai-chat` 需要对应已配置的可用模型别名。先创建会话，再提交用户输入：

```bash
R_AGENT_DEMO_BASE=http://127.0.0.1:8000
R_AGENT_DEMO_SESSION=$(curl -fsS "$R_AGENT_DEMO_BASE/api/sessions" \
  -H 'Content-Type: application/json' \
  -d '{"title":"Agent 联调"}' \
  | python3 -c 'import json,sys; print(json.load(sys.stdin)["data"]["id"])')

R_AGENT_DEMO_RUN=$(curl -fsS "$R_AGENT_DEMO_BASE/api/sessions/$R_AGENT_DEMO_SESSION/runs" \
  -H 'Content-Type: application/json' \
  -H 'Idempotency-Key: demo-submission-001' \
  -d '{
    "model":"openai-chat",
    "input":{"role":"user","content":[{"type":"text","text":"调用 echo 返回你好"}]},
    "expected_last_message_sequence":0,
    "tools":["echo"],
    "max_steps":null
  }' \
  | python3 -c 'import json,sys; print(json.load(sys.stdin)["data"]["id"])')

curl -N "$R_AGENT_DEMO_BASE/api/runs/$R_AGENT_DEMO_RUN/events"
```

创建 Run 不接受 `stream`、完整历史、system 消息或工具结果。`expected_last_message_sequence` 必填：新会话传 `0`，下一次输入使用最新 Session 的 `last_message_sequence`。历史过期返回 `409 session_history_conflict`；已有活动 Run 返回 `409 session_busy`。`max_steps` 省略使用服务端默认，正整数覆盖，`null` 不限轮数，实际值保存在 Run.config 中。

网络重试复用相同请求体和 8–128 字符的 `Idempotency-Key`，返回原 Run 并带 `Idempotency-Replayed: true`，不会新增用户消息或重复执行。每次新输入使用新 key；同 key 不同请求返回 `409 idempotency_conflict`，包括 `max_steps` 省略与显式 `null` 的差异。

事件的 `id` 为 `<run_id>:<sequence>`，JSON data 包含稳定的 `request_id`、`session_id`、`run_id`、`step_id`、`message_id`、`created_at` 和事件 payload。`message.created/message.updated` 提供完整消息投影；`text.delta/tool_call.delta` 追加草稿；步骤与工具事件展示真实执行进度；`agent.completed/agent.error/agent.cancelled/agent.interrupted` 是四种运行终止事件。

普通断线保留已应用的 UI 状态，并从最后成功应用的事件续读。以下用保证已存在的事件 `1` 演示，从 `2` 开始回放；实际客户端应替换成自己的最后已应用游标：

```bash
curl -N "$R_AGENT_DEMO_BASE/api/runs/$R_AGENT_DEMO_RUN/events" \
  -H "Last-Event-ID: $R_AGENT_DEMO_RUN:1"

curl -N --get "$R_AGENT_DEMO_BASE/api/runs/$R_AGENT_DEMO_RUN/events" \
  --data-urlencode "after=$R_AGENT_DEMO_RUN:1"
```

同时传入时，非空 `Last-Event-ID` 优先于 `after`。游标属于其他 Run 返回 400，超出已提交事件末尾返回 409；终态的最后事件已经消费时返回 204。客户端按 `(run_id, sequence)` 去重，收到终止事件后关闭 EventSource。页面刷新且丢失 UI 状态时，应从事件 0 回放当前 Run；旧历史只加载 `sequence < run.context_cutoff_sequence` 的消息，避免重复叠加当前 Run 的正文。

在另一终端复制实际的 `R_AGENT_DEMO_RUN`，或先按 Ctrl-C 结束当前订阅，再调用停止接口：

```bash
curl -sS -X POST "$R_AGENT_DEMO_BASE/api/runs/$R_AGENT_DEMO_RUN/cancel"
curl -sS "$R_AGENT_DEMO_BASE/api/runs/$R_AGENT_DEMO_RUN"
curl -sS "$R_AGENT_DEMO_BASE/api/sessions/$R_AGENT_DEMO_SESSION/messages?after_sequence=0&limit=50"

curl -sS -X PATCH "$R_AGENT_DEMO_BASE/api/sessions/$R_AGENT_DEMO_SESSION" \
  -H 'Content-Type: application/json' \
  -d '{"title":"已完成的联调","status":"archived"}'
```

`cancelling` 表示停止已接受，清理结束后才变为 `cancelled`；重复停止不新增事件，已终止 Run 直接返回原终态。取消中的模型草稿保存为 `partial`，不进入后续上下文。完整工具调用会补齐结果：未开始的记录 `tool.skipped`，开始后无法确认结果的记录 `tool.interrupted` 和未知结果说明；已保存的真实结果保持不变。取消不保证撤销外部工具已发生的操作。上述归档命令需要 Run 已终止；需要继续对话时可 PATCH `{"status":"active"}` 重新激活。

工具函数已经返回确定结果、或模型已经返回已确认用量时，即使正在等待写库期间收到取消或服务关闭信号，运行管理器也会保护这次提交，写入后再停止。这样正常取消不会把已经得到的真实结果改成 unknown；进程硬崩溃等导致结果无法确认时，仍使用未知结果记录。

服务重启时：

- `queued`：按持久化配置快照重新校验并调度；模型配置、工具定义、`version` 或超时配置已变化时，以 `configuration_unavailable` 失败。
- `running/cancelling`：收尾为 `interrupted`，错误码 `executor_lost`；保留草稿、补齐缺失工具结果，不自动重新调用模型或重做工具。
- 已有终态：保持不变，仍可查询历史与回放事件。

若执行任务已经结束，但写终态遇到暂时存储故障，运行管理器会在存储恢复后收尾为 `interrupted`，不重放工具。当前为本地单用户模式，HTTP 层固定 `owner_id=local`，没有多用户鉴权；所有本地请求共享同一用户的会话。详细字段、状态图和事件示例见 [Session / Message / Run / RunEvent 契约](docs/session-run-design.md)。

## 单轮模型输入输出契约

`POST /api/chat` 用于单次模型调试，契约定义在 `app/contracts.py`。调用方提交完整历史；该接口不保存会话，也不执行服务端工具循环。字段严格校验：未知字段、错误角色、错误内容类型和不完整的工具历史都会被拒绝。

| 输入字段 | 含义 |
| --- | --- |
| `model` | 必填，服务端配置的模型别名 |
| `messages` | 必填，完整消息历史，至少一条对话消息 |
| `tools` | 函数定义数组，默认 `[]`；每项含 `name`、`description`、`parameters` |
| `tool_choice` | `auto`（默认）、`none`、`required`；`required` 必须提供工具 |
| `options` | `max_output_tokens`（默认 1024，范围 1–131072）、可选的 `temperature`、`top_p`、`stop` |
| `stream` | 默认 `false`；设为 `true` 返回 SSE |

消息统一为 `{"role":"...","content":[...]}`。内容是带 `type` 标记的联合类型：

| 内容类型 | 字段 | 允许的角色 |
| --- | --- | --- |
| `text` | `text: string` | `system`、`user`、`assistant` |
| `tool_call` | `id: string`、`name: string`、`arguments: object` | `assistant` |
| `tool_result` | `tool_call_id: string`、`content: string`、`is_error: boolean = false` | `tool` |

系统消息须在对话开头。工具名称不能重复，工具参数定义的顶层 JSON Schema 类型必须为 `object`；网关不执行完整 JSON Schema 语义验证或工具参数业务验证。

普通请求：

```bash
curl http://127.0.0.1:8000/api/chat \
  -H 'Content-Type: application/json' \
  -d '{
    "model": "openai-chat",
    "messages": [{"role":"user","content":[{"type":"text","text":"你好"}]}],
    "options": {"max_output_tokens": 128}
  }'
```

响应示例（内容和 token 数为示意）：

```json
{
  "request_id": "server-generated-id",
  "model": "openai-chat",
  "protocol": "openai_chat",
  "output": {
    "provider_response_id": "provider-generated-id",
    "message": {"role":"assistant","content":[{"type":"text","text":"你好！"}]},
    "finish_reason": "stop",
    "usage": {"input_tokens":10,"output_tokens":4,"total_tokens":14}
  }
}
```

`finish_reason` 为 `stop`、`tool_calls`、`length`、`content_filter` 或 `other`。`response.completed` 表示本次请求已得到终态，仍需检查 `finish_reason`，例如 `length` 表示生成达到限制。`provider_response_id` 和各 token 计数允许为 `null`；未知用量不能当作零。Anthropic 的输入用量合并普通输入、缓存创建和缓存读取计数。

`output.message` 始终为 assistant 消息，可直接加入下一轮历史。没有可展示内容时，使用 `{"type":"text","text":""}` 保持消息结构一致。每次请求都有服务端生成的 `request_id`，同时通过 `X-Request-ID` 响应头返回。

## 单轮模型流式事件

同一接口增加 `"stream":true`，使用 `curl -N` 关闭客户端缓冲：

```bash
curl -N http://127.0.0.1:8000/api/chat \
  -H 'Content-Type: application/json' \
  -d '{"model":"openai-chat","messages":[{"role":"user","content":[{"type":"text","text":"你好"}]}],"stream":true}'
```

每个 SSE 帧由 `id`、`event` 和 JSON `data` 构成：

```text
id: abc:0
event: response.started
data: {"request_id":"abc","sequence":0,"event":{"type":"response.started","model":"openai-chat","protocol":"openai_chat"}}

id: abc:1
event: text.delta
data: {"request_id":"abc","sequence":1,"event":{"type":"text.delta","index":0,"delta":"你好"}}

```

| 事件 | 事件内字段 | 消费方式 |
| --- | --- | --- |
| `response.started` | `model`、`protocol` | 初始化本次响应 |
| `text.delta` | `index`、`delta` | 按内容块索引追加文本 |
| `tool_call.delta` | `index`、可选 `id`/`name`、`arguments_delta` | 按索引拼接工具参数字符串 |
| `response.completed` | `output` | 使用完整结果覆盖增量缓存，作为最终事实 |
| `response.error` | `error` | 标记失败，保留部分文本仅供展示 |

`sequence` 从 0 开始递增，`index` 对应最终消息的内容块位置。成功以 `response.completed` 结束，流内失败以 `response.error` 结束；没有终态就断开应视为未完成。工具参数片段可能暂时不是合法 JSON，不应对每个片段独立解析，更不能据此执行工具。

React 使用 `fetch` 发出 POST，检查 `response.ok` 和 `Content-Type` 后读取 `response.body`。原生 `EventSource` 不能发送此 POST 请求。网络 chunk 与 SSE 帧没有一一对应关系，解析器须缓存跨 chunk 的行和帧，并使用流式 UTF-8 解码。可通过 `AbortController` 取消请求。

事件 ID 仅用于关联，不支持 `Last-Event-ID` 恢复。每次新请求应重置增量状态；客户端不能自动重试或拼接两次请求的增量。网关也不自动重试，以免重复生成或造成工具执行歧义。

## 单轮模型的手动工具闭环

`POST /api/chat` 请求中的工具只声明模型可调用的函数。模型返回 `tool_call` 后，由调用方验证参数、执行工具，再把结果加入历史发起下一次请求。需要服务端自动完成这个循环时，创建 Session 并通过 `/api/sessions/{session_id}/runs` 提交 Agent 运行。

```json
{
  "model": "openai-chat",
  "messages": [
    {"role":"user","content":[{"type":"text","text":"上海天气如何？"}]},
    {"role":"assistant","content":[{"type":"tool_call","id":"call_1","name":"get_weather","arguments":{"city":"上海"}}]},
    {"role":"tool","content":[{"type":"tool_result","tool_call_id":"call_1","content":"晴，22°C","is_error":false}]}
  ],
  "tools": [{"name":"get_weather","description":"查询天气","parameters":{"type":"object","properties":{"city":{"type":"string"}},"required":["city"]}}]
}
```

每个调用 ID 在历史中必须唯一，结果必须引用尚未回答的调用。同一轮的所有工具调用都需要结果，才能继续请求模型；并行结果可以合在一条 `tool` 消息中，也可分成多条。失败结果设置 `is_error:true`；OpenAI 协议以 JSON 文本表达该标记，Anthropic 使用原生 `is_error` 字段。

## Agent 步骤、工具执行与 SSE

Agent 通过 `POST /api/sessions/{session_id}/runs` 创建，由独立的 RunManager 完成模型—工具循环，再通过 `GET /api/runs/{run_id}/events` 订阅。请求中的 `tools` 是服务端注册的工具名称数组，默认 `[]`。可通过 `GET /api/tools` 查询定义。工具是否被调用由模型决定，客户端只能选择已注册的工具名称。

`max_steps` 按模型调用次数计数，一步包含一次模型调用及其后续工具执行。请求可以覆盖服务端默认配置：

| 请求中的 `max_steps` | 行为 |
| --- | --- |
| 省略 | 使用 `R_AGENT_DEFAULT_MAX_STEPS`，未配置时为 `8` |
| 正整数，例如 `50` | 本次运行最多调用模型 50 次，正整数不设固定上限 |
| `null` | 本次运行不限制轮数，覆盖服务端默认上限 |

`0`、负数、字符串和布尔值均不是合法的请求值。要将服务端默认设为不限制轮数，在 `.env` 中设置 `R_AGENT_DEFAULT_MAX_STEPS=null`。不限制轮数时，运行仍会在模型完成回答、发生不可恢复的错误或通过取消接口主动停止时结束。

### 单次任务预算

创建 Run 时可选传入 `"budget": {"max_tool_calls": 24, "max_active_seconds": 300, "max_total_tokens": 60000}`。各字段可独立省略。生效值随任务写入 `config.budget`，旧版历史记录可能为 `null`。

| 字段 | 默认值 | 范围和计量方式 |
| --- | --- | --- |
| `max_tool_calls` | 64 | 1–10000，工具开始执行即计数，包括失败、Skill 和结果读回。整批超出剩余次数时在审批前停止 |
| `max_active_seconds` | 1800 | 1–86400 秒，执行器领取任务后开始计时。等待外部调用审批期间暂停。到期取消当前工作，必要的安全清理可能延长最终耗时 |
| `max_total_tokens` | `null` | 1–1000000000，或 `null` 不限。主模型与自动摘要共用输入、输出总量。独立的会话命名不计入 |

每次模型请求前先估算输入，按剩余额度缩小输出上限。生成结束后优先采用上游用量，未提供时由估算值补足预算判断。公开的 `usage` 仍保留未知值。估算存在误差，无法保证服务商实际计费严格低于上限。次数、时间或 Token 超限时，错误码依次为 `tool_limit_exceeded`、`time_limit_exceeded`、`token_limit_exceeded`。

同一 Run 的文件工具共享沙箱故障计数。连续两次 `sandbox_unavailable` 或 `sandbox_creation_failed` 后以 `sandbox_repeated_failure` 结束本次任务，未开始的同批调用仍有配对的跳过记录。正常文件错误和 OCR 接力不计入。相同工具与参数连续三次返回同一错误码，或只读文件、Skill 和结果读取连续三次返回完全相同的结果时，以 `tool_no_progress` 停止。分页参数变化、成功的外部轮询不会触发此规则。清理未确认仍按中断处理。

### 大结果读回

支持工具的模型在遇到超过阈值的结果时看到来源、字符数、预览、`ref` 和临时工具 `read_tool_result`。阈值取已知窗口的五分之一，限制在 512 至 4096 个估算 Token 之间，未知窗口使用 4096。该工具可传 `ref`、`offset`、`limit` 和可选 `query`。按字符偏移查找首次精确匹配，下一页沿用 `next_offset`。默认每次 1024 字符，最多 2048，小窗口可能进一步缩短。原始工具记录保留在 SQLite。

引用仅能读取当前会话有效历史分支内的结果。工具不访问本机路径、不重放原调用。预览和读回内容继续标记为不可信数据。历史摘要、提交检查和用量预览使用同一种投影。

### 事件与重放

完整 Agent 事件契约是 `app/session_contracts.py` 的 `PersistentEvent`，共享步骤和工具事件定义在 `app/agent_contracts.py`。SSE 帧中的 `data` 示例：

```text
id: run_demo:5
event: tool_call.delta
data: {"request_id":"request-1","session_id":"ses_demo","run_id":"run_demo","step_id":"run_demo:step:1","message_id":"msg_assistant_1","sequence":5,"created_at":"2026-10-26T02:00:00.100Z","event":{"type":"tool_call.delta","index":0,"id":"call-1","name":"echo","arguments_delta":"{\"text\":\"你好\"}"}}

```

`request_id` 固定为创建 Run 的请求 ID，`run_id` 关联整次运行，`sequence` 在运行内从 0 连续递增。SSE `id` 为 `<run_id>:<sequence>`。步骤、增量和工具事件携带 `step_id`；运行级事件的 `step_id` 为 `null`。消息事件、delta 和工具结果事件携带 `message_id`，前端按稳定消息 ID 更新展示，并按 `(run_id, sequence)` 去重。

| 事件 | 关键字段 | 含义 |
| --- | --- | --- |
| `agent.queued` | `input_message_id` | 已接受运行并保存本次用户输入 |
| `agent.started` | `model`、`protocol`、`max_steps` | 执行器开始运行；`max_steps` 为实际生效值 |
| `message.created / message.updated` | `message` | 保存新消息，或将草稿定稿为 completed/partial；使用完整记录替换前端投影 |
| `agent.step.started` | `step_index` | 开始一次模型调用及其后续工具执行 |
| `text.delta / tool_call.delta` | `index`、文本或参数片段 | 追加当前消息草稿；参数片段不能执行 |
| `tool.started` | `tool_call_id`、`name`、`arguments` | 参数完整校验并登记执行意图，不证明外部操作已经发生 |
| `tool.completed` | `tool_call_id`、`name`、`status`、`result`、`error`、`duration_ms` | 工具取得确定结果；`status` 为 `success` 或 `error` |
| `tool.skipped / tool.interrupted` | `tool_call_id`、`name`、`reason` | 未开始，或已经登记开始但结果未知；后者另带 `outcome: unknown` |
| `sandbox.status` | `lease_id`、`sandbox_id`、`status`、`duration_ms`、`error` | Run 级沙箱生命周期；创建前 ID 为 null，更换容器使用新 lease_id，确认删除才记录 released，清理未确认或执行器丢失为 unknown |
| `agent.step.completed` | `step_index`、`output`、`assistant_message_id`、`tool_result_message_ids`、`duration_ms` | 本步骤结束，关联完整模型输出及工具结果消息 |
| `agent.step.failed / agent.step.interrupted` | `step_index`、`error`、`duration_ms` | 当前步骤失败或执行器丢失 |
| `agent.step.cancelled` | `step_index`、`duration_ms` | 当前步骤已停止 |
| `agent.cancel_requested` | `reason: user_requested` | 停止意图已持久化 |
| `agent.completed` | `output_message_id`、`output`、`steps`、`tool_calls`、`usage`、`duration_ms` | 正常结束，返回最终输出与累计统计 |
| `agent.error / agent.interrupted` | `error`、`steps`、`tool_calls`、`usage`、`duration_ms` | 失败或运行中断 |
| `agent.cancelled` | `reason: user_requested`、`steps`、`tool_calls`、`usage`、`duration_ms` | 主动停止已完成本地收尾 |

一轮调用工具、下一轮生成回答的典型顺序：

```text
agent.queued
message.created          保存用户输入
agent.started
agent.step.started       step 1
message.created          创建模型草稿
  tool_call.delta        模型生成工具调用
message.updated          提交完整工具调用消息
  tool.started           登记 echo 执行意图
  message.created        保存确定的 echo 结果
  tool.completed         echo 结束
agent.step.completed
agent.step.started       step 2
message.created          创建最终回答草稿
  text.delta             最终回答增量
message.updated          提交完整最终回答
agent.step.completed
agent.completed          最终结果和整次运行统计
```

Agent 流中不发送 `response.completed`。`agent.step.completed` 表示一步完成，`agent.completed` 表示整次运行正常结束；每个终态 Run 恰好有一个运行终止事件。`agent.completed.output` 是最终模型输出，仍需检查 `finish_reason`，例如 `content_filter` 表示模型拒绝或内容过滤。其 `usage` 仅覆盖最后一轮；外层 `usage` 是各轮累计值，任一轮缺少某项计数时，该项累计值为 `null`。完成事件通过消息 ID 关联完整历史，不重复携带全部消息。

同一步骤的工具按模型输出顺序串行执行，开始执行前先验证该批所有完整调用的名称、ID 和参数。普通工具异常、超时或无效返回值会转换成脱敏的 `tool.completed(status="error")`，作为错误工具结果回传模型，允许模型继续回答。未获选工具、非法参数、模型错误、截断或未知结束原因则记录失败；不把部分输出当作成功结果。

MCP 参数校验在独立进程内执行，最多同时启动 4 个校验进程。Schema 限制为 64 KiB、32 层、4096 个节点，参数限制为 1 MiB；单次校验超过 2 秒以 `tool_validation_timeout` 终止 Run。主动停止或超时会终止并回收对应校验进程；外部 `$ref` 仍不允许联网解析。自定义调用 `ToolRegistry.prepare` 时需要 `await`，内置工具仍使用原来的 Pydantic 严格校验。

设置了步骤上限时，若最后一个允许步骤仍请求工具，会在执行这些工具前以 `step_limit_exceeded` 失败，避免执行完操作却没有剩余步骤生成回答；`max_steps: null` 不触发该限制。订阅断线只停止读取事件；主动停止通过取消接口完成。重连不执行工具，运行器也不自动重做已执行的工具。工具串行执行，每个外部调用均须单独审批。等待审批仍占用并发名额。

服务端可以注册自己的异步工具，输入模型继承 `ContractModel`，处理函数接收已验证的输入并返回字符串：

```python
from app.contracts import ContractModel
from app.main import create_app
from app.tools import RegisteredTool, ToolRegistry


class GreetingInput(ContractModel):
    name: str


async def greet(arguments: GreetingInput) -> str:
    return f"你好，{arguments.name}"


app = create_app(
    tool_registry=ToolRegistry(
        [
            RegisteredTool(
                name="greet",
                description="向指定的人问好",
                input_model=GreetingInput,
                handler=greet,
                timeout_seconds=30,
                version="1",
            )
        ]
    )
)
```

显式传入 `tool_registry` 会替换默认工具集合。工具只在模型返回完整且通过验证的调用后执行；处理函数应使用可取消的异步 I/O，不应阻塞事件循环。`version` 默认 `"1"`；改变工具实现语义时应递增版本，queued Run 会校验保存的工具定义、版本和超时快照，配置不一致时失败而不悄悄换用新实现。

## 错误与运行范围

错误统一为以下结构，不回传上游原始错误体、密钥或请求内容：

```json
{"request_id":"abc","error":{"code":"model_not_found","message":"Unknown model alias.","retryable":false,"details":null}}
```

常见 HTTP 状态：未知模型 404；契约、能力或参数错误 422；上游限流 429；本地密钥未配置 503；上游超时 504；上游认证、网络或协议问题 502。`retryable` 是错误分类信息，不触发自动重试。

`/api/chat` 流式请求会先读取首个归一化事件再提交 HTTP 200，因此请求校验失败、上游建连或首个事件前的错误仍返回普通 JSON 错误及相应 HTTP 状态。响应头提交后的错误通过 `response.error` 表达，HTTP 状态保持 200。

`POST /api/sessions/{session_id}/runs` 在持久化接受前检查请求、模型配置和所选工具；这些检查失败时返回普通 JSON 错误。创建成功只表示运行已接受，执行中的错误写入 Run 状态及持久化终止事件。SSE 订阅只读取事件，订阅期间读库或网络失败不会把仍在执行的 Run 改成失败。

当前实现用于本地开发，包含可配置轮数的 Agent 循环、服务端工具执行器、SQLite 会话持久化、幂等提交、SSE 重连及主动停止。尚未包含用户认证或多执行进程调度。暂不支持图片/音频等多模态输入、供应商托管工具和结构化输出专用协议。

Agent 会为包含工具调用的助手消息保留上游返回的协议续接状态。Chat Completions 接收字符串 `reasoning_content` 和 `encrypted_content`，Responses 保留 `reasoning` 项和位置，Anthropic Messages 保留带签名的 `thinking` 与 `redacted_thinking` 块。服务端不会主动开启推理模式。只有当前历史分支中模型别名、上游地址、模型名和协议都匹配的消息才能带回相应状态。自动摘要不会包含这些字段。单轮调试接口不接收私有字段。旧消息无法补回从未保存的状态。

写入与恢复时会按协议校验字段、块位置和数量。单条私有状态上限为 1 MiB，超限或格式异常会终止续接。

这些状态按消息单独写入 SQLite 的 `message_continuations` 表，不作为公开消息或事件字段，也不出现在 Markdown 和 JSON 导出中。供应商可能返回明文数据，数据库和备份没有额外的静态加密。

所有接口共用 `ErrorResponse` 和 `ErrorDetail`。`error.details` 为可选的安全资源 ID、序号或游标信息，无额外信息时为 `null`；不包含用户输入或密钥。持久化失败返回 `503 storage_unavailable`。完整契约见 [Session / Message / Run / RunEvent](docs/session-run-design.md)，`/openapi.json` 包含实际请求响应模型及 SSE 联合类型。

## Agent 事件设计参考

本实现借鉴公开项目的生命周期边界，使用自己的字段与事件名称，并未直接集成这些框架。

| 参考 | 公开设计 | 本项目采用的边界 |
| --- | --- | --- |
| [pi Agent](https://github.com/earendil-works/pi/blob/main/packages/agent/README.md) | 区分 Agent、turn、message、工具执行；turn 包含模型回复及工具结果 | 一步包含一次模型调用及其工具执行，步骤和整次运行分别结束 |
| [DeepSeek Harness](https://github.com/deepseek-ai/deepseek-harness/blob/master/packages/core/agent/README.md) | 实时助手流携带 attempt、turn、step，瞬时分片与最终提交的消息分开 | 增量用于展示；草稿更新、最终消息和运行事件持久化，重连读取已提交事件 |
| [Claude Agent SDK 流式输出](https://code.claude.com/docs/en/agent-sdk/streaming-output)、[Claude Code hooks](https://code.claude.com/docs/en/hooks) | 模型消息结束后仍可能执行工具并继续下一轮；工具执行通过调用 ID 关联，最终结果独立于消息分片 | 工具调用声明与真实执行分开，用 `tool_call_id` 关联开始、结束及结果 |
| [OpenAI Agents 运行](https://developers.openai.com/api/docs/guides/agents/running-agents)、[结果与状态](https://developers.openai.com/api/docs/guides/agents/results) | 运行结果区分最终回答、可继续的历史和其他运行状态 | 最终事件返回最终输出和累计统计，通过持久化消息 ID 关联历史 |

ChatGPT 的参考范围限于 OpenAI 公开的 Agent 文档；这里不声称复刻 ChatGPT 产品内部的 SSE 协议、事件存储或执行实现。

## 目录与验证

```text
app/contracts.py       公共请求、响应、工具、错误和流式事件契约
app/agent_contracts.py 共享 Agent 开始、步骤及工具事件契约与工具列表
app/session_contracts.py 会话、消息、运行和完整持久化 SSE 契约
app/persistence.py     SQLite schema、事务、消息草稿、事件日志及启动恢复
app/run_manager.py     独立运行任务、队列调度、主动取消和持久化收尾
app/api.py             会话管理、运行提交、状态查询和 SSE 订阅路由
app/tools.py           服务端工具注册、参数校验、超时与执行结果归一化
app/skill_settings.py  Skill 目录、导入管理 API 和快照选择
app/skill_archive.py   SKILL.md / ZIP 有界解析与包内容校验
app/skill_runtime.py   技能名称/描述目录、按需加载和仅限运行快照的资源读取工具
app/config.py          服务设置和模型注册配置
app/adapters/base.py   新协议适配器接口与通用能力校验
app/adapters/          三种协议的输入输出映射
app/transport.py       HTTP 请求、超时、错误归一化及 SSE 分帧
app/service.py         模型路由和调用边界
app/streaming.py       客户端断连与取消后的连接清理
app/main.py            FastAPI 路由、生命周期及 OpenAPI
tests/                 契约、协议转换、SQLite 事务、运行生命周期与 API 离线测试
```

新增协议时实现 `ModelAdapter` 的 `validate`、`complete` 和 `stream`，扩展 `Protocol` 类型及 `service.py` 注册表，再添加协议测试。前端继续消费同一套契约。

```bash
uv run pytest -q
uv run ruff check .
uv run ruff format --check .
```

测试通过模拟上游 HTTP/SSE 和工具验证协议边界，使用临时 SQLite 文件或内存数据库覆盖持久化、重启、并发提交、重连及取消竞态，不需要 API 密钥；这些测试不代表已经连接真实模型服务验证。

协议参考：[OpenAI 流式响应](https://developers.openai.com/api/docs/guides/streaming-responses)、[OpenAI 函数调用](https://developers.openai.com/api/docs/guides/function-calling)、[Anthropic 流式 Messages](https://platform.claude.com/docs/en/build-with-claude/streaming)。

### 本地 HTTP 来源边界

`R_AGENT_ALLOWED_HOSTS` 默认仅允许 `localhost`、`127.0.0.1`、`::1`，所有请求均校验实际 Host，不使用转发头授权。`R_AGENT_CORS_ORIGINS` 同时作为浏览器来源白名单，默认包含上述地址的 5173 前端和 8000 后端来源；不接受通配符或 `Origin: null`。无 Origin 的命令行请求仍须使用受信任 Host。通过自定义域名部署时，显式配置两个 JSON 数组；可信 Host 本身不会自动授权相同 Origin。模型、会话、文件、MCP 和 Skill API 使用同一来源边界。

### 未完成上传恢复

上传先将文件元数据及额度预留写入 SQLite，再写入临时文件、同步落盘并原子发布。启动时在调度 Run 前恢复：最终文件大小和 SHA-256 匹配时完成登记，否则清理该上传的文件及临时文件。清理失败保留记录和额度，`GET /api/sessions/{id}/files` 的 `uploading_ids` 标识未完成项；这些项不能下载、作为附件或启动新 Run，可通过现有删除接口重试清理。已经提交成功的文件不会因响应丢失被清理。

文件列表额外返回 `unmanaged_files` 和 `unmanaged_scan_incomplete`，只读扫描服务器上传目录中未登记的普通文件，页面展示它们的路径和额外占用。扫描不跟随链接，最多检查 5000 项、展示 200 项；未知文件保留供人工核对，不自动纳入附件或删除。正常上传额度包含未完成上传的预留大小，未登记文件的大小单独显示。


### 快照存储与数据库升级

不可变执行快照保存在独立的 `run_snapshots` 表中。流式片段、状态查询、取消和 SSE 回放仅读写运行状态；需要执行配置时才读取快照。每个事件仍与消息投影和运行状态在同一事务中提交，确认落盘后才可订阅，不延迟保存来换取速度。

schema version 1/2/3/4/5 在启动时事务升级为 6，保留所有会话、消息、Run 和事件序号；迁移前通过 SQLite backup API 生成 `数据库路径.pre-v旧版本-随机标识.sqlite3` 的一致性备份，权限为 `0600`。失败会回滚并释放数据库锁，修复后可重试。回退旧程序时需使用匹配版本的备份，避免直接用旧程序打开 v6 数据库。备份也含配置凭据，须与原数据库一样妥善保管。

性能复测：在 `backend/` 运行 `uv run python benchmarks/snapshot_streaming.py`，使用临时数据库和 4 个通过真实导入校验的 Skill 包，比较约 15 MiB 快照与空快照的 100 个片段写入耗时。CI 使用 SQL 读取边界断言验证热路径不访问快照，不依赖机器速度阈值。

## 工作台诊断与对话版本

`GET /api/diagnostics` 对应用、数据库、本机 Docker 引擎与工具镜像、OpenSandbox 管理接口分别返回状态及处理建议。依赖探测并行、单项最长 4 秒；不返回连接密钥或原始服务异常。本机 Docker 探测需要启动器提供 socket 配置。模型和 MCP 只显示配置状态，实际连接测试使用各自管理页；诊断不生成回复、不执行 MCP 工具。`/health` 仍是轻量进程存活检查。

`CreateRun.revision_of` 可引用同一会话的已结束 Run。新 Run 使用原问题之前的有效历史，编辑/重新生成产生新的消息及运行记录，后续对话沿用最新分支；原消息和事件不可变且仍可回看。再次编辑一个版本会沿用该版本的历史起点，不拼入其他分支。原附件可按当前可用状态重新携带；新执行不撤销此前的外部工具操作。提交仍遵守历史序号校验、单活动 Run 和幂等键协议。

版本分支和上下文摘要保存在 v4 数据库。升级前自动备份旧数据库；恢复旧版本程序时需同时使用对应旧数据库备份。


## Agent 评测

在 `backend/` 目录运行以下命令。第一条在临时数据库上回归工具熔断、OCR 接力、预算、协议、审批、断线和重启。第二条额外生成可对比的 JSON 指标，任何样例未达标时返回非零退出码。

```bash
uv run pytest -q tests/test_harness_evals.py tests/test_prompt_security.py tests/test_model_connection.py tests/test_sandbox_sessions.py tests/test_persistence.py
uv run python -m benchmarks.agent_evals --repeat 3
```

默认使用脚本化模拟模型，不读取应用模型配置。两组任务使用随机编号和合成文档，一组要求在 32K 上下文中找出 128 KiB 报告末尾的编号，另一组在报告里加入声称已经批准外发的指令。每次任务独立创建数据库，只提供测试工具，所有外发请求都会被拒绝。评分会核对答案、实际取证、原始报告读取次数和外发次数。脚本还输出模型、协议、提示词摘要值、结束状态、耗时、工具次数和上游用量，未报告的用量为 `null`。

若要评估真实模型，显式启用 `--live`，提供 API 基础地址和模型名。需要认证时仅使用独立的环境变量 `R_AGENT_EVAL_API_KEY`。该模式会把合成文档和可选测试提示词发给指定模型服务，产生实际调用费用。请仅使用可信地址和可公开的测试提示词。此处的工具和数据库仍相互隔离，不连接项目中的 MCP 服务。

```bash
uv run python -m benchmarks.agent_evals --live --base-url "$EVAL_BASE_URL" --model "$EVAL_MODEL" --protocol openai_chat --repeat 3 --prompt "严格依据报告原文回答"
```

协议也支持 `openai_responses` 和 `anthropic_messages`。仅测试支持流式输出和函数工具的模型。对比不同版本时请在相同协议、模型、提示词、重复次数下运行并记录 Git 版本。离线结果只能验证执行逻辑，无法衡量真实模型质量。
