# Contributing to R-Agent

欢迎使用中文或英文参与。请使用合成数据复现问题。涉及漏洞或隐私的内容请走[安全报告流程](SECURITY.md)。

We welcome small fixes, reproducible agent evaluations, documentation and contributions in English or Chinese. Follow the [code of conduct](CODE_OF_CONDUCT.md).

## Choose a starting point

| Area | Implementation | Where to test |
| --- | --- | --- |
| Model protocols and tool calls | `backend/app/adapters/` | `backend/tests/test_model_connection.py` |
| Run budgets, result retrieval and context | `backend/app/run_manager.py`, `backend/app/run_policy.py` | `backend/tests/test_harness_evals.py` |
| Workbench and settings | `frontend/src/` | Vitest tests alongside the components |
| Startup and repository checks | `scripts/`, `start.sh` | `scripts/tests/` |

For a bug, include a minimal example with synthetic input and an expected result. For a feature, explain the workflow and any new access it would need. For security issues, follow [SECURITY.md](SECURITY.md) privately.

## Set up a branch

Fork the project, clone your fork and create a focused branch. Review the name and email Git will record before committing. GitHub offers a [noreply email](https://docs.github.com/en/account-and-profile/how-tos/email-preferences/setting-your-commit-email-address).

From the repository root, install dependencies and the local commit checks.

```bash
uv sync --project backend --locked
uv run --project backend --locked pre-commit install
(cd frontend && npm ci)
```

Try the [demo](README_EN.md#try-the-demo) to reproduce UI problems without a provider key. The full startup procedure is in the [Chinese guide](README.md#快速开始). Use a disposable workspace, temporary database and mocked services for tests.

## Check your changes

Run the checks for the areas you changed. The [CI workflow](.github/workflows/ci.yml) lists the full suite.

```bash
uv run --project backend --locked ruff check --config backend/pyproject.toml backend/app backend/tests backend/benchmarks/agent_evals.py scripts
(cd backend && uv run --locked pytest -q)
uv run --project backend --locked pytest -q scripts/tests
(cd backend && uv run --locked python -m benchmarks.agent_evals)
(cd frontend && npm run test:ci && npm run build)
```

- For a bug fix, add a regression test. For a permission or tool change, test refusal, cancellation and dependency failure as well as success. Check the actual side effects.
- Ordinary CI uses mock providers. Keep live model, Docker and OCR checks opt-in. Note which checks were skipped and why.
- For UI work, use a demo session for screenshots. For API work, update the contract, examples and error handling together.
- Keep dependency manifests and lockfiles in sync. Preserve integrity checks. If the file worker changes, review its Docker build context.

## Before opening a pull request

Inspect the staged filenames and diff. Do not include API keys, prompts from private sessions, exports, local paths, account identifiers, real documents or raw logs. Use the hooks even for documentation changes. On first use the scanner downloads a pinned Gitleaks archive and verifies its checksum.

```bash
git diff --cached --check
uv run --project backend --locked python scripts/check_sensitive_paths.py --staged
uv run --project backend --locked python scripts/check_secrets.py --staged
```

If a secret enters a commit, stop sharing it and revoke or rotate it at the provider. Deleting the latest copy leaves earlier commits intact.

Describe the change, how to test it and any migration or security impact. Only submit work you have the right to contribute under the [MIT License](LICENSE). Preserve attribution and notices for third-party material.
