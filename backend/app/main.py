import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from uuid import uuid4

import httpx
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.openapi.utils import get_openapi
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException

from app.agent_contracts import ToolList
from app.api import router
from app.attachments import AttachmentStore
from app.attachments import router as attachments_router
from app.config import ModelConfig, Settings, load_models
from app.contracts import (
    ChatRequest,
    ChatResponse,
    ErrorDetail,
    ErrorEvent,
    ErrorResponse,
    ModelList,
    StartedEvent,
    StreamEvent,
)
from app.diagnostics import router as diagnostics_router
from app.errors import GatewayError
from app.mcp_client import MCPClient
from app.mcp_import import router as mcp_import_router
from app.mcp_settings import MCPConfigurationStore
from app.mcp_settings import router as mcp_settings_router
from app.model_discovery import ModelDiscoveryStore
from app.model_discovery import router as model_discovery_router
from app.model_network import ModelTransport
from app.model_settings import ModelConfigurationStore
from app.model_settings import router as model_settings_router
from app.persistence import PersistenceError, Repository
from app.request_security import check_host, check_origin
from app.run_manager import RunManager
from app.sandbox_backend import OpenSandboxBackend
from app.sandbox_tools import SandboxBackend
from app.service import ModelService
from app.session_contracts import PersistentEvent
from app.session_titles import SessionTitles
from app.session_titles import router as title_settings_router
from app.skill_settings import SkillStore
from app.skill_settings import router as skill_settings_router
from app.streaming import OwnedStreamingResponse
from app.tools import ToolRegistry, default_tools
from app.transport import HTTPTransport
from app.workspaces import SessionWorkspaces

logger = logging.getLogger(__name__)


