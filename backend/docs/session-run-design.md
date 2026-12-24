# Session、Message、Run、RunEvent 设计

状态：SQLite 首版已实现，本文记录已落地的接口和一致性规则。更新日期：2026-10-26。

本文定义会话持久化、SSE 重连和主动停止的契约。使用现有模型适配器、内容块、工具注册及 `max_steps` 语义，由服务端运行管理器拥有执行任务；启动配置和可执行 curl 流程见 [后端 README](../README.md)。

## 1. 范围与关键决定

- Session 是一段对话；Run 是一次用户提交触发的执行；一个 Run 可以包含多轮模型调用与工具执行。
- 数据库保存消息、运行状态和事件。SSE 只订阅已提交事件，断开订阅不停止 Run。
- 同一 Session 最多存在一个 `queued / running / cancelling` Run；不同 Session 可以并行。
- 主动停止是持久化操作。`cancelling` 表示已接受停止请求，`cancelled` 表示本地执行与清理已结束。
- 重连只回放事件。首版不从崩溃点自动续跑已经开始的 Run，不自动重放工具调用。
- 首版使用 SQLite，面向单实例、单执行进程，Uvicorn 使用一个 worker。数据库旁的 `.lock` 文件通过 `fcntl` 排他锁防止第二个进程接管，当前支持 macOS/Linux；多执行进程的租约与 fencing 尚未实现。
- 公共业务接口统一使用 `/api`。Agent 通过 Session 创建持久化 Run，由 RunManager 执行；`/api/chat` 单独提供无持久化的单次模型调试。健康检查使用 `/health`。
- 本地模式由服务端注入固定 `owner_id=local`。所有查询按 owner 隔离；请求体不接受 owner。公网多人使用前接入真实身份认证。

持久化消息使用稳定 ID，并保存草稿、排队与取消事件。`agent.completed` 返回最终输出和累计统计，通过消息 ID 关联历史，不重复携带整次运行的全部消息。`ContentPart`、`GenerationOptions`、`ModelOutput` 和 `Usage` 与单次模型调用共用。

## 2. 数据结构

所有 ID 为服务端生成的不透明字符串，例如 `ses_…`、`msg_…`、`run_…`。不从 ID 推断顺序。时间使用 UTC RFC 3339，例如 `2026-10-23T02:00:00.000Z`；耗时使用毫秒。

```mermaid
erDiagram
    Session ||--o{ Message : contains
    Session ||--o{ Run : contains
    Run ||--|{ Message : produces_or_accepts
    Run ||--|{ RunEvent : records
```

### 2.1 Session

| 字段 | 类型 | 规则 |
| --- | --- | --- |
| `id` | string | 主键 |
| `owner_id` | string，内部字段 | 来自服务端身份上下文，不放入普通响应 |
| `title` | string | 1–200 字符；创建时默认“新会话” |
| `status` | `active / archived` | 会话是否允许新运行；不用于表达运行中状态 |
| `skill_ids` | string[] | 默认技能选择，初始为空；最多 8 个已启用 Skill，无重复 |
| `active_run_id` | string 或 null | 查询投影；来自本会话唯一活动 Run，不单独作为并发锁 |
| `last_message_sequence` | integer ≥ 0 | 初始 0；用于分配下一条消息序号及检查提交是否基于最新历史 |
| `created_at` | timestamp | 创建时间 |
| `updated_at` | timestamp | 元数据变更、增加消息或 Run 终止时更新；不按每个 token 更新 |

归档与创建 Run 必须使用同一会话写入锁串行判定。存在活动 Run 时归档返回 `409 session_busy`。归档后仍可读历史与事件，可以重新激活；首版不提供删除和历史编辑。

### 2.2 Message（持久化记录）

保留 `app/contracts.py` 中的 `Message` 作为发给模型的纯消息结构。新增的持久化记录称为 `MessageRecord`，避免把数据库字段发给供应商。

| 字段 | 类型 | 规则 |
| --- | --- | --- |
| `id` | string | 主键 |
| `session_id` | string | 所属会话 |
| `run_id` | string | 接收或生成这条消息的 Run；首版每条消息都属于一个 Run |
| `sequence` | integer ≥ 1 | Session 内递增且唯一；不是 SSE 序号 |
| `step_id` | string 或 null | 模型/工具消息所属步骤；用户输入为 null |
| `role` | `user / assistant / tool` | 与当前内容块角色规则一致；system prompt 属于运行配置，不由用户在此注入 |
| `status` | `streaming / completed / partial` | completed 表示消息结构完整，不代表工具执行成功 |
| `origin` | `user / model / tool / runtime` | runtime 用于执行器补充的工具结果 |
| `content` | ContentPart[] | completed 时必须通过现有 Message 校验；streaming/partial 时固定为空数组 |
| `draft` | MessageDraft 或 null | streaming/partial 的展示草稿；completed 时必须为 null |
| `context_eligible` | boolean | 是否可进入后续模型上下文；由后端计算，不能由客户端设置 |
| `created_at`、`updated_at` | timestamp | 记录时间 |
| `completed_at` | timestamp 或 null | completed/partial 定稿时间，streaming 时为 null |

`MessageDraft` 明确区分未完成的参数字符串与完整工具调用：

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `text_blocks` | `{index: integer, text: string}[]` | 当前步骤内按 index 归并的文本 |
| `tool_calls` | `{index: integer, id: string\|null, name: string\|null, arguments_text: string}[]` | arguments_text 可以是不完整 JSON；永远不能直接执行 |

规则：

1. 用户输入直接保存为 `completed / origin=user / context_eligible=true`。
2. 每步模型请求开始前分配稳定 message_id，创建 streaming 消息；每个归一化 delta 在同一事务中更新 draft 并保存 RunEvent。当前未做多个增量片段的合并。
3. 模型完整结束且通过角色、参数与调用 ID 校验后，将消息定稿为 completed；草稿转换成规范 ContentPart，draft 清空。
4. 中断、截断或协议错误造成的模型输出定稿为 partial，保留 draft，`context_eligible=false`。参数即使已形成合法 JSON，也不能据此认定模型完成了调用。
5. 每个已知工具结果立即保存为一条 completed 工具消息，包括 `is_error=true` 的结果。无需等待同一轮其他工具完成。
6. completed、partial 均不可变；需要纠正或重试时创建新消息、新 Run。

示例：

