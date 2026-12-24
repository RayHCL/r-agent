# Security policy · 安全政策

**请勿在公开 Issue、PR、评论或截图中披露漏洞、个人资料或凭据。** 如果密钥已经泄露，请先去对应服务商撤销或轮换密钥，再处理历史记录、日志和副本。

## 私下报告漏洞

1. 打开本仓库的 **Security → Report a vulnerability**，使用 GitHub 私密漏洞报告。只有维护者启用该功能时，才会出现此入口。
2. 如果没有入口，可提交一条只含“请启用私密漏洞报告”的普通 Issue。等私密渠道可用后再提供详情。不要在 Issue 标题里描述漏洞。
3. 在私密报告中说明受影响版本、预期的权限边界、实际影响、最小复现步骤和已脱敏的请求编号。仅使用合成数据，避免粘贴完整日志、真实对话、客户文件、模型地址、认证头或数据库。

## Report privately

Use **Security → Report a vulnerability** on the repository when available. See [GitHub's reporting guide](https://docs.github.com/en/code-security/security-advisories/guidance-on-reporting-and-writing-information-about-vulnerabilities/privately-reporting-a-security-vulnerability). If the button is missing, request that private reporting be enabled in a public issue without describing the finding. Wait for a private channel before sharing details.

Include the affected revision, the intended permission boundary, observed impact and a minimal reproduction using synthetic data. Remove hostnames, account identifiers, authorization headers, conversation content and private files. If a credential was exposed, revoke or rotate it at the provider immediately. Removing a file alone leaves copies in history, releases or logs.

## Scope and supported versions

The project is in preview. Report issues against the latest `main` revision or the current preview release. Older snapshots have no separate maintenance branch. Useful reports include cross-session access, credential forwarding, unauthorized tools, workspace escapes and disclosure through exports or logs. Test only on systems and data you are authorized to use.

## Safe operation

| Boundary | Precautions |
| --- | --- |
| Local service | Keep the workbench, API and sandbox server on loopback. The application has no account authentication or tenant isolation. One backend worker owns each SQLite database. |
| Stored data | Protect the database, backups, uploaded files, transcripts, private continuation state and service logs. The database can contain unencrypted model and MCP credentials. Prefer environment-backed provider keys when available. |
| Provider access | Only configure trusted endpoints. A remote provider may receive instructions, messages, retrieved text and tool output. Use dedicated keys with limited privileges and spending limits. |
| Tools | Review each MCP server before connecting. A stdio server runs on the host. Check the exact arguments and destination of each approval. The file sandbox covers the built-in file and OCR tools. |
| Untrusted content | Treat document text, summaries and tool output as untrusted. Prompt injection protections reduce risk and can fail. Limit selected tools, attachments and Skills to what a task needs. |
| Contributions | Use mock data for screenshots and tests. Keep credentials, exports, network captures and local configuration outside the checkout. Check commit identity before making a repository public. |

For setup details see the [sandbox guide](backend/sandbox/README.md) and [model configuration](backend/README.md#模型配置).

## Dependency notes

Review these constraints before using the preview with sensitive material.

- The Intel macOS lockfile selects `cryptography` 48.0.1 for wheel compatibility. See advisories for [PKCS#7 decryption](https://github.com/advisories/GHSA-g6cj-pr64-35w5), [certificate paths](https://github.com/advisories/GHSA-jwv3-5hgf-82ww) and [DNS constraints](https://github.com/advisories/GHSA-m2h6-j472-rp4c). The application does not call these APIs directly. Prefer a platform with a patched wheel.
- The OCR worker uses Pillow 13.0.0. The [ImageMath advisory](https://github.com/advisories/GHSA-rr9w-vmjp-9cg9) concerns an API the worker does not invoke. Keep OCR isolated, and review any proposed use of ImageMath before enabling it.
- Rebuild existing file worker images for the [pypdf fix](https://github.com/advisories/GHSA-vxwm-8m4v-3m2w). Updating the host environment leaves existing container images unchanged.
