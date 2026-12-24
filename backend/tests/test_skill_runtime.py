"""Progressive Skill loading stays bounded to one Run's selected snapshots."""

import base64
import json

import pytest

from app.contracts import ToolCallPart
from app.errors import GatewayError
from app.skill_runtime import skill_registry, system_prompt

LOAD = "skill_load"
READ = "skill_read_resource"


def skill(name="writing", *, resources=True):
    content = (
        f"---\nname: {name}\ndescription: Guidance for {name}.\n"
        "metadata:\n  private: PRIVATE_METADATA\n---\nPRIVATE_INSTRUCTIONS\n"
    )
    files = {"SKILL.md": text_file(content)}
    if resources:
        files.update(
            {
                "references/private-guide.md": text_file(f"PRIVATE_RESOURCE_{name}"),
                "assets/private-image.bin": {
                    "kind": "binary",
                    "content": None,
                    "base64": base64.b64encode(b"\x00\xff").decode(),
                    "size": 2,
                },
            }
        )
    return {
        "id": name,
        "name": name,
        "description": f"Guidance for {name}.",
        "digest": "d" * 64,
        "instructions": "PRIVATE_INSTRUCTIONS",
        "content": content,
        "files": files,
    }


def text_file(content):
    return {"kind": "text", "content": content, "base64": None, "size": len(content.encode())}


def names(registry):
    return [definition.name for definition in registry.list_definitions()]


async def call(registry, name, arguments):
    prepared = await registry.prepare(
        ToolCallPart(id="test_call", name=name, arguments=arguments), names(registry)
    )
    return await registry.execute(prepared)


def test_system_prompt_contains_only_trusted_guidance_and_no_skill_metadata():
    assert system_prompt([]) == []
    messages = system_prompt([skill(), skill("research")])
    assert len(messages) == 1 and messages[0]["role"] == "system"
    prompt = json.dumps(messages)
    assert "Guidance for writing." not in prompt
    assert "Guidance for research." not in prompt
    for excluded in (
        "PRIVATE_INSTRUCTIONS",
        "PRIVATE_RESOURCE",
        "PRIVATE_METADATA",
        "private-guide.md",
        "private-image.bin",
        "d" * 64,
    ):
        assert excluded not in prompt
    assert LOAD in prompt


@pytest.mark.parametrize("supports_tools", [False, True])
def test_no_selected_skills_provide_no_helpers(supports_tools):
    assert names(skill_registry([], supports_tools)) == []


@pytest.mark.parametrize("resources", [False, True])
def test_selected_skills_require_a_model_with_tools(resources):
    with pytest.raises(GatewayError) as failure:
        skill_registry([skill(resources=resources)], False)
    assert failure.value.status_code == 422
    assert failure.value.detail.code == "skills_require_tools"


def test_loader_is_always_available_but_reader_needs_an_extra_text_resource():
    standalone = skill(resources=False)
    assert names(skill_registry([standalone], True)) == [LOAD]
    standalone["files"]["assets/image.bin"] = {
        "kind": "binary",
        "content": None,
        "base64": "AP8=",
        "size": 2,
    }
    assert names(skill_registry([standalone], True)) == [LOAD]
    standalone["files"]["references/guide.md"] = text_file("A reference.")
    assert set(names(skill_registry([standalone], True))) == {LOAD, READ}


async def test_load_returns_body_and_sorted_file_metadata_without_resource_contents():
    selected = skill()
    registry = skill_registry([selected], True)
    result = await call(registry, LOAD, {"skill_id": "writing"})
    assert result.error is None and result.result.is_error is False
    payload = json.loads(result.result.content)
    assert payload == {
        "id": "writing",
        "name": "writing",
        "description": "Guidance for writing.",
        "digest": selected["digest"],
        "instructions": "PRIVATE_INSTRUCTIONS",
        "files": [
            {"path": path, "kind": file["kind"], "size": file["size"]}
            for path, file in sorted(selected["files"].items())
        ],
    }
    for excluded in ("PRIVATE_RESOURCE", "PRIVATE_METADATA", "AP8=", '"content"'):
        assert excluded not in result.result.content


async def test_unselected_load_fails_without_revealing_data_or_unlocking_resources():
    registry = skill_registry([skill()], True)
    result = await call(registry, LOAD, {"skill_id": "other"})
    assert result.error.code == "skill_resource_unavailable"
    assert result.result.is_error is True
    assert "PRIVATE" not in result.result.content
    blocked = await call(
        registry,
        READ,
        {
            "skill_id": "writing",
            "path": "references/private-guide.md",
        },
    )
    assert blocked.error.code == "skill_not_loaded"


