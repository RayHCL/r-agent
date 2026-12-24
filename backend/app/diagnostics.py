"""Bounded, read-only dependency checks for the local workspace."""

import asyncio
from datetime import UTC, datetime
from urllib.parse import quote

import httpx
from fastapi import APIRouter, Request

router = APIRouter(prefix="/api/diagnostics", tags=["Workspace diagnostics"])


def check(name: str, status: str, message: str, action: str = "", code: str = "") -> dict:
    return dict(id=name, status=status, message=message, action=action, code=code)


async def docker_check(settings) -> dict:
    if settings.opensandbox_docker_socket is None:
        return check(
            "docker", "unchecked", "未配置本机 Docker 探测。", "远程部署请在沙箱服务器检查 Docker。"
        )
    try:
        async with asyncio.timeout(4):
            async with httpx.AsyncClient(
                transport=httpx.AsyncHTTPTransport(uds=str(settings.opensandbox_docker_socket)),
                trust_env=False,
                timeout=3,
            ) as client:
                response = await client.get("http://docker/_ping")
                if response.status_code != 200 or response.content != b"OK":
                    return check(
                        "docker",
                        "error",
                        "Docker 引擎尚未就绪。",
                        "启动 Docker 后重新检查。",
                        "docker_unavailable",
                    )
                image = await client.get(
                    f"http://docker/images/{quote(settings.opensandbox_image, safe='')}/json"
                )
                if image.status_code == 404:
                    return check(
                        "docker",
                        "error",
                        "Docker 已就绪，但缺少工具镜像。",
                        "在 backend 目录构建 sandbox/Dockerfile 后重试。",
                        "sandbox_image_missing",
                    )
                if image.status_code != 200:
                    return check(
                        "docker",
                        "warning",
                        "Docker 已就绪，暂时无法检查工具镜像。",
                        "检查 Docker 镜像列表后重试。",
                        "sandbox_image_unknown",
                    )
                return check("docker", "ok", "Docker 引擎及工具镜像已就绪。")
    except (httpx.HTTPError, TimeoutError, OSError):
        return check(
            "docker",
            "error",
            "Docker 引擎未响应，沙箱创建可能失败。",
            "启动 Docker；若界面已打开但仍失败，请重启 Docker 引擎后重新检查。",
            "docker_unavailable",
        )


async def sandbox_check(settings) -> dict:
    headers = (
        {"OPEN-SANDBOX-API-KEY": settings.opensandbox_api_key.get_secret_value()}
        if settings.opensandbox_api_key
        else {}
    )
    try:
        async with asyncio.timeout(4):
            async with httpx.AsyncClient(
                trust_env=False, timeout=3, follow_redirects=False
            ) as client:
                response = await client.get(
                    settings.opensandbox_url.rstrip("/") + "/v1/sandboxes",
                    params={"pageSize": 1},
                    headers=headers,
                )
                if response.status_code in {401, 403}:
                    return check(
                        "sandbox",
                        "error",
                        "沙箱服务拒绝了身份验证。",
                        "核对后端与 OpenSandbox 的 API Key 是否一致。",
                        "sandbox_auth_failed",
                    )
                if response.status_code != 200:
                    return check(
                        "sandbox",
                        "error",
                        "沙箱服务返回异常。",
                        "检查 OpenSandbox 服务日志与 Docker 状态。",
                        "sandbox_unavailable",
                    )
                body = response.json()
                if not isinstance(body, dict) or not isinstance(body.get("items"), list):
                    return check(
                        "sandbox",
                        "error",
                        "沙箱服务响应格式不正确。",
                        "核对 OpenSandbox 服务地址。",
                        "sandbox_invalid_response",
                    )
                return check("sandbox", "ok", "沙箱管理接口可用。")
    except (httpx.HTTPError, TimeoutError, OSError, ValueError):
        return check(
            "sandbox",
            "error",
            "无法连接沙箱服务或请求超时。",
            "检查 Docker 是否运行，再启动 OpenSandbox 服务。",
            "sandbox_unavailable",
        )


@router.get("")
async def diagnostics(request: Request):
    app = request.app

    async def database():
        try:
            async with asyncio.timeout(3):
                await app.state.repository.health()
            return check("database", "ok", "会话数据库可读取。")
        except Exception:
            return check(
                "database",
                "error",
                "会话数据库暂时不可用。",
                "检查磁盘空间、数据库权限及后端日志。",
                "storage_unavailable",
            )

    dependencies = await asyncio.gather(
        database(), docker_check(app.state.settings), sandbox_check(app.state.settings)
    )
    models = app.state.service.list_models()
    available = sum(model.available for model in models)
    servers = app.state.mcp_configurations.list()
    enabled = sum(server.enabled for server in servers)
    checks = [
        check("backend", "ok", "应用后端正在运行。"),
        *dependencies,
        check(
            "models",
            "configured" if available else "warning",
            f"{available} / {len(models)} 个模型已配置可用凭据。" if models else "尚未添加模型。",
            "在模型配置中测试连接，确认账户权限与额度。",
        ),
        check(
            "mcp",
            "configured" if enabled else "unchecked",
            f"{enabled} / {len(servers)} 个 MCP 服务已启用。",
            "在 MCP 管理中测试连接和刷新工具。",
        ),
    ]
    return {
        "request_id": request.state.request_id,
        "data": {"checked_at": datetime.now(UTC).isoformat(), "checks": checks},
    }
