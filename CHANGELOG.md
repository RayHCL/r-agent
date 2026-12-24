# Changelog · 更新记录

## Unreleased

### v0.1.0 · First public preview

R-Agent 是一个面向本地单用户的 AI Agent 工作台。首个预览版提供从模型配置、工具调用审批到执行记录回放的完整流程。可以先运行[无密钥示例](README.md#无密钥体验)，查看一次 echo 调用的输入、输出和模型后续回答。

This preview lets you run a single-user AI workbench locally. Start with the [key-free demo](README_EN.md#try-the-demo) to inspect an echo call before connecting a provider.

#### Highlights

- Connect OpenAI Chat Completions, OpenAI Responses and Anthropic Messages endpoints. Test text generation and optional tool round trips.
- Set global and per-session instructions. Limit model steps, tool calls, active execution time and cumulative tokens.
- Inspect tool results, page through large outputs and reconnect to runs over SSE. Search, revise, regenerate and export conversations.
- Read documents and use OCR in a Docker sandbox. Load selected Skills on demand and review external MCP calls individually.
- Run the offline evaluation suite with synthetic data. Check staged changes and history for accidental credential exposure.

#### Dependency notes

The file worker pins pypdf 7.4.2 and the frontend test dependency tree uses parse5 8.1.1. The [security policy](SECURITY.md#dependency-notes) lists outstanding compatibility constraints for this preview.

#### Before upgrading

- Keep the API on loopback and use one backend worker. The workbench has no user login. Stored provider and MCP credentials can be present in plaintext.
- Back up older databases privately. Opening an older supported database triggers migration to schema v6. The repository preview number is independent of the backend package and database schema versions.
- Check [local provider settings](README.md#快速开始) and rebuild older [sandbox images](backend/sandbox/README.md#本机启动) to pick up file worker and PDF dependency changes.
- The interface is currently Chinese. The English guide includes interface labels and instructions.

See the [MIT License](LICENSE) and [security policy](SECURITY.md).