def create_app(
    settings: Settings | None = None,
    models: list[ModelConfig] | None = None,
    http_transport: httpx.AsyncBaseTransport | None = None,
    tool_registry: ToolRegistry | None = None,
    mcp_client: MCPClient | None = None,
    sandbox_backend: SandboxBackend | None = None,
) -> FastAPI:
    settings = settings or Settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        workspace_root = settings.workspace_root.expanduser().resolve()
        workspace_root.mkdir(parents=True, exist_ok=True)
        if not workspace_root.is_dir():
            raise ValueError("workspace_root must be a directory")
        app.state.workspace_root = workspace_root
        app.state.workspaces = SessionWorkspaces(workspace_root)
        configured = models if models is not None else load_models(settings.models_file)
        transport = http_transport
        if transport is None:
            transport = ModelTransport(
                [*settings.local_model_urls, *(model.base_url for model in configured)]
            )
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(
                settings.request_timeout_seconds, connect=settings.connect_timeout_seconds
            ),
            transport=transport,
            trust_env=False,
            follow_redirects=False,
        ) as client:
            app.state.service = ModelService(
                configured,
                HTTPTransport(
                    client,
                    settings.max_upstream_frame_bytes,
                    max_response_bytes=settings.max_upstream_response_bytes,
                    max_events=settings.max_upstream_events,
                    step_timeout_seconds=settings.model_step_timeout_seconds,
                ),
            )
            sandbox = (
                sandbox_backend if sandbox_backend is not None else OpenSandboxBackend(settings)
            )
            app.state.sandbox_backend = sandbox
            app.state.tools = (
                tool_registry
                if tool_registry is not None
                else default_tools(
                    sandbox,
                    ocr_enabled=settings.ocr.enabled,
                    ocr_timeout_seconds=(
                        settings.opensandbox_request_timeout_seconds
                        + settings.opensandbox_ready_timeout_seconds
                        + settings.ocr.timeout_seconds
                        + 15
                    ),
                    timeout_seconds=(
                        settings.opensandbox_request_timeout_seconds
                        + settings.opensandbox_ready_timeout_seconds
                        + settings.opensandbox_tool_timeout_seconds
                        + 15
                    ),
                )
            )
            repository = Repository(settings.database_path)
            await repository.open()
            app.state.repository = repository
            if isinstance(sandbox, OpenSandboxBackend):
                sandbox.set_status_callback(repository.record_sandbox_status)
            app.state.attachments = AttachmentStore(
                repository, app.state.workspaces, app.state.service.configuration_lock
            )
            manager = None
            titles = None
            mcp = mcp_client if mcp_client is not None else MCPClient()
            try:
                await app.state.attachments.recover_deletions()
                await app.state.attachments.recover_uploads()
                app.state.model_configurations = ModelConfigurationStore(
                    repository, app.state.service
                )
                await app.state.model_configurations.load()
                app.state.model_discovery = ModelDiscoveryStore(app.state.model_configurations)
                titles = SessionTitles(repository, app.state.service, settings)
                app.state.session_titles = titles
                await titles.start()
                app.state.mcp_configurations = MCPConfigurationStore(
                    repository, app.state.service, app.state.tools, mcp
                )
                await app.state.mcp_configurations.load()
                app.state.skills = SkillStore(repository, app.state.service)
                await app.state.skills.load()
                manager = RunManager(
                    repository,
                    app.state.service,
                    app.state.tools,
                    skills=app.state.skills,
                    session_titles=titles,
                    workspace_root=workspace_root,
                    sandbox_backend=sandbox,
                    default_max_steps=settings.default_max_steps,
                    max_concurrent_runs=settings.max_concurrent_runs,
                )
                app.state.run_manager = manager
                await manager.start()
                yield
            finally:
                try:
                    if manager is not None:
                        await manager.close()
                finally:
                    try:
                        if titles is not None:
                            await titles.close()
                    finally:
                        try:
                            await sandbox.close()
                        finally:
                            try:
                                await mcp.close()
                            finally:
                                await repository.close()

    app = FastAPI(
        title="R-Agent Model Gateway",
        version="0.2.0",
        description="Provider-neutral model calls and persistent, replayable Agent execution.",
        lifespan=lifespan,
    )
    app.state.settings = settings
    app.include_router(router)
    app.include_router(diagnostics_router)
    app.include_router(attachments_router)
    app.include_router(model_settings_router)
    app.include_router(model_discovery_router)
    app.include_router(title_settings_router)
    app.include_router(mcp_settings_router)
    app.include_router(mcp_import_router)
    app.include_router(skill_settings_router)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_methods=["GET", "POST", "PATCH", "DELETE"],
        allow_headers=["Content-Type", "Last-Event-ID", "Idempotency-Key"],
        expose_headers=["X-Request-ID", "Location", "Idempotency-Replayed"],
    )

    @app.middleware("http")
    async def request_id(request: Request, call_next):
        request.state.request_id = uuid4().hex
        try:
            if request.url.path.startswith("/api/"):
                check_origin(request)
            check_host(request)
        except GatewayError as exc:
            return error_response(request, exc.detail, exc.status_code)
        response = await call_next(request)
        response.headers["X-Request-ID"] = request.state.request_id
        if request.url.path.startswith("/api/") and "Cache-Control" not in response.headers:
            response.headers["Cache-Control"] = "no-store"
        return response

    def error_response(
        request: Request, detail: ErrorDetail, status: int, details: dict | None = None
    ) -> JSONResponse:
        request_id = getattr(request.state, "request_id", uuid4().hex)
        body = ErrorResponse(
            request_id=request_id,
            error=detail.model_copy(update={"details": details}) if details is not None else detail,
        )
        return JSONResponse(
            body.model_dump(),
            status_code=status,
            headers={"X-Request-ID": request_id, "Cache-Control": "no-store"},
        )

    @app.exception_handler(GatewayError)
    async def gateway_error(request: Request, exc: GatewayError):
        return error_response(request, exc.detail, exc.status_code)

    @app.exception_handler(PersistenceError)
    async def persistence_error(request: Request, exc: PersistenceError):
        return error_response(
            request,
            ErrorDetail(code=exc.code, message=exc.message, retryable=exc.retryable),
            exc.status,
            exc.details,
        )

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError):
        # Do not echo submitted content, tool arguments or secrets in validation responses.
        return error_response(
            request,
            ErrorDetail(code="invalid_request", message="Request does not match the API contract."),
            422,
        )

    @app.exception_handler(HTTPException)
    async def http_error(request: Request, exc: HTTPException):
        return error_response(
            request,
            ErrorDetail(code="http_error", message="HTTP request rejected."),
            exc.status_code,
        )

    @app.exception_handler(Exception)
    async def internal_error(request: Request, exc: Exception):
        logger.error("Unhandled gateway exception: %s", type(exc).__name__)
        return error_response(
            request, ErrorDetail(code="internal_error", message="An internal error occurred."), 500
        )

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/api/models", response_model=ModelList)
    async def list_models(request: Request) -> ModelList:
        return ModelList(data=request.app.state.service.list_models())

    @app.get("/api/tools", response_model=ToolList)
    async def list_tools(request: Request) -> ToolList:
        return ToolList(data=request.app.state.tools.list_definitions())

    errors = {status: {"model": ErrorResponse} for status in (404, 422, 429, 500, 502, 503, 504)}

    @app.post(
        "/api/chat",
        response_model=ChatResponse,
        responses={
            **errors,
            200: {
                "description": "JSON completion, or SSE when stream=true",
                "content": {
                    "text/event-stream": {"schema": {"$ref": "#/components/schemas/StreamEvent"}}
                },
            },
        },
    )
    async def chat(body: ChatRequest, request: Request):
        service: ModelService = request.app.state.service
        adapter = service.prepare(body)
        request_id = request.state.request_id
        if not body.stream:
            output = await service.complete(adapter, body)
            return ChatResponse(
                request_id=request_id,
                model=body.model,
                protocol=adapter.config.protocol,
                output=output,
            )

        source = service.events(adapter, body)
        # Open upstream before committing HTTP 200 so authentication/HTTP failures are JSON errors.
        try:
            first = await anext(source)
        except BaseException:
            await source.aclose()
            raise

        async def stream() -> AsyncIterator[str]:
            sequence = 0

            def encode(event) -> str:
                nonlocal sequence
                envelope = StreamEvent(request_id=request_id, sequence=sequence, event=event)
                sequence += 1
                return (
                    f"id: {request_id}:{envelope.sequence}\n"
                    f"event: {event.type}\ndata: {envelope.model_dump_json()}\n\n"
                )

            try:
                yield encode(StartedEvent(model=body.model, protocol=adapter.config.protocol))
                yield encode(first)
                async for event in source:
                    yield encode(event)
            except GatewayError as exc:
                yield encode(ErrorEvent(error=exc.detail))
            except Exception as exc:
                logger.error("Unhandled streaming exception: %s", type(exc).__name__)
                yield encode(
                    ErrorEvent(
                        error=ErrorDetail(
                            code="internal_error", message="An internal error occurred."
                        )
                    )
                )
            finally:
                await source.aclose()

        return OwnedStreamingResponse(
            stream(),
            source=source,
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    def openapi():
        if app.openapi_schema is None:
            schema = get_openapi(
                title=app.title, version=app.version, description=app.description, routes=app.routes
            )
            components = schema.setdefault("components", {}).setdefault("schemas", {})
            for event_model in (StreamEvent, PersistentEvent):
                events = event_model.model_json_schema(ref_template="#/components/schemas/{model}")
                components.update(events.pop("$defs", {}))
                components[event_model.__name__] = events
            app.openapi_schema = schema
        return app.openapi_schema

    app.openapi = openapi
    return app


app = create_app()
