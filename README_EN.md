# R-Agent

[简体中文](README.md) · [English](README_EN.md)

[![MIT License](https://img.shields.io/badge/license-MIT-147D64)](LICENSE)
[![Python 3.12+](https://img.shields.io/badge/Python-3.12%2B-366B96)](backend/pyproject.toml)
[![Node.js 22.12+](https://img.shields.io/badge/Node.js-22.12%2B-477A36)](frontend/package.json)

**Run an AI agent on your computer, inspect its tool calls and decide which external actions to approve.**

R-Agent pairs a React and TypeScript workbench with a FastAPI agent runtime. It records messages, tool results and run events in SQLite. Refresh the browser during a run to reconnect to its event stream and inspect the work already done. The current interface is in Chinese.

[Try the demo](#try-the-demo) · [Connect a model](#connect-a-model) · [Architecture](#architecture) · [Roadmap](#roadmap) · [Contributing](CONTRIBUTING.md) · [Security](SECURITY.md)

> For a single user on a trusted computer. Keep the services on loopback. A remote model provider may receive messages, file excerpts, tool output and instructions. Start with synthetic data.

![Two model steps and one echo tool call in a demonstration session](frontend/docs/workspace-overview.png)

## Try the demo

Use macOS or Linux, Python 3.12+, uv, Node.js 22.12+ and npm. Download and unpack the source archive or clone using the HTTPS URL from **Code** on GitHub. Open two terminals at the project root.

In the first terminal, start the API with a simulated model and an in-memory database.

```bash
uv sync --project backend --locked
backend/.venv/bin/python frontend/tests/mock_backend.py
```

In the second terminal, start the workbench.

```bash
cd frontend
npm ci
API_PROXY_TARGET=http://127.0.0.1:8001 npm run dev
```

Open [the workbench](http://127.0.0.1:5173), select `local-test`, enable `echo` under **工具** and send `echo hello`. The execution panel should show one tool call across two model steps. Refresh the page to see the saved events. The in-memory history disappears when the demo server stops. Stop both processes with Ctrl+C before switching to the full stack.

The demo requires no model key or Docker. It exercises the real run loop and a deterministic model stub.

## Connect a model

For file tools and OCR, install Docker Engine or Docker Desktop and `lsof`. The first build downloads dependencies and OCR models. Run these commands from the project root.

```bash
./start.sh init
./start.sh
```

Initialization creates missing local configuration, including a shared OpenSandbox key, and limits host mounts to the workspace. Existing conflicting settings require manual resolution. The sandbox key is separate from any provider key.

| Service | Local address |
| --- | --- |
| Workbench | [127.0.0.1:5173](http://127.0.0.1:5173) |
| API health | [127.0.0.1:8000/health](http://127.0.0.1:8000/health) |
| Interactive API reference | [127.0.0.1:8000/docs](http://127.0.0.1:8000/docs) |
| OpenSandbox | `http://127.0.0.1:8080` |

1. Open **模型配置** and enter the model ID, API base URL, protocol and authentication method. Choose OpenAI Chat Completions, OpenAI Responses or Anthropic Messages.
2. Click **测试连接** to send a real request. The optional tool probe sends up to two requests and may incur charges. If the address or protocol changes, enter a new key or clear the saved one.
3. Create a conversation. **提示词设置** lets you inherit the global system prompt or override it for this session. Changes apply to subsequent runs.
4. Select tools and Skills. In **运行设置**, adjust the maximum steps, tool calls, active time and total tokens. Review the exact arguments of each MCP call before approving it.

Public model endpoints must use HTTPS. To add a loopback service through the UI, put its exact base URL in `backend/.env` and restart the backend. Plain HTTP is limited to local services without credentials.

```dotenv
R_AGENT_LOCAL_MODEL_URLS=["http://127.0.0.1:11434/v1"]
```

Use `./start.sh status`, `./start.sh logs backend` and `./start.sh stop` to manage the services. Stopping the full stack preserves saved sessions and files.

## Architecture

```mermaid
flowchart TD
    UI[React workbench] -->|HTTP / SSE| API[FastAPI]
    API --> Agent[Run loop and context management]
    API --> DB[(SQLite)]
    Agent --> DB
    Agent --> Models[Protocol adapters]
    Models --> Check[Destination and credential checks]
    Check --> Provider[Configured model service]
    Agent --> Files[File and OCR tools]
    Files --> Sandbox[OpenSandbox / Docker]
    Sandbox -->|Read-only mount| Workspace[Session workspace]
    Agent --> Approval[Per-call approval]
    Approval --> MCP[MCP service]
    Agent --> Skills[Skill instructions and resources]
```

| Capability | How it works |
| --- | --- |
| Run control | Default limits allow 64 tool calls and 1,800 active seconds. Queue and approval wait time are excluded. Total tokens are uncapped by default. Estimates can differ from provider billing. |
| Context | Large results are previewed and retrieved by reference. Near a known context limit, the runtime can summarize earlier messages while preserving the transcript. |
| Documents | Read text, DOCX, PDF, XLSX and PPTX files. Use PaddleOCR for images and scanned PDFs. |
| Skills | Import a `SKILL.md` or a single Skill ZIP. The model sees a catalog first and can load selected instructions and resources on demand. |
| MCP | Configure stdio, Streamable HTTP or SSE. Each external tool call needs one approval bound to its run, tool and arguments. |
| Recovery | Reconnect through SSE using the event cursor. A backend restart can resume queued runs and marks interrupted work without automatically replaying external actions. |
| Sessions | Search, pin, archive, edit questions, regenerate answers and export Markdown or JSON. |

## Data and trust boundaries

- Use one backend process and one Uvicorn worker per database. R-Agent has no account login or multi-tenant access control.
- Treat the SQLite database, backups, workspace, provider settings and conversation exports as private. Stored credentials have no additional encryption at rest. Opening an older database can trigger a backup and migration to schema v6.
- Built-in file tools run in a Docker sandbox. A stdio MCP server runs on the host and can act with the host account's privileges. Only configure trusted programs.
- Files, tool results and summaries may contain misleading instructions. Source labels and approval checks reduce risk. A document cannot grant a tool permission. Read the [security policy](SECURITY.md) before sharing diagnostics.

## Development

Run the [offline evaluations](backend/benchmarks/agent_evals.py) after installing the backend dependencies.

```bash
cd backend
uv run --locked python -m benchmarks.agent_evals --repeat 2
```

The synthetic cases exercise evidence retrieval and resistance to instructions embedded in documents. See [Contributing](CONTRIBUTING.md) for test commands and the [change log](CHANGELOG.md) for release notes.

Detailed guides in Chinese cover the [frontend](frontend/README.md), [API](backend/README.md), [sandbox](backend/sandbox/README.md), [OCR](backend/sandbox/OCR.md) and [session lifecycle](backend/docs/session-run-design.md).

## Roadmap

Candidate work includes more cross-protocol recovery and context tests, integration with OS credential stores, additional local model guides and English UI coverage. Suggestions and contributions in English or Chinese are welcome. Please follow the [code of conduct](CODE_OF_CONDUCT.md).

## License

Original R-Agent code and documentation are available under the [MIT License](LICENSE). Dependencies, container images, model weights and external services have their own terms. See [third-party components](THIRD_PARTY.md).