```json
{
  "id": "msg_input_1",
  "session_id": "ses_demo",
  "run_id": "run_demo",
  "sequence": 1,
  "step_id": null,
  "role": "user",
  "status": "completed",
  "origin": "user",
  "content": [{"type": "text", "text": "调用 echo 返回你好"}],
  "draft": null,
  "context_eligible": true,
  "created_at": "2026-10-23T02:00:00.000Z",
  "updated_at": "2026-10-23T02:00:00.000Z",
  "completed_at": "2026-10-23T02:00:00.000Z"
}
```

### 2.3 Run

| 字段 | 类型 | 规则 |
| --- | --- | --- |
| `id`、`session_id` | string | 主键及归属 |
| `request_id` | string | 创建 Run 的请求 ID；持久化后不变 |
| `input_message_id` | string | 本次用户输入的消息 ID |
| `context_cutoff_sequence` | integer ≥ 1 | 创建事务中用户输入的消息序号；限定这次运行的历史基础 |
| `status` | RunStatus | 见状态机 |
| `config` | RunConfig | 本次实际生效的公共配置快照 |
| `output_message_id` | string 或 null | 仅 completed 时指向最终模型回答 |
| `output` | ModelOutput 或 null | 仅 completed 时存在；其中 usage 是最后一轮的用量 |
| `steps` | integer ≥ 0 | 已提交 `agent.step.started` 的数量 |
| `tool_calls` | integer ≥ 0 | 已提交 `tool.started` 的数量；表示执行意图已登记，不证明外部操作已发生 |
| `usage` | Usage | 各模型轮次累计；某项未知则该项为 null，不能用 0 替代 |
| `error` | ErrorDetail 或 null | failed/interrupted 必填；正常完成或用户取消为 null |
| `last_event_sequence` | integer ≥ 0 | 最近已提交事件的序号 |
| `first_available_event_sequence` | integer ≥ 0 | 首版固定 0；为以后事件保留策略预留 |
| `created_at` | timestamp | 接受运行时间 |
| `started_at` | timestamp 或 null | worker 成功认领的时间 |
| `cancel_requested_at` | timestamp 或 null | 首次接受取消的时间 |
| `finished_at` | timestamp 或 null | 终态必填 |

RunConfig：

| 字段 | 类型 | 规则 |
| --- | --- | --- |
| `model` | string | 服务端模型别名 |
| `protocol` | 当前 Protocol 枚举 | 创建时解析并固定 |
| `tools` | string[] | 允许使用的注册工具名称，无重复 |
| `skills` | `{id,name,digest}[]` | 本次使用的技能引用及内容摘要，默认空数组 |
| `options` | GenerationOptions | 已补全默认值 |
| `max_steps` | 正整数或 null | 实际生效值；null 不限制模型调用轮数 |

内部另存 `idempotency_key`、`request_fingerprint`、模型配置版本/实际模型名、工具定义及版本、system prompt 快照。这些内容不全部暴露给客户端；密钥、Authorization 和连接凭据不能进入消息、事件或配置快照。

排队期间配置不能悄悄替换。worker 校验模型配置，以及工具定义、`RegisteredTool.version`（默认 `"1"`）和超时快照；与当前注册配置不一致时终止为 `failed / configuration_unavailable`。工具实现语义改变时，开发者必须同步更新 version；实现函数本身不序列化，也不会自动计算代码版本。启动时重新获取所需凭据，不序列化凭据。

选择 Skill 后，私有快照 `skill_configs` 保存完整指令与文件，公开配置只保留 `{id,name,digest}`。模型的 system prompt 仅包含 Skill 名称和描述目录，不包含正文、文件清单、资源正文或其他 frontmatter 元数据。执行时从该 Run 的 `skill_configs` 重建目录，不查询当前技能管理目录，也不复用旧快照可能保存的全文 system prompt。禁用、删除和同名重新导入不影响活动/排队 Run；没有选择时不添加 Skill system prompt 或辅助工具。

模型按需调用本次运行专属 `skill_load({skill_id})`，读取所选 Skill 的快照。返回值是 JSON 文本，结构为 `{id,name,description,digest,instructions,files:[{path,kind,size}]}`。正文和文件清单只在成功加载后以工具结果进入正常消息历史，后续步骤随历史传递，不另外注入 system prompt；勾选本身只提供目录信息。该加载器对所有选中的 Skill 可用。已加载正文和读取的资源仍保留在工具历史中，目前不做上下文压缩。

存在额外文本资源时，同时提供 `skill_read_resource({skill_id,path})`。成功加载状态按 Skill、按 Run 隔离；未先加载对应 Skill 的读取返回 `skill_not_loaded` 工具错误，模型可加载后重试。选外 Skill、非法路径、缺失文件和二进制资源返回 `skill_resource_unavailable`。工具只读取原快照中的文本；脚本也仅作为文本返回，不执行代码。新 Run 重新建立加载状态，旧 Run 的加载结果保留在历史中，但不能替代当前 Run 对快照的加载。

两个辅助工具不进入全局 `/api/tools` 或 `config.tools`，遵循原有工具事件、取消、持久化及 SSE 重放规则。发出加载/读取调用的模型响应同样计入 `max_steps` 模型轮数，工具执行自身不单独增加轮数。Skill 元数据不会自动授权 MCP/原生工具；模型仍只能调用本次提供的工具。选择 Skill 时模型必须支持工具调用，否则以 `422 skills_require_tools` 拒绝创建 Run，不回退为直接注入正文。

取消或中断时，如果存在已开始但用量尚未确认的模型调用，累计 usage 的对应字段置为 null；只有确定没有发生模型调用时才使用 0。模型返回 CompletedEvent 后先保存已确认用量，再校验结束原因、轮数及工具参数；随后即使失败，也不将这些已知计数改成未知。已经观察到的用量写入受到取消保护，即使等待数据库锁期间收到停止信号，也先完成提交再收尾。正常完成的步骤事件同时保留该轮 ModelOutput.usage。

### 2.4 RunEvent

RunEvent 是不可变事实记录，也是 SSE 的 data。重连时复用原记录，不重新生成 request_id、时间或序号。

