# Third-party components · 第三方组件

The [MIT License](LICENSE) covers original R-Agent material. Libraries, container images, model weights, provider APIs and content supplied by users retain their own terms. This source tree contains dependency manifests and build instructions. Installing or running it can download additional artifacts.

| Component | Source of versions and build inputs |
| --- | --- |
| Backend, protocol clients, development tools | [Python manifest](backend/pyproject.toml) and [uv lockfile](backend/uv.lock) |
| React workbench, Markdown rendering, icons and build tooling | [npm manifest](frontend/package.json) and [npm lockfile](frontend/package-lock.json) |
| OpenSandbox server and supporting containers | [Launcher](scripts/dev_services.py) and [example sandbox settings](backend/sandbox/opensandbox.example.toml) |
| File worker, PDF parsing and OCR | [Dockerfile](backend/sandbox/Dockerfile), [OCR packages](backend/sandbox/ocr-requirements.txt) and [model preparation](backend/sandbox/prepare_ocr.py) |
| Gitleaks | [Pinned download and checksums](scripts/check_secrets.py) |
| CI actions | [Workflow pins](.github/workflows/ci.yml) |

Before redistributing a built web bundle, image or model, review the licenses and required notices for the actual artifacts you ship, including transitive dependencies. Users choose their own model providers, MCP servers and Skills.

项目的 MIT 许可适用于原创内容。发布编译产物、容器镜像或模型前，请核对实际分发内容的许可与署名要求。请勿随源码附带本机下载的依赖、模型、会话数据或凭据。
