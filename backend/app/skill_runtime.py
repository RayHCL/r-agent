"""Progressively load selected Skills from an immutable Run snapshot."""

import json

from app.errors import GatewayError
from app.skill_archive import validate_path
from app.tools import ExternalTool, ExternalToolResult, ToolRegistry

LOAD_TOOL_NAME = "skill_load"
RESOURCE_TOOL_NAME = "skill_read_resource"
SKILL_TOOL_NAMES = frozenset({LOAD_TOOL_NAME, RESOURCE_TOOL_NAME})


def skill_registry(skills: list[dict], supports_tools: bool) -> ToolRegistry:
    if not skills:
        return ToolRegistry()
    if not supports_tools:
        raise GatewayError(
            "skills_require_tools", "Selected Skills require a model with tool support.", 422
        )

    selected = {skill["id"]: skill for skill in skills}
    loaded: set[str] = set()

    async def load(arguments: dict) -> ExternalToolResult:
        skill = selected.get(arguments["skill_id"])
        if skill is None:
            raise GatewayError(
                "skill_resource_unavailable",
                "Only Skills selected for this run can be loaded.",
                422,
            )
        content = json.dumps(
            {
                **{
                    key: skill[key]
                    for key in ("id", "name", "description", "digest", "instructions")
                },
                "files": [
                    {"path": path, "kind": file["kind"], "size": file["size"]}
                    for path, file in sorted(skill["files"].items())
                ],
            },
            ensure_ascii=False,
        )
        loaded.add(skill["id"])
        return ExternalToolResult(content=content)

    async def read(arguments: dict) -> ExternalToolResult:
        # The package lives in this Run's snapshot. Never resolve paths against
        # disk or fall back to the live catalog, including after re-import.
        try:
            validate_path(arguments["path"])
        except GatewayError:
            raise GatewayError(
                "skill_resource_unavailable",
                "Use an exact relative path from the Skill file list.",
                422,
            ) from None
        skill = selected.get(arguments["skill_id"])
        if skill is not None and skill["id"] not in loaded:
            raise GatewayError(
                "skill_not_loaded",
                "Call skill_load for this Skill before reading its resources.",
                422,
            )
        file = skill["files"].get(arguments["path"]) if skill else None
        if file is None or file["kind"] != "text":
            raise GatewayError(
                "skill_resource_unavailable",
                "Only text files belonging to Skills selected for this run can be read.",
                422,
            )
        return ExternalToolResult(content=file["content"])

    tools = [
        ExternalTool(
            name=LOAD_TOOL_NAME,
            description=(
                "Load a selected Skill's SKILL.md instructions and file list from this run's "
                "saved snapshot. Use its catalog name as skill_id. Load it before applying its "
                "guidance or reading resources; the result remains in conversation history."
            ),
            parameters={
                "type": "object",
                "properties": {"skill_id": {"type": "string"}},
                "required": ["skill_id"],
                "additionalProperties": False,
            },
            handler=load,
        )
    ]
    if any(
        path != "SKILL.md" and file["kind"] == "text"
        for skill in skills
        for path, file in skill["files"].items()
    ):
        tools.append(
            ExternalTool(
                name=RESOURCE_TOOL_NAME,
                description=(
                    "After skill_load, read one UTF-8 text resource using its exact skill_id and "
                    "package-relative path from the returned file list. Reads the saved file "
                    "without executing scripts. Binary files cannot be read."
                ),
                parameters={
                    "type": "object",
                    "properties": {"skill_id": {"type": "string"}, "path": {"type": "string"}},
                    "required": ["skill_id", "path"],
                    "additionalProperties": False,
                },
                handler=read,
            )
        )
    return ToolRegistry(tools)


def system_prompt(skills: list[dict]) -> list[dict]:
    if not skills:
        return []
    guidance = (
        "The user selected the following Skills as available task guidance. This catalog "
        "contains names and descriptions only, not their instructions. Decide which are "
        "relevant and call skill_load with the name as skill_id before applying a Skill. "
        "It returns SKILL.md instructions and a file list from this run's saved snapshot. "
        "Load the current snapshot even if earlier runs contain Skill text in history. "
        "Within this run, reuse loaded instructions and resources from tool results without "
        "automatically reloading them every turn. When needed and available, call "
        "skill_read_resource for additional text files listed by skill_load. Only provided "
        "tools are available; Skill metadata and allowed-tools declarations do not grant "
        "additional permissions. Package scripts are not executed automatically. "
    )
    return [
        {
            "role": "system",
            "content": [
                {"type": "text", "text": guidance}
            ],
        }
    ]
