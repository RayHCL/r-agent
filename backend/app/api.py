"""Persistent conversations and read-only, replayable SSE subscriptions."""

import asyncio
import json
import re
from time import monotonic
from typing import Annotated, Literal
from urllib.parse import quote

from fastapi import APIRouter, Header, Query, Request, Response
from fastapi.responses import StreamingResponse
from starlette.concurrency import run_in_threadpool

from app.context_usage import ContextUsage, ContextUsageRequest
from app.contracts import ApiResponse, ErrorResponse
from app.persistence import PersistenceError
from app.session_contracts import (
    TERMINAL_RUN_STATUSES,
    CreateRun,
    CreateSession,
    MessagesPage,
    Page,
    PersistentEvent,
    PromptConfiguration,
    RunRecord,
    SessionRecord,
    SessionSearchHit,
    ToolApproval,
    ToolApprovalDecision,
    UpdateSession,
)
from app.session_library import markdown_export

router = APIRouter(prefix="/api", tags=["Persistent Agent"])
errors = {
    code: {"model": ErrorResponse} for code in (400, 404, 409, 410, 422, 429, 500, 502, 503, 504)
}
Limit = Annotated[int, Query(ge=1, le=200)]


def owner(request: Request) -> str:
    # Local single-user mode. Authentication must supply this value before a
    # multi-user deployment; never accept it from a body or arbitrary header.
    return "local"


def envelope(request: Request, data) -> dict:
    return {"request_id": request.state.request_id, "data": data}


@router.post(
    "/sessions", status_code=201, response_model=ApiResponse[SessionRecord], responses=errors
)
async def create_session(body: CreateSession, request: Request, response: Response):
    async with request.app.state.service.configuration_lock:
        request.app.state.skills.snapshots(body.skill_ids)
        session = await request.app.state.repository.create_session(
            owner(request), body.title, body.skill_ids, body.system_prompt
        )
        request.app.state.workspaces.ensure(owner(request), session["id"])
    response.headers["Location"] = f"/api/sessions/{session['id']}"
    return envelope(request, session)


@router.get("/sessions", response_model=ApiResponse[Page[SessionRecord]], responses=errors)
async def list_sessions(
    request: Request,
    status: Literal["active", "archived"] = "active",
    cursor: str | None = None,
    limit: Limit = 50,
):
    return envelope(
        request,
        await request.app.state.repository.list_sessions(owner(request), status, cursor, limit),
    )


@router.get(
    "/sessions/search", response_model=ApiResponse[Page[SessionSearchHit]], responses=errors
)
async def search_sessions(
    request: Request,
    q: Annotated[str, Query(min_length=1, max_length=200)],
    status: Literal["active", "archived"] = "active",
    cursor: str | None = None,
    limit: Limit = 50,
):
    return envelope(
        request,
        await request.app.state.repository.search_sessions(
            owner(request), status, q, cursor, limit
        ),
    )


@router.get("/sessions/{session_id}/export", responses=errors)
async def export_session(
    session_id: str, request: Request, format: Literal["markdown", "json"] = "markdown"
):
    snapshot = await request.app.state.repository.export_session(owner(request), session_id)
    if format == "json":
        content = await run_in_threadpool(json.dumps, snapshot, ensure_ascii=False, indent=2)
        media_type, extension = "application/json", "json"
    else:
        content = await run_in_threadpool(markdown_export, snapshot)
        media_type, extension = "text/markdown", "md"
    title = (
        re.sub(r'[\x00-\x1f\x7f/\\\\:*?"<>|]', "_", snapshot["session"]["title"])[:60].strip(" .")
        or "conversation"
    )
    filename = quote(f"{title}.{extension}", safe="")
    return Response(
        content,
        media_type=media_type,
        headers={
            "Content-Disposition": (
                f"attachment; filename=\"conversation.{extension}\"; filename*=UTF-8''{filename}"
            ),
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "no-store",
        },
    )


@router.get("/sessions/{session_id}", response_model=ApiResponse[SessionRecord], responses=errors)
async def get_session(session_id: str, request: Request):
    return envelope(
        request, await request.app.state.repository.get_session(owner(request), session_id)
    )


@router.get("/settings/prompt", response_model=ApiResponse[PromptConfiguration])
async def get_prompt_configuration(request: Request):
    return envelope(request, await request.app.state.repository.prompt_configuration())


@router.put("/settings/prompt", response_model=ApiResponse[PromptConfiguration])
async def save_prompt_configuration(body: PromptConfiguration, request: Request):
    async with request.app.state.service.configuration_lock:
        result = await request.app.state.repository.save_prompt_configuration(body.system_prompt)
    return envelope(request, result)


@router.patch("/sessions/{session_id}", response_model=ApiResponse[SessionRecord], responses=errors)
async def update_session(session_id: str, body: UpdateSession, request: Request):
    async with request.app.state.service.configuration_lock:
        if body.skill_ids is not None:
            request.app.state.skills.snapshots(body.skill_ids)
        session = await request.app.state.repository.update_session(
            owner(request), session_id, body.model_dump(mode="json", exclude_unset=True)
        )
    return envelope(request, session)


@router.post(
    "/sessions/{session_id}/context-usage",
    response_model=ApiResponse[ContextUsage],
    responses=errors,
)
async def context_usage(session_id: str, body: ContextUsageRequest, request: Request):
    return envelope(
        request, await request.app.state.run_manager.context_usage(owner(request), session_id, body)
    )