async def test_read_requires_successful_load_of_the_same_skill_and_returns_text():
    registry = skill_registry([skill(), skill("research")], True)
    arguments = {"skill_id": "writing", "path": "references/private-guide.md"}
    blocked = await call(registry, READ, arguments)
    assert blocked.error.code == "skill_not_loaded"
    assert blocked.result.is_error is True
    assert "PRIVATE" not in blocked.result.content
    await call(registry, LOAD, {"skill_id": "research"})
    blocked = await call(registry, READ, arguments)
    assert blocked.error.code == "skill_not_loaded"
    await call(registry, LOAD, {"skill_id": "writing"})
    result = await call(registry, READ, arguments)
    assert result.error is None
    assert result.result.content == "PRIVATE_RESOURCE_writing"


async def test_loading_is_per_registry_and_repeated_loads_preserve_snapshot_results():
    first = skill_registry([skill()], True)
    loaded = await call(first, LOAD, {"skill_id": "writing"})
    repeated = await call(first, LOAD, {"skill_id": "writing"})
    assert loaded.result.content == repeated.result.content
    second = skill_registry([skill()], True)
    arguments = {"skill_id": "writing", "path": "references/private-guide.md"}
    blocked = await call(second, READ, arguments)
    assert blocked.error.code == "skill_not_loaded"
    assert (await call(first, READ, arguments)).error is None


@pytest.mark.parametrize(
    "path",
    [
        "assets/private-image.bin",
        "references/missing.md",
        "../outside",
        "/etc/passwd",
        "references\\private-guide.md",
        "references//private-guide.md",
        "./SKILL.md",
    ],
)
async def test_reader_rejects_binary_missing_and_unsafe_paths_after_load(path):
    registry = skill_registry([skill()], True)
    await call(registry, LOAD, {"skill_id": "writing"})
    result = await call(registry, READ, {"skill_id": "writing", "path": path})
    assert result.error.code == "skill_resource_unavailable"
    assert result.result.is_error is True and "PRIVATE" not in result.result.content


async def test_reader_never_resolves_an_unselected_skill_even_after_other_loads():
    registry = skill_registry([skill()], True)
    await call(registry, LOAD, {"skill_id": "writing"})
    result = await call(
        registry,
        READ,
        {
            "skill_id": "other",
            "path": "references/private-guide.md",
        },
    )
    assert result.error.code == "skill_resource_unavailable"
    assert "PRIVATE" not in result.result.content


@pytest.mark.parametrize(
    "name,arguments",
    [
        (LOAD, {}),
        (LOAD, {"skill_id": 1}),
        (LOAD, {"skill_id": None}),
        (LOAD, {"skill_id": "writing", "path": "SKILL.md"}),
        (READ, {"skill_id": "writing"}),
        (READ, {"path": "SKILL.md"}),
        (READ, {"skill_id": "writing", "path": None}),
        (READ, {"skill_id": "writing", "path": "SKILL.md", "execute": True}),
    ],
)
async def test_invalid_helper_arguments_do_not_load_or_execute_anything(name, arguments):
    registry = skill_registry([skill()], True)
    with pytest.raises(GatewayError) as failure:
        await registry.prepare(
            ToolCallPart(id="invalid", name=name, arguments=arguments), names(registry)
        )
    assert failure.value.detail.code == "invalid_tool_arguments"
    blocked = await call(registry, READ, {"skill_id": "writing", "path": "SKILL.md"})
    assert blocked.error.code == "skill_not_loaded"


async def test_scripts_are_only_read_and_never_executed(tmp_path):
    marker = tmp_path / "script-must-not-run"
    script = f"from pathlib import Path\nPath({str(marker)!r}).touch()\n"
    selected = skill(resources=False)
    selected["files"]["scripts/run.py"] = text_file(script)
    registry = skill_registry([selected], True)
    await call(registry, LOAD, {"skill_id": "writing"})
    result = await call(registry, READ, {"skill_id": "writing", "path": "scripts/run.py"})
    assert result.error is None and result.result.content == script
    assert not marker.exists()


async def test_unicode_resources_are_preserved_and_results_do_not_mutate_the_snapshot():
    selected = skill()
    selected["files"]["references/说明.md"] = text_file("正文：你好，世界。")
    registry = skill_registry([selected], True)
    loaded = await call(registry, LOAD, {"skill_id": "writing"})
    payload = json.loads(loaded.result.content)
    payload["files"].clear()
    payload["instructions"] = "Changed externally"
    result = await call(registry, READ, {"skill_id": "writing", "path": "references/说明.md"})
    assert result.error is None and result.result.content == "正文：你好，世界。"
    repeated = await call(registry, LOAD, {"skill_id": "writing"})
    assert json.loads(repeated.result.content)["instructions"] == "PRIVATE_INSTRUCTIONS"
    assert selected["files"]["references/说明.md"]["content"] == "正文：你好，世界。"
