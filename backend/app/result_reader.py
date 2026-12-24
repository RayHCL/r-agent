"""Reversible model views over tool results in the selected history branch."""

import hashlib
import json

from pydantic import Field

from app.context_usage import estimate_tokens
from app.contracts import ContractModel
from app.tools import RegisteredTool, ToolFailure, ToolRegistry

READ_RESULT = "read_tool_result"


class ResultPage(ContractModel):
    ref: str = Field(pattern=r"^result_[0-9a-f]{24}$")
    offset: int = Field(default=0, ge=0, le=2**31 - 1)
    limit: int = Field(default=1024, ge=1, le=2048)
    query: str | None = Field(default=None, min_length=1, max_length=256)


def project_results(
    history: list[dict], window: int | None, session_id: str
) -> tuple[list[dict], ToolRegistry]:
    # Never resolve client-supplied paths or search the entire database. The
    # repository has already applied ownership, eligibility and branch cutoffs.
    results: dict[str, str] = {}
    sources = {}
    projected = []
    threshold = min(4096, max(512, window // 5)) if window else 4096
    for message in history:
        if message["role"] == "assistant":
            sources.update(
                {
                    part["id"]: part["name"]
                    for part in message["content"]
                    if part["type"] == "tool_call"
                }
            )
        if message["role"] != "tool":
            projected.append(message)
            continue
        parts = []
        for part in message["content"]:
            raw = part["content"]
            source = sources.get(part["tool_call_id"])
            if source == READ_RESULT or estimate_tokens(raw) <= threshold:
                parts.append(part)
                continue
            digest = hashlib.sha256(json.dumps([session_id, part["tool_call_id"]]).encode())
            digest.update(raw.encode())
            ref = "result_" + digest.hexdigest()[:24]
            results[ref] = raw
            preview = {
                "ref": ref,
                "tool": source,
                "characters": len(raw),
                "preview": raw[: min(768, threshold // 3)],
                "read_with": READ_RESULT,
            }
            parts.append({**part, "content": json.dumps(preview, ensure_ascii=False)})
        projected.append({**message, "content": parts})

    async def read(args: ResultPage) -> str:
        raw = results.get(args.ref)
        if raw is None:
            raise ToolFailure("result_not_found", "No such result in the current conversation.")
        start = args.offset
        if start > len(raw):
            raise ToolFailure("invalid_offset", "Offset exceeds the result length.")
        if args.query:
            start = raw.find(args.query, start)
            if start < 0:
                return json.dumps({"ref": args.ref, "found": False})
        # Pages themselves must remain small, even in narrow windows with
        # multibyte text. next_offset is always the actual end, not start+limit.
        end = min(len(raw), start + args.limit, start + max(256, threshold // 2))
        return json.dumps(
            {
                "ref": args.ref,
                "offset": start,
                "text": raw[start:end],
                "next_offset": end if end < len(raw) else None,
            },
            ensure_ascii=False,
        )

    if not results:
        return projected, ToolRegistry()
    registry = ToolRegistry(
        [
            RegisteredTool(
                READ_RESULT,
                "Read a stored tool result by ref, without rerunning the tool. Offsets and limits "
                "are characters. Optional query seeks the first exact match at or after offset.",
                ResultPage,
                read,
            )
        ]
    )
    return projected, registry