@router.get(
    "/sessions/{session_id}/messages", response_model=ApiResponse[MessagesPage], responses=errors
)
async def list_messages(
    session_id: str,
    request: Request,
    after_sequence: Annotated[int, Query(ge=0, le=2**63 - 1)] = 0,
    before_sequence: Annotated[int | None, Query(ge=1, le=2**63 - 1)] = None,
    limit: Limit = 50,
):
    return envelope(
        request,
        await request.app.state.repository.list_messages(
            owner(request), session_id, after_sequence, before_sequence, limit
        ),
    )


@router.post(
    "/sessions/{session_id}/runs",
    status_code=202,
    response_model=ApiResponse[RunRecord],
    responses={
        **errors,
        200: {"model": ApiResponse[RunRecord], "description": "Idempotent replay"},
    },
)
async def create_run(
    session_id: str,
    body: CreateRun,
    request: Request,
    response: Response,
    idempotency_key: Annotated[str, Header(min_length=8, max_length=128)],
):
    run, created = await request.app.state.run_manager.submit(
        session_id, body, idempotency_key, request.state.request_id, owner(request)
    )
    response.status_code = 202 if created else 200
    response.headers["Location"] = f"/api/runs/{run['id']}"
    if not created:
        response.headers["Idempotency-Replayed"] = "true"
    return envelope(request, run)


@router.get(
    "/sessions/{session_id}/runs", response_model=ApiResponse[Page[RunRecord]], responses=errors
)
async def list_runs(
    session_id: str, request: Request, cursor: str | None = None, limit: Limit = 50
):
    return envelope(
        request,
        await request.app.state.repository.list_runs(owner(request), session_id, cursor, limit),
    )


@router.get("/runs/{run_id}", response_model=ApiResponse[RunRecord], responses=errors)
async def get_run(run_id: str, request: Request):
    return envelope(request, await request.app.state.repository.get_run(owner(request), run_id))


@router.get("/runs/{run_id}/approvals", response_model=ApiResponse[list[ToolApproval]])
async def list_tool_approvals(run_id: str, request: Request):
    return envelope(
        request, await request.app.state.repository.tool_approvals(owner(request), run_id)
    )


@router.post("/runs/{run_id}/approvals/{approval_id}", response_model=ApiResponse[ToolApproval])
async def decide_tool_approval(
    run_id: str, approval_id: str, body: ToolApprovalDecision, request: Request
):
    return envelope(
        request,
        await request.app.state.repository.decide_tool_approval(
            owner(request), run_id, approval_id, body.decision
        ),
    )


@router.post(
    "/runs/{run_id}/cancel",
    response_model=ApiResponse[RunRecord],
    responses={
        **errors,
        202: {"model": ApiResponse[RunRecord], "description": "Cancellation accepted"},
    },
)
async def cancel_run(run_id: str, request: Request, response: Response):
    run = await request.app.state.run_manager.cancel(owner(request), run_id)
    response.status_code = 202 if run["status"] == "cancelling" else 200
    return envelope(request, run)


def event_cursor(run: dict, value: str | None) -> int:
    if value is None:
        cursor = -1
    else:
        prefix, separator, sequence = value.rpartition(":")
        if not separator or prefix != run["id"] or not re.fullmatch(r"0|[1-9][0-9]*", sequence):
            raise PersistenceError("invalid_event_cursor", "Invalid event cursor.", 400)
        # Bound before int conversion/SQL binding, including Python's integer
        # conversion digit limit. Larger cursors are necessarily ahead.
        if len(sequence) > 19:
            raise PersistenceError("event_cursor_ahead", "The cursor is ahead of this run.", 409)
        cursor = int(sequence)
    if cursor > run["last_event_sequence"]:
        raise PersistenceError("event_cursor_ahead", "The cursor is ahead of this run.", 409)
    if cursor < run["first_available_event_sequence"] - 1:
        raise PersistenceError("event_history_expired", "The requested event history expired.", 410)
    return cursor


@router.get(
    "/runs/{run_id}/events",
    status_code=200,
    response_class=StreamingResponse,
    responses={
        **errors,
        200: {
            "description": "Persisted events after the requested cursor",
            "content": {
                "text/event-stream": {"schema": {"$ref": "#/components/schemas/PersistentEvent"}}
            },
        },
        204: {"description": "The terminal event has already been consumed"},
    },
)
async def subscribe(
    run_id: str,
    request: Request,
    after: str | None = None,
    last_event_id: Annotated[str | None, Header()] = None,
):
    repository = request.app.state.repository
    run = await repository.get_run(owner(request), run_id)
    cursor = event_cursor(run, last_event_id or after)
    if run["status"] in TERMINAL_RUN_STATUSES and cursor == run["last_event_sequence"]:
        return Response(status_code=204, headers={"Cache-Control": "no-store"})

    async def stream():
        nonlocal cursor
        heartbeat = request.app.state.settings.sse_heartbeat_seconds
        last_sent = monotonic()
        while True:
            # This generator owns only a database subscription. Closing it never
            # cancels the independently owned RunManager task.
            try:
                events = await repository.events(owner(request), run_id, cursor)
                for value in events:
                    event = PersistentEvent.model_validate(value)
                    cursor = event.sequence
                    yield (
                        f"id: {run_id}:{cursor}\n"
                        f"event: {event.event.type}\n"
                        f"data: {event.model_dump_json()}\n\n"
                    )
                    last_sent = monotonic()
                current = await repository.get_run(owner(request), run_id)
            except PersistenceError:
                # A transport/read failure cannot rewrite execution state.
                return
            if (
                current["status"] in TERMINAL_RUN_STATUSES
                and cursor >= current["last_event_sequence"]
            ):
                return
            if events:
                continue
            if monotonic() - last_sent >= heartbeat:
                yield ": ping\n\n"
                last_sent = monotonic()
            await asyncio.sleep(min(0.1, heartbeat))

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"},
    )