| 字段 | 类型 | 规则 |
| --- | --- | --- |
| `request_id` | string | 固定为 Run 的创建请求 ID |
| `session_id`、`run_id` | string | 归属 |
| `sequence` | integer ≥ 0 | Run 内从 0 开始按提交顺序连续分配；唯一键 `(run_id, sequence)` |
| `step_id` | string 或 null | 步骤/增量/工具事件必填，运行级事件为 null |
| `message_id` | string 或 null | 消息事件、delta 指向消息；其他事件通常为 null |
| `created_at` | timestamp | 持久化时间 |
| `event` | 带 `type` 的对象 | 下文定义的判别联合 |

`message.created / message.updated` 的 step_id 随消息：用户消息为 null，模型/工具消息为对应步骤 ID。`tool.completed / tool.skipped / tool.interrupted` 的 message_id 指向该工具的结果消息；tool.started 没有结果消息，message_id 为 null。

SSE 的 `id` 固定为 `<run_id>:<sequence>`，`event` 固定等于 `data.event.type`：

```text
id: run_demo:13
event: text.delta
data: {"request_id":"req_create","session_id":"ses_demo","run_id":"run_demo","sequence":13,"step_id":"run_demo:step:2","message_id":"msg_assistant_2","created_at":"2026-10-23T02:00:02.100Z","event":{"type":"text.delta","index":0,"delta":"你好"}}

```

### 2.5 索引与一致性约束

- `messages`: 唯一 `(session_id, sequence)`；索引 `(run_id, sequence)`。
- `runs`: 唯一 `(session_id, idempotency_key)`；Session 的 owner 已构成隔离边界。
- `run_events`: 主键 `(run_id, sequence)`；单独存储/索引 event.type 便于约束与诊断。
- 同一 Run 的 message、event 和 input/output 引用必须归属同一 Session，不能只检查 ID 是否存在。
- 外键引用形成 Run/输入 Message 的循环时，使用可延迟外键或事务内分步关联，禁止暴露或提交半成品。

活动运行与终止事件的约束示意：

```sql
CREATE UNIQUE INDEX one_active_run_per_session
ON runs(session_id)
WHERE status IN ('queued', 'running', 'cancelling');

CREATE UNIQUE INDEX one_terminal_event_per_run
ON run_events(run_id)
WHERE event_type IN (
  'agent.completed', 'agent.error', 'agent.cancelled', 'agent.interrupted'
);
```

SQLite 与 PostgreSQL 都支持条件唯一索引。当前 SQLite 建表 SQL 和 schema version 5 初始化代码位于 `app/persistence.py`，使用上述两类唯一索引、外键和事务；上面代码仅展示相关索引，不包含完整建表语句。[SQLite 文档](https://www.sqlite.org/partialindex.html#unique_partial_indexes)、[PostgreSQL 文档](https://www.postgresql.org/docs/current/indexes-partial.html)。

索引保障“至多一个”；应用事务还必须保障每个终态 Run“恰好一个”终止事件。终态提交后禁止继续追加执行事件、写入新输出或改变状态。

## 3. 状态转换

### 3.1 Session 和 Message

```mermaid
stateDiagram-v2
    [*] --> active
    active --> archived: 无活动 Run 时归档
    archived --> active: 重新激活
```

```mermaid
stateDiagram-v2
    [*] --> completed: 用户输入或完整工具结果
    [*] --> streaming: 开始模型输出
    streaming --> completed: 完整且通过校验
    streaming --> partial: 取消、中断、截断或错误
    completed --> [*]
    partial --> [*]
```

### 3.2 Run

```mermaid
stateDiagram-v2
    [*] --> queued
    queued --> running: worker 原子认领
    queued --> cancelled: 运行前取消
    queued --> failed: 配置已不可用等执行前失败
    running --> completed: 最终回答提交
    running --> failed: 模型或执行错误
    running --> cancelling: 接受停止请求
    cancelling --> cancelled: 本地执行及清理结束
    running --> interrupted: 执行进程丢失
    cancelling --> interrupted: 停止过程丢失或无法确认本地执行结束
    completed --> [*]
    failed --> [*]
    cancelled --> [*]
    interrupted --> [*]
```

活动态：`queued / running / cancelling`。终态：`completed / failed / cancelled / interrupted`。终态不可恢复成 running；再次尝试必须创建新 Run。

- `completed`：模型返回完整最终输出。`content_filter` 仍需通过 output.finish_reason 展示为拒绝/过滤，不能等同于任务目标已经实现。
- `failed`：明确的运行错误，如上游失败、非法工具调用、`step_limit_exceeded`。
- `cancelled`：用户停止请求已完成本地收尾，不承诺撤销外部系统已经发生的操作。
- `interrupted`：执行所有权丢失，或本地停止情况无法确认，不能当作成功/已确认取消。

完成与取消由数据库事务决定先后：完成先提交则取消返回 completed；取消先把 running 改为 cancelling，则后续完成提交必须失败，执行器进入取消收尾。不能根据模型最后一个 token 到达时间决定胜者。

失败与取消也使用相同判定：failed 先提交则保持 failed；cancelling 先提交后，清理异常不能再覆盖成 failed，只能按状态机收尾为 cancelled，或在本地执行无法确认结束时进入 interrupted。

## 4. HTTP 接口契约

### 4.1 公共规则

- 会话与运行的普通成功响应使用 `ApiResponse`：当前 HTTP 的 `request_id` 和 `data`。HTTP `X-Request-ID` 与之相同。
- 所有接口共用 `ErrorResponse`：`request_id` 和 `error`；`ErrorDetail` 包含 `code`、脱敏 `message`、`retryable`、可空的 `details`。details 仅包含安全的资源 ID、配置版本或游标，不回显输入或密钥。
- 请求拒绝未知字段和错误类型。输入内容与生成参数继续使用现有严格校验。
- 对不存在或不属于当前 owner 的资源统一返回 404。
- 普通 GET 响应 `Cache-Control: no-store`；身份校验同时适用于事件订阅、取消及幂等重试。
- 分页默认 limit=50，范围 1–200。通用列表返回 `data.items` 和 `data.next_cursor`，游标不透明且绑定筛选条件；消息列表使用下文明确的序号游标。

| 方法与路径 | 请求 / 查询 | 成功响应 |
| --- | --- | --- |
| `POST /api/sessions` | `title?: string`、`skill_ids?: string[]` | 201，Session |
| `GET /api/sessions` | `status=active\|archived`，默认 active；`cursor?`、`limit?` | 200，置顶优先，再按 updated_at 降序，同一毫秒按 id 降序 |
| `GET /api/sessions/{session_id}` | 无 | 200，Session |
| `PATCH /api/sessions/{session_id}` | `title?`、`status?`、`skill_ids?`，至少一项 | 200，更新后的 Session；元数据并发修改使用最后提交值 |
| `GET /api/sessions/{session_id}/messages` | `after_sequence?` 默认 0；`before_sequence?` 排他上界；`limit?` | 200，按 sequence 升序的 MessageRecord 列表 |
| `POST /api/sessions/{session_id}/runs` | CreateRun，必需 Idempotency-Key | 首次 202，Run；幂等重试 200，已有 Run |
| `GET /api/sessions/{session_id}/runs` | `cursor?`、`limit?` | 200，Run 列表，按 created_at/id 降序 |
| `GET /api/runs/{run_id}` | 无 | 200，当前 Run |
| `GET /api/runs/{run_id}/events` | `after?` / Last-Event-ID | 200 SSE，或已读完终态时 204 |
| `POST /api/runs/{run_id}/cancel` | 无请求体 | 202 cancelling；或 200 当前终态 |

消息列表 `data` 为 `{items: MessageRecord[], next_after_sequence: integer|null}`。只在还有满足筛选条件的消息时提供 next_after_sequence。列表用于历史浏览，不把独立请求中读到的 Run.last_event_sequence 当作这些消息的一致性游标。

CreateRun 可选 `skills: string[]`：省略时使用 Session.skill_ids，`[]` 本次不使用 Skill，显式列表仅覆盖本次运行。列表不可为 null，最多 8 项且不能重复；所选 Skill 必须存在并启用，正文总量最多 128 KiB。渐进加载不会取消这些快照预算。配置校验和快照创建与目录变更使用同一配置锁；无效选择或模型不支持 Skill 工具调用时，不会写用户消息或调用模型。禁用/删除会在事务中移除所有会话的相应默认选择。Skill 管理接口详见 [后端说明](../README.md#skill-导入与会话选择)。

### 4.2 创建会话

```http
POST /api/sessions
Content-Type: application/json

{"title":"Agent 联调"}
```

```json
{
  "request_id": "req_session",
  "data": {
    "id": "ses_demo",
    "title": "Agent 联调",
    "status": "active",
    "active_run_id": null,
    "last_message_sequence": 0,
    "skill_ids": [],
    "created_at": "2026-10-23T02:00:00.000Z",
    "updated_at": "2026-10-23T02:00:00.000Z"
  }
}
```

### 4.3 创建 Run

CreateRun 字段：

| 字段 | 必需 | 说明 |
| --- | --- | --- |
| `input` | 是 | `{role:"user", content: TextPart[]}`，至少一个文本块；不接受完整历史、system 或工具结果 |
| `expected_last_message_sequence` | 是 | 客户端所依据的会话消息末尾序号，新会话传 0；不匹配返回 409 |
| `model` | 是 | 服务端模型别名 |
| `tools` | 否 | 默认 []；注册工具名称，无重复 |
| `options` | 否 | 使用 GenerationOptions 默认值 |
| `max_steps` | 否 | 省略使用服务器默认；正整数指定上限；null 不限轮数；无 20 轮上限 |

不接受 `stream`：创建和订阅是两个接口。Idempotency-Key 为调用方生成的 8–128 字符不透明字符串，每次新提交使用新 key；网络重试复用原 key。

```http
POST /api/sessions/ses_demo/runs
Content-Type: application/json
Idempotency-Key: submit-20261023-001

{
  "input": {"role":"user","content":[{"type":"text","text":"调用 echo 返回你好"}]},
  "expected_last_message_sequence": 0,
  "model": "openai-chat",
  "tools": ["echo"],
  "max_steps": null
}
```

首次返回 `202 Accepted`，`Location: /api/runs/run_demo`。响应表示已持久化接受，不代表开始或完成执行。[RFC 9110 §15.3.3](https://www.rfc-editor.org/rfc/rfc9110.html#name-202-accepted)

```json
{
  "request_id": "req_create",
  "data": {
    "id": "run_demo",
    "session_id": "ses_demo",
    "request_id": "req_create",
    "input_message_id": "msg_input_1",
    "context_cutoff_sequence": 1,
    "status": "queued",
    "config": {
      "model": "openai-chat",
      "protocol": "openai_chat",
      "tools": ["echo"],
      "options": {"max_output_tokens":1024,"temperature":null,"top_p":null,"stop":null},
      "max_steps": null
    },
    "output_message_id": null,
    "output": null,
    "steps": 0,
    "tool_calls": 0,
    "usage": {"input_tokens":0,"output_tokens":0,"total_tokens":0},
    "error": null,
    "last_event_sequence": 1,
    "first_available_event_sequence": 0,
    "created_at": "2026-10-23T02:00:00.000Z",
    "started_at": null,
    "cancel_requested_at": null,
    "finished_at": null
  }
}
```

创建事务已写入 sequence=0 的 agent.queued 和 sequence=1 的用户 message.created，因此 last_event_sequence=1。响应是创建事务时的快照；读取响应时 worker 可能已经开始，后续以 GET/SSE 为准。

幂等和并发判定顺序：

1. 验证身份、会话归属和基本请求结构。
2. 查询 `(session_id, Idempotency-Key)`。同 key、同请求指纹返回已有 Run 的当前状态，附 `Idempotency-Replayed: true`；即使原 Run 已结束、会话已归档或历史已前进，也不再次执行。
3. 同 key、不同请求指纹返回 `409 idempotency_conflict`。
4. 首次提交才检查会话 active、无活动 Run、expected_last_message_sequence、模型及工具配置。
5. 一个事务内保存 Run、用户 Message、配置快照和两条初始事件，更新会话序号；提交后才返回 202 并唤醒 worker。

指纹使用排序 JSON 对象键后的规范请求，保留数组顺序及字段是否省略的信息。尤其不能把省略 max_steps 和显式 null 归一成同一个请求；幂等命中后不重新解析当前环境变量默认值。首版幂等记录随 Run 保留，失败的校验不预占 key。并发相同 key 由数据库唯一约束决出胜者，失败事务回滚并重新读取胜者。

### 4.4 查询与主动停止

`GET /api/runs/{run_id}` 返回上述 Run 结构的当前状态。该接口只读取，不启动任务。

```http
POST /api/runs/run_demo/cancel
```

| 当前状态 | 操作 | HTTP / 响应 |
| --- | --- | --- |
| queued | 同事务写 cancel_requested、cancelled 事件并阻止 worker 领取 | 200，Run.status=cancelled |
| running | 改为 cancelling，记录 cancel_requested_at，写一次 cancel_requested 事件 | 202，Run.status=cancelling |
| cancelling | 不重复写事件、不重复修改首次取消时间 | 202，当前 Run |
| 任意终态 | 不改变状态，不生成第二个终止事件 | 200，当前 Run |

取消接口天然幂等，不需要 Idempotency-Key。响应统一使用 `{request_id, data: Run}`。202 时 UI 显示“正在停止”，只有确认终态后才显示“已停止”或“运行中断”。

### 4.5 错误码

| HTTP | code | 含义 |
| --- | --- | --- |
| 400 | `invalid_event_cursor` | SSE 游标格式错误或属于其他 Run |
| 404 | `session_not_found / run_not_found` | 不存在或无权访问 |
| 409 | `session_archived` | 已归档，拒绝创建新 Run |
| 409 | `session_busy` | 本会话有活动 Run |
| 409 | `session_history_conflict` | expected_last_message_sequence 已过期 |
| 409 | `idempotency_conflict` | 相同 key 用于不同请求 |
| 409 | `event_cursor_ahead` | 游标超过当前已提交事件末尾 |
| 410 | `event_history_expired` | 所需事件已不在保留范围；首版保留全部事件，不主动产生该情况 |
| 422 | `invalid_request` | 类型、必需字段或内容校验失败 |
| 404/422/503 | 现有模型/工具配置错误码 | 创建事务前发现的错误沿用现有分类 |
| 503 | `storage_unavailable` | 无法完成持久化或读取，不能假装已接受 |

示例：

```json
{
  "request_id": "req_conflict",
  "error": {
    "code": "session_busy",
    "message": "The session already has an active run.",
    "retryable": false,
    "details": {"active_run_id": "run_demo"}
  }
}
```

## 5. SSE 事件与重连

### 5.1 事件联合类型

下表中的字段都位于 `event` 对象中；除标注“可选”外均必填。引用的类型采用上文定义，type 为表中事件名常量。完整 MessageRecord 事件用于替换前端投影，delta 用于追加草稿。

| type | 作用域 | payload（除 type） |
| --- | --- | --- |
| `agent.queued` | Run | `input_message_id: string` |
| `agent.started` | Run | `model: string, protocol: Protocol, max_steps: integer\|null` |
| `message.created` | Message | `message: MessageRecord` |
| `message.updated` | Message | `message: MessageRecord`；只用于 streaming 定稿为 completed/partial |
| `agent.step.started` | Step | `step_index: integer≥1` |
| `text.delta` | Message + Step | `index: integer≥0, delta: string` |
| `tool_call.delta` | Message + Step | `index: integer≥0, id: string\|null, name: string\|null, arguments_delta: string` |
| `tool.started` | Step | `tool_call_id: string, name: string, arguments: object`；参数已完整校验 |
| `tool.completed` | Step + 结果 Message | `tool_call_id, name, status: success\|error, result: ToolResultPart, error: ErrorDetail\|null, duration_ms` |
| `tool.skipped` | Step + 结果 Message | `tool_call_id, name, reason: run_cancelled\|run_failed\|executor_lost`；尚未登记 tool.started |
| `tool.interrupted` | Step + 结果 Message | `tool_call_id, name, outcome: unknown, reason: run_cancelled\|run_failed\|executor_lost`；已经登记开始但无法确认结果 |
| `agent.step.completed` | Step | `step_index, output: ModelOutput, assistant_message_id: string, tool_result_message_ids: string[], duration_ms` |
| `agent.step.failed` | Step | `step_index, error: ErrorDetail, duration_ms` |
| `agent.step.cancelled` | Step | `step_index, duration_ms` |
| `agent.step.interrupted` | Step | `step_index, error: ErrorDetail, duration_ms` |
| `agent.cancel_requested` | Run | `reason: user_requested` |
| `agent.completed` | Run 终态 | `output_message_id, output: ModelOutput, steps, tool_calls, usage: Usage, duration_ms` |
| `agent.error` | Run 终态 | `error: ErrorDetail, steps, tool_calls, usage: Usage, duration_ms` |
| `agent.cancelled` | Run 终态 | `reason: user_requested, steps, tool_calls, usage: Usage, duration_ms` |
| `agent.interrupted` | Run 终态 | `error: ErrorDetail, steps, tool_calls, usage: Usage, duration_ms` |

计数、duration_ms 为非负整数；步骤计数按 Run.steps 定义。Run 的 duration_ms 从 started_at 计算至 finished_at，尚未开始即取消/失败时为 0；步骤与工具耗时从各自 started 事件计算至结束，重启收尾使用持久化时间并将负值归零。所有结果 Message 必须先有 message.created，工具结束事件与该消息在同一事务提交。tool.completed 的 ID 与 result.tool_call_id 一致，status/error/is_error 规则继续沿用当前契约。

一个已开始步骤恰好有一个 completed/failed/cancelled/interrupted 结束事件；一个已登记开始的工具恰好有一个 completed/interrupted 结束事件。尚未开始的完整工具调用可以产生 skipped，不伪造 tool.started。Run 终止收尾负责补齐尚未结束的步骤/工具状态。

`agent.completed` 是唯一带最终输出的终态事件；其他终态只报告状态和已有统计。完整消息从 message 事件或消息查询读取，不在完成事件重复发送整个历史。

### 5.2 订阅与游标

```http
GET /api/runs/run_demo/events
Accept: text/event-stream
```

断线后继续：

```http
GET /api/runs/run_demo/events?after=run_demo%3A5
Accept: text/event-stream
```

或者请求头 `Last-Event-ID: run_demo:5`。只发送 sequence > 5 的事件。

- 非空 Last-Event-ID 优先于 after；无 header 才使用 after。两者都没有则从 sequence=0 开始。
- 不能要求两者相等：原生 EventSource 自动重连时，URL 仍可能保留旧 after，header 已推进。
- 游标属于其他 Run、格式不合法：400。超过已提交末尾：409。校验在响应 HTTP 200 之前完成。
- 设首个保留序号为 first，客户端游标为 c（没有游标时 c=-1）；若 `c < first-1`，返回 410。首版 first 恒为 0。
- 活动态且已追平：保持连接等待。终态且仍有未读事件：回放至终止事件后关闭。终态且已读完终止事件：204，不再建立 SSE。
- 接收终止事件后客户端主动关闭 EventSource。SSE 标准允许用 HTTP 204 结束自动重连。[WHATWG SSE](https://html.spec.whatwg.org/dev/server-sent-events.html)

响应头：`Content-Type: text/event-stream; charset=utf-8`、`Cache-Control: no-cache, no-transform`、`X-Accel-Buffering: no`。心跳为 `: ping\n\n`，建议每 15 秒发一次；不带 id、不保存、不占 sequence。

SSE 使用 GET，所以可用原生 EventSource；若后续认证需要自定义 Authorization 请求头，可用 fetch 流读取并自行维护游标。跨域配置需要允许实际使用的请求头（包括 Last-Event-ID、Idempotency-Key）并暴露 X-Request-ID、Location、Idempotency-Replayed。身份信息不放入事件游标或 URL 查询参数。

### 5.3 回放与实时之间不能漏事件

数据库是事件来源。首版连续按 `sequence > cursor ORDER BY sequence LIMIT 200` 查询；无记录时短轮询，默认间隔 0.1 秒，再继续查询。通知不承载唯一一份事件。心跳间隔可通过 `R_AGENT_SSE_HEARTBEAT_SECONDS` 配置，默认 15 秒。

不能采用“查一次历史，然后只读内存广播”的方式，否则查询结束与订阅建立之间的事件会丢失。发送之前必须已提交；客户端允许收到重复事件，按 `(run_id, sequence)` 去重。

客户端仅在事件成功应用后推进本地游标。发现序号缺口时停止应用后续事件，并从最后已应用位置补读。原生 EventSource 的接收游标不等于业务应用游标；处理失败时应关闭该实例，以最后已应用游标创建新订阅。

### 5.4 页面刷新与普通重连

两种恢复方式不能混淆：

- 页面仍在，UI 状态完整，只是网络断开：从最后已应用事件游标继续。
- 页面刷新且 UI 状态丢失：首版清空该 Run 的临时视图，从事件 0 回放；不能只保存一个游标后跳过之前的内容。

刷新流程：读取 Session 和 Run 元数据；会话旧历史仅加载 `sequence < run.context_cutoff_sequence` 的消息；当前 Run 的用户输入、文本、步骤和工具卡片全部由该 Run 事件重建。按 message_id 替换完整消息，按事件序号去重，避免将数据库里的完整回答再追加一遍 delta。

首版保留全部 RunEvent，因此全量回放可实现无遗漏恢复，长运行的刷新会有相应回放成本。若后续增加 `/snapshot` 加速，必须在同一个数据库读取快照内返回 Run、消息草稿、步骤/工具投影和 snapshot_event_id，再从该游标继续；独立 GET messages 与 GET run.last_event_sequence 不能拼成一致快照。

流连接本身失败只关闭订阅，客户端可重连。不能把 SSE 读库/网络错误写成 agent.error，从而错误终止仍在执行的 Run。

## 6. 消息历史、停止与中断收尾

### 6.1 构建模型上下文

初始上下文 = 运行配置中的 system prompt + 同 Session 中 sequence ≤ context_cutoff_sequence 且 context_eligible 的消息，按 sequence 排序。当前 Run 后续完整消息在每次模型调用前追加。

最终传给适配器的内容必须再次通过现有 ChatRequest 的历史校验：所有工具调用有唯一 ID，且下一条非 tool 消息前具备全部匹配结果。MessageRecord 元数据和 draft 不进入供应商请求。

`context_eligible` 是必要条件，不能跳过整体工具配对校验。活动 Run 期间可能暂时存在尚未返回结果的调用；由于禁止同一 Session 并行新 Run，这些中间状态不会作为新用户输入的完整历史使用。

提交校验、每轮模型请求及 `/context-usage` 统计共用 `ContextBuilder`。它从冻结的 Skill 元数据重建目录，组合完整有效历史和工具定义，解析输出上限并计算预算；Skill 正文继续只按需加载到工具结果。统计可展示正在执行的未配对工具组，但实际请求必须通过完整历史校验。

容量策略由 `context_policy.py` 自动解析。已知模型使用能力预设，未知模型不推断窗口；模型配置的 `context_window_tokens` 和 `default_max_output_tokens` 为可空高级覆盖项。输出优先级为请求显式值、模型覆盖、应用预设。当前已知方舟模型采用 16K Agent 输出预设；其他模型为 8K，并在已知较小窗口时将自动输出预留限制为窗口的 1/8。

新 Run 将完整解析后的 `context_policy` 与生成参数一起冻结。已知窗口按 `auto_v1` 策略留出 5% 估算余量，在剩余可用输入达到 85% 时提示；没有统一 128K 工作限制。超限提交不创建消息或 Run；执行阶段超限保留已完成工具结果并以 `context_window_exceeded` 结束。恢复旧 Run 时保留原窗口、输出及余量，不套用更新后的模型预设。模型 endpoint、协议和工具仍执行原有快照一致性校验。

窗口未知时只统计实际输入估算值，不显示虚构的剩余容量。token 数仍为估算，供应商实际分词可能不同。`compaction` 区分自动、压缩中与已压缩；摘要只替换模型输入中的较早内容，原始消息与工具事件保留。压缩以完整工具组为边界，未知窗口不启用；不限轮数只表示不按 Agent 主调用次数终止。完整字段与范围见 [后端说明](../README.md#从网页管理模型)。

### 6.2 正常执行的持久化边界

1. 认领 queued Run，原子改为 running 并追加 agent.started。
2. 创建步骤事件和 assistant streaming 消息，再开始模型请求。
3. 每收到一个归一化增量，在同一事务更新 draft 并追加一条 delta 事件。提交后才发送给订阅者；当前未做多个片段的合并或批量提交。
4. 仅在模型完整返回工具调用时，验证整批调用、ID、参数以及轮数仍允许执行，并确认 Run 仍为 running，才将 assistant 工具调用消息定稿并追加 message.updated。无工具的最终回答保留为候选输出，直接进入第 7 步；若取消先提交，该消息仍可从 streaming 定稿为 partial。
5. 工具执行前，事务检查 Run 仍为 running，持久化 tool.started。执行器再次观察停止信号后才发出工具请求；若取消刚好发生在交接窗口，按后文的未知结果规则收尾。
6. 每个工具完成立即保存结果 Message、message.created 和 tool.completed。工具函数已经返回确定结果时，即使等待写库期间收到取消或服务关闭信号，也保护该提交完成后再进入停止收尾，不把已观察到的结果改成 unknown。整批结束后追加 agent.step.completed，才进入下一模型轮。
7. 最终回答提交时，把消息定稿、最后一步结束、Run.completed 和 agent.completed 放在一个事务中。取消若已经先提交，就不能进入此完成事务。

有限 max_steps 的最后一轮若继续要求工具，沿用现有 step_limit_exceeded 行为，执行这些工具前失败；可以保留 partial 诊断输出，但不向上下文提交未执行且未配对的模型调用。不限轮数时跳过该判断。

### 6.3 停止执行

取消接口先持久化意图，再唤醒运行管理器；即使通知丢失，执行器也必须在每轮模型调用、每个工具调用和状态提交前检查数据库中的停止状态。

执行器观察到取消后停止安排新工作，关闭模型流，取消本地工具等待并清理资源。已发出的外部请求不能保证撤销；数据库与外部工具之间不存在通用的原子事务。

结束前处理当前消息和工具：

| 情况 | 持久化处理 | 下一次模型历史 |
| --- | --- | --- |
| 模型输出尚未完整结束 | streaming → partial，保留草稿；步骤结束为 cancelled/interrupted | 排除 partial |
| 工具已有确定结果 | 保留真实结果和 tool.completed，即使运行已在 cancelling | 包含完整调用与真实结果 |
| 完整工具调用已保存，但没有 tool.started | 补 runtime 工具结果，code=tool_not_started；发 tool.skipped | 包含完整配对，明确没有开始 |
| 已有 tool.started，但没有可确认结果 | 补 runtime 工具结果，code=tool_outcome_unknown；发 tool.interrupted | 包含完整配对，明确结果未知 |

synthetic ToolResultPart 继续使用已有 `is_error=true`。这里表示“无法取得正常工具结果”，不能被解释为外部动作必定失败或没有副作用。示例：

```json
{
  "type": "tool_result",
  "tool_call_id": "call_1",
  "content": "{\"code\":\"tool_outcome_unknown\",\"message\":\"Execution stopped before the result was confirmed. The external action may have occurred; do not assume it is safe to repeat.\"}",
  "is_error": true
}
```

这条结果所在 MessageRecord 为 `origin=runtime / status=completed / context_eligible=true`。不能把未完成的 tool_call.delta 参数拼成完整调用后再补结果。

收尾事务统一完成：partial 定稿、缺失工具结果配对、工具/步骤终止事件、Run 终态及唯一运行终止事件。只有此事务提交后，Session 才释放活动 Run 槽位，允许新输入。若无法确认本地执行已经停止，保留 cancelling；确认旧执行器退出/隔离后才标记 interrupted，不能提前宣称 cancelled。

### 6.4 服务重启

首版仅启动一个拥有所有执行任务的进程。启动时先获取数据库的排他进程锁，再恢复数据库；无法获取锁时启动失败，不接管已有实例的执行：

- queued：尚未登记开始，校验原模型及工具配置快照后重新调度；配置不一致则 failed / configuration_unavailable。
- running/cancelling：标记 interrupted，错误码 executor_lost；按上文补齐消息/工具/步骤状态及 agent.interrupted。
- 终态：不变，不生成重复终止事件。

旧实例是否仍在运行无法确认时不能自动释放运行槽位；多实例部署必须先实现认领、租约与 fencing，防止旧 worker 继续写入。外部工具的幂等性和状态核查需要工具级支持，不能由 SSE 重连提供。

正常进程退出也会取消在途执行并持久化收尾，已开始但未终止的 Run 记录为 interrupted；queued 保留供下一次启动调度。若任务已结束但终态写入遇到暂时存储故障，运行管理器保留未完成收尾的 Run ID，存储恢复后标记 interrupted，不重新执行模型或工具。正在执行的任务不会仅因读写故障就被另一任务接管。

## 7. 两个完整流程

### 7.1 两轮模型调用，一次工具执行，然后重连

使用 4.3 的创建请求。下表每一行对应一条已持久化 RunEvent，id 均为 `run_demo:<sequence>`。

| sequence | event.type | 关联及内容 |
| --- | --- | --- |
| 0 | agent.queued | input_message_id=msg_input_1 |
| 1 | message.created | 用户消息 sequence=1 |
| 2 | agent.started | model=openai-chat，max_steps=null |
| 3 | agent.step.started | step_index=1 |
| 4 | message.created | msg_assistant_1，sequence=2，streaming |
| 5 | tool_call.delta | call_1，echo，arguments_delta 为参数片段 |
| 6 | message.updated | msg_assistant_1 completed，规范参数为 {text:你好} |
| 7 | tool.started | call_1 |
| 8 | message.created | msg_tool_1，sequence=3，completed |
| 9 | tool.completed | call_1 success，结果“你好” |
| 10 | agent.step.completed | step_index=1，关联 msg_assistant_1/msg_tool_1 |
| 11 | agent.step.started | step_index=2 |
| 12 | message.created | msg_assistant_2，sequence=4，streaming |
| 13 | text.delta | delta=你好 |
| 14 | message.updated | msg_assistant_2 completed |
| 15 | agent.step.completed | step_index=2，无工具结果 |
| 16 | agent.completed | output_message_id=msg_assistant_2，steps=2，tool_calls=1 |

客户端已应用 9 后断线：GET events?after=run_demo%3A9 返回 10–16，不再执行 echo。已应用 16 后再次订阅，服务器返回 204。页面丢失视图则从 0 回放，最终仍只有一条用户输入、一次 echo 和一条最终回答。

### 7.2 工具执行过程中停止

假设流程执行到上表 sequence=7，尚无确定工具结果。POST cancel 返回 202，并提交：

| sequence | event.type | 说明 |
| --- | --- | --- |
| 8 | agent.cancel_requested | Run 已进入 cancelling |
| 9 | message.created | runtime 结果消息，tool_outcome_unknown，sequence=3 |
| 10 | tool.interrupted | call_1，outcome=unknown |
| 11 | agent.step.cancelled | step_index=1 |
| 12 | agent.cancelled | 本地收尾结束；output=null，steps=1，tool_calls=1 |

上表最后一行的 output=null 是 Run 查询字段，agent.cancelled 事件本身不携带 output。9–12 与 Run.cancelled 同事务提交。若工具已返回确定结果，即使正在等待写库，也先保护结果提交，再使用真实结果和 tool.completed 收尾，不伪造 unknown；进程硬崩溃导致结果未能确认时除外。

用户之后创建新的 Run，expected_last_message_sequence=3，使用新的 Idempotency-Key。后端上下文包含用户输入、完整 call_1、runtime 的未知结果说明以及新输入，满足工具消息配对要求。

## 8. 已实现模块与代码边界

| 模块 | 实际职责 |
| --- | --- |
| `app/contracts.py` | 共用内容块、单次模型调用契约、ApiResponse、ErrorResponse 和 ErrorDetail |
| `app/agent_contracts.py` | 共享运行开始、步骤和工具事件，以及工具列表 |
| `app/session_contracts.py` | Session、MessageRecord、Run、请求及完整持久化 SSE 判别联合类型 |
| `app/persistence.py` | SQLite schema 初始化、独占进程锁、事务仓库、消息草稿、配置快照、事件日志与中断收尾 |
| `app/run_manager.py` | 持久化 queued 调度、独立执行任务、模型与工具循环、取消、配置快照校验及失败收尾重试 |
| `app/api.py` | 会话、消息、运行、停止接口与读取数据库事件的 SSE 订阅器 |
| `app/main.py` | 生命周期、路由注册、错误封装、CORS 和 OpenAPI |
| `app/config.py` | 数据库路径、并发 Run 数、心跳间隔及默认轮数配置 |
| `app/tools.py` | 共用工具注册、version 快照、参数校验与可取消异步执行 |
| `tests/test_session_contracts.py` | 请求、消息状态、Run 终态字段和事件作用域校验 |
| `tests/test_persistence.py` | SQLite 事务、所有权、并发提交、重启恢复及工具收尾 |
| `tests/test_run_manager.py` | 取消与终态清理竞态、存储故障恢复及已确认用量保存 |
| `tests/test_run_execution.py` | 模型—工具执行循环、轮数配置、失败与停止边界 |
| `tests/test_session_api.py` | 会话/运行 API、幂等、分页、SSE 重连、订阅断连与停止 |
| `tests/test_session_stream_edges.py` | 事件补读与终态竞态、读库失败、queued 重启和 OpenAPI 引用 |

SQLite 读写在线程中执行，由仓库锁串行化；取消会等待已开始的事务提交或回滚后再清理，避免把未知提交结果当成未执行。创建 Run 的事务与执行器调度分离，已接受的 queued 记录不依赖单次内存通知才能被发现。消息和 RunEvent 在事务提交后才可被订阅者读取。

Agent 统一由独立 RunManager 通过 ModelService、模型适配器和 ToolRegistry 执行。共享事件保留在 `app/agent_contracts.py`，持久化事件封装及会话对象位于 `app/session_contracts.py`。

`/api/chat` 的 `OwnedStreamingResponse` 在断连后关闭单次模型调用的 source。Agent 使用独立的数据库事件订阅器，取消订阅只停止读取；RunManager 处理主动停止并完成持久化收尾。SQLite 使用 WAL、`synchronous=FULL` 和 schema version 检查；启动时自动整理已有事件结构，并保留会话、运行、事件 ID、序号和历史。数据库路径及单进程部署要求见 README。

## 9. 验收矩阵

| 场景 | 必须满足的结果 |
| --- | --- |
| 同 key 重试，包括原请求已完成 | 同一 Run、同一输入消息，无额外执行 |
| 同 key 不同 body，包括省略/null max_steps | 409，不污染历史 |
| 同会话并发两个不同 key | 仅一个接受，另一个 409；无孤立用户消息 |
| 旧 expected_last_message_sequence | 409；刷新历史后用新提交重试 |
| 保存 queued 后、通知 worker 前崩溃 | 重启可发现并执行同一 queued Run |
| 模型/工具执行中浏览器断线 | Run 继续，重新订阅不会再次执行工具 |
| 查询历史与后续等待之间产生事件 | 无缺口，按持久化序号补读 |
| Last-Event-ID 与 after 不同 | 非空 header 生效，不误报冲突 |
| 重复事件或事件处理失败 | 去重；从最后成功应用的位置重连 |
| 页面刷新 | 从零重建当前 Run，不丢草稿、不重复正文 |
| 已消费终止事件后重连 | 204，停止自动重连 |
| queued 取消与 worker 认领竞争 | 仅一个状态转换成功，不产生取消后的新执行 |
| running 连续取消两次 | 一个 cancel_requested，一个终止事件 |
| 最终回答提交与 cancel 竞争 | 按事务先后得到 completed 或 cancelled，无双终态 |
| 模型输出中取消 | partial 可展示，不进入模型上下文 |
| 多工具调用：第一个完成，第二个未确认 | 第一个保留真实结果，第二个 unknown，未开始的 skipped |
| 取消/重启后继续对话 | 完整工具调用都有结果，ChatRequest 校验通过 |
| running/cancelling 所属进程丢失 | interrupted，未知工具结果明确记录，不自动重放 |
| SSE 读取失败、客户端关闭 EventSource | 仅订阅结束，不写运行失败 |
| 消息/事件/终态事务回滚 | 客户端看不到未提交数据，也不释放会话运行槽位 |
| 21 轮以上与 max_steps=null | 支持超过 20 轮运行，仍可取消 |

`/openapi.json` 已从实际 Pydantic 模型生成，并补入 SSE 的 PersistentEvent 联合类型。上述服务端场景由离线测试覆盖，客户端去重、刷新后的视图重建和 React 展示仍需在前端按本契约实现；测试未调用真实模型服务。

## 对话版本与摘要投影

`CreateRun.revision_of` 指向同一会话的已结束 Run。`run_branches` 保存新版本对应的历史截点，原消息与事件不可变；当前上下文只沿用最新分支。对已有版本再次编辑时继承其历史起点，不能拼接其他分支的后续消息。附件仍从同一会话工作区按当前可用状态读取。

`session_compactions` 保存原文指纹、覆盖消息数、摘要与需要逐字保留的当前问题索引。指纹与完整有效历史前缀一致时才应用摘要，分支变化或附件可用状态变化会使不匹配的摘要失效。摘要生成有独立的 90 秒/8 次请求上限，用量计入 Run；取消、失败和重启时按已有 model_in_flight 规则记录未确认用量，保留旧摘要和原始历史。
