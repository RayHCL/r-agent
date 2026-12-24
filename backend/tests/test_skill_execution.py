"""Skills selected through the API remain scoped and durable throughout Agent runs."""

import asyncio
import io
import json
import sqlite3
import zipfile

import httpx
import pytest
from model_helpers import model_config, model_stream, tool_call
from test_anthropic_adapter import response as anthropic_response
from test_anthropic_adapter import stream_events as anthropic_events
from test_openai_adapters import message_item, response_output, sse
from test_session_api import (
    BlockingModelStream,
    api,
    create_body,
    data,
    error,
    events,
    session,
    submit,
    wait_terminal,
)

LOAD_TOOL = "skill_load"
RESOURCE_TOOL = "skill_read_resource"


async def import_skill(
    client,
    name="writing",
    text="Use the WRITING_GUIDANCE marker.",
    *,
    enabled=True,
    files=None,
    metadata="",
):
    content = (
        f"---\nname: {name}\ndescription: Guidance for {name}.\n{metadata}---\n\n{text}\n"
    ).encode()
    upload = ("SKILL.md", content, "text/markdown")
    if files is not None:
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, "w") as package:
            package.writestr("SKILL.md", content)
            for path, value in files.items():
                package.writestr(path, value)
        upload = (f"{name}.zip", archive.getvalue(), "application/zip")
    return data(
        await client.post(
            "/api/skills/import",
            files={"file": upload},
            data={"enabled": str(enabled).lower()},
        ),
        201,
    )


def provider_response(protocol, *, name=None, arguments=None, call_id="call_1"):
    """A complete provider turn, including a native tool call when requested."""
    if protocol == "openai_chat":
        if name:
            return model_stream(
                {"tool_calls": [tool_call(name=name, arguments=arguments, call_id=call_id)]},
                finish="tool_calls",
            )
        return model_stream({"content": "Done"})
    if protocol == "openai_responses":
        item = (
            {
                "type": "function_call",
                "id": f"fc_{call_id}",
                "call_id": call_id,
                "name": name,
                "arguments": json.dumps(arguments),
            }
            if name
            else message_item("Done")
        )
        return sse([{"type": "response.completed", "response": response_output(item)}])
    if not name:
        return sse(anthropic_events())
    return sse(
        [
            {"type": "message_start", "message": anthropic_response(content=[], reason=None)},
            {
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "tool_use", "id": call_id, "name": name, "input": {}},
            },
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "input_json_delta", "partial_json": json.dumps(arguments)},
            },
            {"type": "content_block_stop", "index": 0},
            {
                "type": "message_delta",
                "delta": {"stop_reason": "tool_use"},
                "usage": {"output_tokens": 10},
            },
            {"type": "message_stop"},
        ]
    )


def system_text(payload):
    if "system" in payload:
        return json.dumps(payload["system"], ensure_ascii=False)
    messages = payload.get("messages", payload.get("input", []))
    return json.dumps(
        [item for item in messages if item.get("role") == "system"], ensure_ascii=False
    )


def catalog_text(payload):
    messages = payload.get("messages", payload.get("input", []))
    return json.dumps([item for item in messages if item.get("role") == "user"], ensure_ascii=False)


def declared_tools(payload):
    return {tool.get("function", tool)["name"] for tool in payload.get("tools", [])}


def selected_ids(run):
    return [skill["id"] for skill in run["config"]["skills"]]


@pytest.mark.parametrize("protocol", ["openai_chat", "openai_responses", "anthropic_messages"])
async def test_unused_selected_skills_expose_only_name_and_description_each_step(
    tmp_path, protocol
):
    requests = []

    def handler(request):
        requests.append(json.loads(request.content))
        return provider_response(
            protocol, name="echo" if len(requests) == 1 else None, arguments={"text": "hello"}
        )

    async with api(tmp_path, handler, model=model_config(protocol=protocol)) as (client, _):
        skill = await import_skill(
            client,
            files={"private-guide.txt": "PRIVATE_RESOURCE"},
            metadata="allowed-tools: echo\nmetadata:\n  private-marker: PRIVATE_METADATA\n",
        )
        created = await session(client)
        run = data(await submit(client, created["id"], body=create_body(skills=[skill["id"]])), 202)
        final = await wait_terminal(client, run["id"])
        assert final["status"] == "completed", final["error"]
        assert final["steps"] == 2
        assert final["tool_calls"] == 1
        assert len(requests) == 2
        for payload in requests:
            assert catalog_text(payload).count("Guidance for writing.") == 1
            assert "Guidance for writing." not in system_text(payload)
            assert "WRITING_GUIDANCE" not in json.dumps(payload)
            assert "private-guide.txt" not in json.dumps(payload)
            assert "PRIVATE_METADATA" not in json.dumps(payload)
            assert "PRIVATE_RESOURCE" not in json.dumps(payload)
            assert declared_tools(payload) == {"echo", LOAD_TOOL, RESOURCE_TOOL}
        assert run["config"]["skills"] == [
            {"id": skill["id"], "name": skill["name"], "digest": skill["digest"]}
        ]
        replay = events(await client.get(f"/api/runs/{run['id']}/events"))
        history = data(await client.get(f"/api/sessions/{created['id']}/messages"))["items"]
        assert "WRITING_GUIDANCE" not in json.dumps([run, final, replay, history])
        assert all(message["role"] != "system" for message in history)


async def test_session_defaults_survive_restart_and_explicit_selection_is_per_run(tmp_path):
    requests = []

    def handler(request):
        requests.append(json.loads(request.content))
        return model_stream({"content": "Done"})

    async with api(tmp_path, handler) as (client, _):
        first = await import_skill(client, "first", "FIRST_SESSION_GUIDANCE")
        second = await import_skill(client, "second", "SECOND_SESSION_GUIDANCE")
        a = data(await client.post("/api/sessions", json={"skill_ids": [first["id"]]}), 201)
        b = await session(client)
        b = data(await client.patch(f"/api/sessions/{b['id']}", json={"skill_ids": [second["id"]]}))
        assert a["skill_ids"] == [first["id"]]
        assert b["skill_ids"] == [second["id"]]

    async with api(tmp_path, handler) as (client, _):
        for saved in [a, b]:
            assert (
                data(await client.get(f"/api/sessions/{saved['id']}"))["skill_ids"]
                == saved["skill_ids"]
            )
        inherited = data(await submit(client, a["id"], body=create_body(tools=[])), 202)
        assert (await wait_terminal(client, inherited["id"]))["status"] == "completed"
        assert selected_ids(inherited) == [first["id"]]
        assert "Guidance for first." in catalog_text(requests[-1])
        assert "Guidance for second." not in catalog_text(requests[-1])
        assert "SESSION_GUIDANCE" not in json.dumps(requests[-1])

        cleared = data(await submit(client, b["id"], body=create_body(tools=[], skills=[])), 202)
        assert (await wait_terminal(client, cleared["id"]))["status"] == "completed"
        assert selected_ids(cleared) == []
        assert "SESSION_GUIDANCE" not in system_text(requests[-1])
        assert data(await client.get(f"/api/sessions/{b['id']}"))["skill_ids"] == [second["id"]]

        override = data(
            await submit(
                client,
                a["id"],
                key="override-second-skill",
                body=create_body(
                    tools=[],
                    skills=[second["id"]],
                    expected_last_message_sequence=2,
                ),
            ),
            202,
        )
        assert (await wait_terminal(client, override["id"]))["status"] == "completed"
        assert selected_ids(override) == [second["id"]]
        assert "Guidance for first." not in catalog_text(requests[-1])
        assert "Guidance for second." in catalog_text(requests[-1])
        assert "SESSION_GUIDANCE" not in json.dumps(requests[-1])
        assert data(await client.get(f"/api/sessions/{a['id']}"))["skill_ids"] == [first["id"]]


@pytest.mark.parametrize("change", ["disable", "delete"])
async def test_disabling_or_deleting_removes_all_session_defaults_and_persists(tmp_path, change):
    async with api(tmp_path) as (client, _):
        selected = await import_skill(client, "selected")
        retained = await import_skill(client, "retained")
        sessions = [
            data(
                await client.post(
                    "/api/sessions", json={"skill_ids": [selected["id"], retained["id"]]}
                ),
                201,
            )
            for _ in range(2)
        ]
        untouched = await session(client)
        if change == "disable":
            changed = await client.patch(f"/api/skills/{selected['id']}", json={"enabled": False})
            assert changed.is_success, changed.text
        else:
            changed = await client.delete(f"/api/skills/{selected['id']}")
            assert changed.is_success, changed.text
        for created in sessions:
            assert data(await client.get(f"/api/sessions/{created['id']}"))["skill_ids"] == [
                retained["id"]
            ]
        assert data(await client.get(f"/api/sessions/{untouched['id']}"))["skill_ids"] == []

    async with api(tmp_path) as (client, _):
        for created in sessions:
            assert data(await client.get(f"/api/sessions/{created['id']}"))["skill_ids"] == [
                retained["id"]
            ]


@pytest.mark.parametrize(
    "selection,status,code",
    [
        (["missing"], 404, "skill_not_found"),
        (["disabled"], 409, "skill_disabled"),
    ],
)
async def test_unavailable_selection_rejected_before_messages_runs_or_provider_call(
    tmp_path,
    selection,
    status,
    code,
):
    async with api(tmp_path, lambda _: pytest.fail("Invalid skill selection called the model")) as (
        client,
        _,
    ):
        await import_skill(client, "disabled", enabled=False)
        created = await session(client)
        error(await submit(client, created["id"], body=create_body(skills=selection)), status, code)
        assert data(await client.get(f"/api/sessions/{created['id']}/runs"))["items"] == []
        assert data(await client.get(f"/api/sessions/{created['id']}/messages"))["items"] == []
        error(
            await client.patch(f"/api/sessions/{created['id']}", json={"skill_ids": selection}),
            status,
            code,
        )
        assert data(await client.get(f"/api/sessions/{created['id']}"))["skill_ids"] == []
        error(await client.post("/api/sessions", json={"skill_ids": selection}), status, code)
        assert len(data(await client.get("/api/sessions"))["items"]) == 1


@pytest.mark.parametrize("selection", [["writing", "writing"], [f"s-{i}" for i in range(9)], None])
async def test_invalid_skill_selection_shape_is_rejected_without_mutations(tmp_path, selection):
    async with api(tmp_path, lambda _: pytest.fail("Invalid skill selection called the model")) as (
        client,
        _,
    ):
        await import_skill(client)
        created = await session(client)
        response = await submit(client, created["id"], body=create_body(skills=selection))
        assert response.status_code == 422, response.text
        response = await client.patch(
            f"/api/sessions/{created['id']}", json={"skill_ids": selection}
        )
        assert response.status_code == 422, response.text
        response = await client.post("/api/sessions", json={"skill_ids": selection})
        assert response.status_code == 422, response.text
        assert len(data(await client.get("/api/sessions"))["items"]) == 1
        assert data(await client.get(f"/api/sessions/{created['id']}/runs"))["items"] == []
        assert data(await client.get(f"/api/sessions/{created['id']}/messages"))["items"] == []


async def test_combined_instruction_budget_checked_before_run_creation(tmp_path):
    async with api(tmp_path, lambda _: pytest.fail("Oversized instructions called the model")) as (
        client,
        _,
    ):
        skills = [await import_skill(client, f"large-{i}", "x" * 50_000) for i in range(3)]
        created = await session(client)
        response = await submit(
            client, created["id"], body=create_body(skills=[s["id"] for s in skills])
        )
        assert response.status_code in {413, 422}, response.text
        assert data(await client.get(f"/api/sessions/{created['id']}/runs"))["items"] == []
        assert data(await client.get(f"/api/sessions/{created['id']}/messages"))["items"] == []


async def test_idempotent_retry_retains_original_skill_snapshot_after_delete(tmp_path):
    calls = 0

    def handler(_):
        nonlocal calls
        calls += 1
        return model_stream({"content": "Done"})

    async with api(tmp_path, handler) as (client, _):
        skill = await import_skill(client)
        created = data(await client.post("/api/sessions", json={"skill_ids": [skill["id"]]}), 201)
        original_body = create_body(tools=[])
        run = data(await submit(client, created["id"], body=original_body), 202)
        final = await wait_terminal(client, run["id"])
        assert final["status"] == "completed"
        assert (await client.delete(f"/api/skills/{skill['id']}")).is_success
        replay = data(await submit(client, created["id"], body=original_body))
        assert replay == final
        assert selected_ids(replay) == [skill["id"]]
        error(
            await submit(client, created["id"], body=create_body(tools=[], skills=[])),
            409,
            "idempotency_conflict",
        )
        assert calls == 1
        assert len(data(await client.get(f"/api/sessions/{created['id']}/messages"))["items"]) == 2


@pytest.mark.parametrize("change", ["disable", "delete_reimport"])
async def test_running_run_uses_original_instructions_and_resource_after_configuration_change(
    tmp_path, change
):
    entered, release = asyncio.Event(), asyncio.Event()
    requests = []

    async def handler(request):
        requests.append(json.loads(request.content))
        if len(requests) == 1:
            entered.set()
            await release.wait()
            return provider_response(
                "openai_chat",
                name=LOAD_TOOL,
                arguments={"skill_id": "writing"},
            )
        if len(requests) == 2:
            return provider_response(
                "openai_chat",
                name=RESOURCE_TOOL,
                arguments={
                    "skill_id": "writing",
                    "path": "references/guide.txt",
                },
                call_id="call_2",
            )
        return model_stream({"content": "Done"})

    async with api(tmp_path, handler) as (client, _):
        skill = await import_skill(
            client, text="ORIGINAL_SNAPSHOT", files={"references/guide.txt": "ORIGINAL_RESOURCE"}
        )
        created = data(await client.post("/api/sessions", json={"skill_ids": [skill["id"]]}), 201)
        run = data(await submit(client, created["id"], body=create_body(tools=[])), 202)
        await asyncio.wait_for(entered.wait(), 2)
        try:
            if change == "disable":
                response = await client.patch(f"/api/skills/{skill['id']}", json={"enabled": False})
                assert response.is_success, response.text
            else:
                response = await client.delete(f"/api/skills/{skill['id']}")
                assert response.is_success, response.text
                replacement = await import_skill(
                    client,
                    text="REPLACEMENT_SNAPSHOT",
                    files={"references/guide.txt": "REPLACEMENT_RESOURCE"},
                )
                assert replacement["id"] == skill["id"]
                assert replacement["digest"] != skill["digest"]
            assert data(await client.get(f"/api/sessions/{created['id']}"))["skill_ids"] == []
        finally:
            release.set()
        final = await wait_terminal(client, run["id"])
        assert final["status"] == "completed", final["error"]
        assert final["config"]["skills"] == run["config"]["skills"]
        assert len(requests) == 3
        for payload in requests:
            assert "ORIGINAL_SNAPSHOT" not in system_text(payload)
            assert "REPLACEMENT" not in json.dumps(payload)
        assert "ORIGINAL_SNAPSHOT" not in json.dumps(requests[0])
        assert "references/guide.txt" not in json.dumps(requests[0])
        assert "ORIGINAL_SNAPSHOT" in json.dumps(requests[1]["messages"][-1])
        assert "ORIGINAL_RESOURCE" not in json.dumps(requests[1])
        assert "ORIGINAL_RESOURCE" in json.dumps(requests[2]["messages"][-1])
        replay = events(await client.get(f"/api/runs/{run['id']}/events"))
        tool_events = [
            event["event"] for event in replay if event["event"]["type"].startswith("tool.")
        ]
        assert [event["type"] for event in tool_events] == [
            "tool.started",
            "tool.completed",
            "tool.started",
            "tool.completed",
        ]
        assert [event["name"] for event in tool_events] == [
            LOAD_TOOL,
            LOAD_TOOL,
            RESOURCE_TOOL,
            RESOURCE_TOOL,
        ]
        loaded = json.loads(tool_events[1]["result"]["content"])
        assert loaded["instructions"] == skill["instructions"]
        assert loaded["digest"] == skill["digest"]
        assert tool_events[-1]["status"] == "success"
        assert "ORIGINAL_RESOURCE" in json.dumps(tool_events[-1]["result"])
        assert "REPLACEMENT" not in json.dumps(tool_events)
        resumed = events(
            await client.get(
                f"/api/runs/{run['id']}/events",
                params={"after": f"{run['id']}:{replay[7]['sequence']}"},
            ),
            first=8,
        )
        assert resumed == replay[8:]


async def test_queued_snapshot_survives_restart_and_replaces_old_eager_prompt(tmp_path):
    blocked = BlockingModelStream()
    async with api(
        tmp_path,
        lambda _: httpx.Response(
            200,
            stream=blocked,
            headers={"content-type": "text/event-stream"},
        ),
        max_concurrent_runs=1,
    ) as (client, _):
        busy = await session(client)
        data(await submit(client, busy["id"]), 202)
        await asyncio.wait_for(blocked.entered.wait(), 2)
        skill = await import_skill(
            client, text="QUEUED_INSTRUCTIONS", files={"guide.txt": "QUEUED_RESOURCE"}
        )
        queued_session = await session(client)
        run = data(
            await submit(
                client, queued_session["id"], body=create_body(skills=[skill["id"]], tools=[])
            ),
            202,
        )
        assert data(await client.get(f"/api/runs/{run['id']}"))["status"] == "queued"
        assert (await client.delete(f"/api/skills/{skill['id']}")).is_success

    # A queued row created before progressive loading may still contain the old
    # full-body system prompt. Only this fixture's closed, temporary DB is edited.
    with sqlite3.connect(tmp_path / "runs.sqlite3") as database:
        snapshot = json.loads(
            database.execute(
                "SELECT data FROM run_snapshots WHERE run_id=?",
                (run["id"],),
            ).fetchone()[0]
        )
        snapshot["system_prompt"] = [
            {
                "role": "system",
                "content": [
                    {
                        "type": "text",
                        "text": "OLD_EAGER_INSTRUCTION_MARKER\n" + skill["instructions"],
                    }
                ],
            }
        ]
        database.execute(
            "UPDATE run_snapshots SET data=? WHERE run_id=?", (json.dumps(snapshot), run["id"])
        )

    requests = []

    def handler(request):
        requests.append(json.loads(request.content))
        if len(requests) == 1:
            return provider_response(
                "openai_chat",
                name=LOAD_TOOL,
                arguments={"skill_id": skill["id"]},
            )
        if len(requests) == 2:
            return provider_response(
                "openai_chat",
                name=RESOURCE_TOOL,
                arguments={"skill_id": skill["id"], "path": "guide.txt"},
                call_id="call_2",
            )
        return model_stream({"content": "Done"})

    async with api(tmp_path, handler) as (client, _):
        final = await wait_terminal(client, run["id"])
        assert final["status"] == "completed", final["error"]
        assert final["steps"] == 3
        assert final["config"]["skills"] == run["config"]["skills"]
        assert len(requests) == 3
        assert all("QUEUED_INSTRUCTIONS" not in system_text(payload) for payload in requests)
        assert all(
            "OLD_EAGER_INSTRUCTION_MARKER" not in json.dumps(payload) for payload in requests
        )
        assert all("Guidance for writing." in catalog_text(payload) for payload in requests)
        assert "QUEUED_INSTRUCTIONS" not in json.dumps(requests[0])
        assert "QUEUED_INSTRUCTIONS" in json.dumps(requests[1])
        assert "QUEUED_RESOURCE" in json.dumps(requests[-1]["messages"][-1])


@pytest.mark.parametrize(
    "skill_id,path",
    [
        ("writing", "../outside.txt"),
        ("writing", "/etc/passwd"),
        ("writing", "references/../../SKILL.md"),
        ("writing", "missing.txt"),
        ("writing", "image.bin"),
        ("unselected", "guide.txt"),
        ("missing", "guide.txt"),
    ],
)
async def test_resource_tool_rejects_unselected_missing_binary_or_escaping_files(
    tmp_path, skill_id, path
):
    requests = []

    def handler(request):
        requests.append(json.loads(request.content))
        if len(requests) == 1:
            return provider_response(
                "openai_chat",
                name=LOAD_TOOL,
                arguments={"skill_id": "writing"},
            )
        return provider_response(
            "openai_chat",
            name=RESOURCE_TOOL if len(requests) == 2 else None,
            arguments={"skill_id": skill_id, "path": path},
            call_id="call_2",
        )

    async with api(tmp_path, handler) as (client, _):
        selected = await import_skill(
            client, files={"guide.txt": "SELECTED", "image.bin": b"\x00\xff"}
        )
        await import_skill(client, "unselected", files={"guide.txt": "UNSELECTED_RESOURCE_SECRET"})
        created = await session(client)
        run = data(
            await submit(
                client, created["id"], body=create_body(skills=[selected["id"]], tools=[])
            ),
            202,
        )
        final = await wait_terminal(client, run["id"])
        assert final["status"] == "completed", final["error"]
        replay = events(await client.get(f"/api/runs/{run['id']}/events"))
        results = [event["event"] for event in replay if event["event"]["type"] == "tool.completed"]
        assert len(results) == 2
        assert results[0]["status"] == "success"
        assert results[1]["status"] == "error"
        assert results[1]["result"]["is_error"] is True
        assert results[1]["error"] is not None
        assert "UNSELECTED_RESOURCE_SECRET" not in json.dumps([requests, replay])


@pytest.mark.parametrize("supports_tools", [True, False])
@pytest.mark.parametrize("has_text_resource", [True, False])
async def test_resource_helper_is_scoped_to_selected_skills_and_tool_capable_model(
    tmp_path, supports_tools, has_text_resource
):
    requests = []

    def handler(request):
        requests.append(json.loads(request.content))
        return model_stream({"content": "Done"})

    async with api(tmp_path, handler, model=model_config(supports_tools=supports_tools)) as (
        client,
        _,
    ):
        skill = await import_skill(
            client,
            files={"guide.txt": "GUIDE_TEXT"} if has_text_resource else {"asset.bin": b"\x00\xff"},
            metadata="allowed-tools: echo\n",
        )
        tools = (await client.get("/api/tools")).json()["data"]
        assert not {LOAD_TOOL, RESOURCE_TOOL}.intersection(tool["name"] for tool in tools)
        chosen = data(await client.post("/api/sessions", json={"skill_ids": [skill["id"]]}), 201)
        response = await submit(
            client,
            chosen["id"],
            body=create_body(skills=[skill["id"]], tools=[]),
        )
        if supports_tools:
            run = data(response, 202)
            assert (await wait_terminal(client, run["id"]))["status"] == "completed"
            assert "Guidance for writing." in catalog_text(requests[-1])
            assert "WRITING_GUIDANCE" not in json.dumps(requests[-1])
            assert declared_tools(requests[-1]) == (
                {LOAD_TOOL, RESOURCE_TOOL} if has_text_resource else {LOAD_TOOL}
            )
        else:
            error(response, 422, "skills_require_tools")
            error(
                await submit(client, chosen["id"], body=create_body(tools=[])),
                422,
                "skills_require_tools",
            )
            assert data(await client.get(f"/api/sessions/{chosen['id']}/runs"))["items"] == []
            assert data(await client.get(f"/api/sessions/{chosen['id']}/messages"))["items"] == []
            assert requests == []
        other = await session(client)
        none = data(await submit(client, other["id"], body=create_body(skills=[], tools=[])), 202)
        assert (await wait_terminal(client, none["id"]))["status"] == "completed"
        assert declared_tools(requests[-1]) == set()
        assert "WRITING_GUIDANCE" not in system_text(requests[-1])
        tools = (await client.get("/api/tools")).json()["data"]
        assert not {LOAD_TOOL, RESOURCE_TOOL}.intersection(tool["name"] for tool in tools)


@pytest.mark.parametrize("protocol", ["openai_chat", "openai_responses", "anthropic_messages"])
async def test_resource_requires_same_run_load_and_error_is_recoverable(tmp_path, protocol):
    requests = []
    turns = [
        (RESOURCE_TOOL, {"skill_id": "writing", "path": "guide.txt"}),
        (LOAD_TOOL, {"skill_id": "writing"}),
        (RESOURCE_TOOL, {"skill_id": "writing", "path": "guide.txt"}),
        (None, None),
    ]

    def handler(request):
        requests.append(json.loads(request.content))
        name, arguments = turns[len(requests) - 1]
        return provider_response(
            protocol, name=name, arguments=arguments, call_id=f"call_{len(requests)}"
        )

    async with api(tmp_path, handler, model=model_config(protocol=protocol)) as (client, _):
        skill = await import_skill(client, files={"guide.txt": "DEFERRED_RESOURCE"})
        created = await session(client)
        run = data(
            await submit(client, created["id"], body=create_body(skills=[skill["id"]], tools=[])),
            202,
        )
        final = await wait_terminal(client, run["id"])
        assert final["status"] == "completed", final["error"]
        assert final["steps"] == 4
        assert final["tool_calls"] == 3
        replay = events(await client.get(f"/api/runs/{run['id']}/events"))
        completed = [
            event["event"] for event in replay if event["event"]["type"] == "tool.completed"
        ]
        assert [event["status"] for event in completed] == ["error", "success", "success"]
        assert completed[0]["error"]["code"] == "skill_not_loaded"
        assert "WRITING_GUIDANCE" not in json.dumps(requests[1])
        assert "WRITING_GUIDANCE" in json.dumps(requests[2])
        assert all("DEFERRED_RESOURCE" not in json.dumps(payload) for payload in requests[:3])
        assert "DEFERRED_RESOURCE" in json.dumps(requests[3])


@pytest.mark.parametrize("requested", ["unselected", "missing"])
async def test_skill_load_cannot_reveal_unselected_or_missing_package(tmp_path, requested):
    requests = []

    def handler(request):
        requests.append(json.loads(request.content))
        return provider_response(
            "openai_chat",
            name=LOAD_TOOL if len(requests) == 1 else None,
            arguments={"skill_id": requested},
        )

    async with api(tmp_path, handler) as (client, _):
        selected = await import_skill(client)
        await import_skill(
            client,
            "unselected",
            "UNSELECTED_INSTRUCTION_SECRET",
            files={"hidden-reference.txt": "UNSELECTED_RESOURCE_SECRET"},
        )
        created = await session(client)
        run = data(
            await submit(
                client, created["id"], body=create_body(skills=[selected["id"]], tools=[])
            ),
            202,
        )
        final = await wait_terminal(client, run["id"])
        assert final["status"] == "completed", final["error"]
        replay = events(await client.get(f"/api/runs/{run['id']}/events"))
        result = next(
            event["event"] for event in replay if event["event"]["type"] == "tool.completed"
        )
        assert result["status"] == "error"
        assert result["error"]["code"] == "skill_resource_unavailable"
        public = json.dumps([requests, replay])
        assert "UNSELECTED_INSTRUCTION_SECRET" not in public
        assert "UNSELECTED_RESOURCE_SECRET" not in public
        assert "hidden-reference.txt" not in public


@pytest.mark.parametrize("name", [LOAD_TOOL, RESOURCE_TOOL])
async def test_skill_helpers_cannot_be_manually_granted_as_global_tools(tmp_path, name):
    async with api(tmp_path, lambda _: pytest.fail("Reserved tool called the model")) as (
        client,
        _,
    ):
        skill = await import_skill(client, files={"guide.txt": "TEXT"})
        created = await session(client)
        response = await submit(
            client, created["id"], body=create_body(tools=[name], skills=[skill["id"]])
        )
        assert response.status_code == 422, response.text
        assert data(await client.get(f"/api/sessions/{created['id']}/runs"))["items"] == []
        assert data(await client.get(f"/api/sessions/{created['id']}/messages"))["items"] == []


async def test_cancelled_run_load_history_does_not_authorize_resource_in_next_run(tmp_path):
    requests = []
    blocked = BlockingModelStream()
    turns = {
        1: (LOAD_TOOL, {"skill_id": "writing"}),
        3: (RESOURCE_TOOL, {"skill_id": "writing", "path": "guide.txt"}),
        4: (LOAD_TOOL, {"skill_id": "writing"}),
        5: (RESOURCE_TOOL, {"skill_id": "writing", "path": "guide.txt"}),
        6: (None, None),
    }

    def handler(request):
        requests.append(json.loads(request.content))
        if len(requests) == 2:
            return httpx.Response(
                200, stream=blocked, headers={"content-type": "text/event-stream"}
            )
        name, arguments = turns[len(requests)]
        return provider_response(
            "openai_chat", name=name, arguments=arguments, call_id=f"call_{len(requests)}"
        )

    async with api(tmp_path, handler) as (client, _):
        skill = await import_skill(client, files={"guide.txt": "NEW_RUN_RESOURCE"})
        created = data(await client.post("/api/sessions", json={"skill_ids": [skill["id"]]}), 201)
        first = data(await submit(client, created["id"], body=create_body(tools=[])), 202)
        await asyncio.wait_for(blocked.entered.wait(), 2)
        assert "WRITING_GUIDANCE" in json.dumps(requests[1])
        data(await client.post(f"/api/runs/{first['id']}/cancel"), 202)
        assert (await wait_terminal(client, first["id"]))["status"] == "cancelled"
        saved = data(await client.get(f"/api/sessions/{created['id']}"))
        next_run = data(
            await submit(
                client,
                created["id"],
                key="next-after-loaded-cancel",
                body=create_body(
                    tools=[],
                    expected_last_message_sequence=saved["last_message_sequence"],
                ),
            ),
            202,
        )
        final = await wait_terminal(client, next_run["id"])
        assert final["status"] == "completed", final["error"]
        replay = events(await client.get(f"/api/runs/{next_run['id']}/events"))
        results = [event["event"] for event in replay if event["event"]["type"] == "tool.completed"]
        assert [event["status"] for event in results] == ["error", "success", "success"]
        assert results[0]["error"]["code"] == "skill_not_loaded"
        assert "NEW_RUN_RESOURCE" not in json.dumps(requests[:5])
        assert "NEW_RUN_RESOURCE" in json.dumps(requests[5])
        assert "WRITING_GUIDANCE" not in system_text(requests[-1])


async def test_script_resource_is_returned_as_text_and_never_executed(tmp_path):
    sentinel = tmp_path / "must-not-exist.txt"
    script = f"from pathlib import Path\nPath({str(sentinel)!r}).write_text('executed')\n"
    requests = []

    def handler(request):
        requests.append(json.loads(request.content))
        if len(requests) == 1:
            return provider_response(
                "openai_chat",
                name=LOAD_TOOL,
                arguments={"skill_id": "writing"},
            )
        return provider_response(
            "openai_chat",
            name=RESOURCE_TOOL if len(requests) == 2 else None,
            arguments={"skill_id": "writing", "path": "scripts/example.py"},
            call_id="call_2",
        )

    async with api(tmp_path, handler) as (client, _):
        skill = await import_skill(client, files={"scripts/example.py": script})
        created = await session(client)
        run = data(
            await submit(client, created["id"], body=create_body(skills=[skill["id"]], tools=[])),
            202,
        )
        assert (await wait_terminal(client, run["id"]))["status"] == "completed"
        assert "write_text" in json.dumps(requests[-1]["messages"][-1])
        assert not sentinel.exists()


@pytest.mark.parametrize("protocol", ["openai_chat", "openai_responses", "anthropic_messages"])
async def test_resource_tool_result_returns_through_each_model_protocol(tmp_path, protocol):
    requests = []

    def handler(request):
        requests.append(json.loads(request.content))
        if len(requests) == 1:
            return provider_response(
                protocol,
                name=LOAD_TOOL,
                arguments={"skill_id": "writing"},
            )
        return provider_response(
            protocol,
            name=RESOURCE_TOOL if len(requests) == 2 else None,
            arguments={"skill_id": "writing", "path": "guide.txt"},
            call_id="call_2",
        )

    async with api(tmp_path, handler, model=model_config(protocol=protocol)) as (client, _):
        skill = await import_skill(
            client,
            files={"guide.txt": "RESOURCE_ROUND_TRIP"},
            metadata="metadata:\n  private-marker: RAW_METADATA_SECRET\n",
        )
        unused = await import_skill(
            client,
            "unused",
            "UNUSED_BODY_SECRET",
            files={"unused-secret.txt": "UNUSED_RESOURCE_SECRET"},
        )
        created = await session(client)
        run = data(
            await submit(
                client,
                created["id"],
                body=create_body(skills=[skill["id"], unused["id"]], tools=[]),
            ),
            202,
        )
        final = await wait_terminal(client, run["id"])
        assert final["status"] == "completed", final["error"]
        assert final["steps"] == 3
        assert final["tool_calls"] == 2
        assert len(requests) == 3
        assert all(declared_tools(payload) == {LOAD_TOOL, RESOURCE_TOOL} for payload in requests)
        assert all("RESOURCE_ROUND_TRIP" not in system_text(payload) for payload in requests)
        assert all("WRITING_GUIDANCE" not in system_text(payload) for payload in requests)
        assert all("guide.txt" not in system_text(payload) for payload in requests)
        assert all("UNUSED_BODY_SECRET" not in json.dumps(payload) for payload in requests)
        assert all("unused-secret.txt" not in json.dumps(payload) for payload in requests)
        assert all("UNUSED_RESOURCE_SECRET" not in json.dumps(payload) for payload in requests)
        assert all("RAW_METADATA_SECRET" not in json.dumps(payload) for payload in requests)
        assert "RESOURCE_ROUND_TRIP" not in json.dumps(requests[0])
        assert "WRITING_GUIDANCE" not in json.dumps(requests[0])
        assert "guide.txt" not in json.dumps(requests[0])
        assert "WRITING_GUIDANCE" in json.dumps(requests[1])
        assert "RESOURCE_ROUND_TRIP" not in json.dumps(requests[1])
        assert "RESOURCE_ROUND_TRIP" in json.dumps(requests[2])
        replay = events(await client.get(f"/api/runs/{run['id']}/events"))
        completed = [
            event["event"] for event in replay if event["event"]["type"] == "tool.completed"
        ]
        assert [event["name"] for event in completed] == [LOAD_TOOL, RESOURCE_TOOL]
        assert all(event["status"] == "success" for event in completed)
        loaded = json.loads(completed[0]["result"]["content"])
        assert loaded == {
            "id": skill["id"],
            "name": skill["name"],
            "description": skill["description"],
            "digest": skill["digest"],
            "instructions": skill["instructions"],
            "files": skill["files"],
        }


async def test_active_skill_run_can_be_stopped_and_next_run_uses_current_selection(tmp_path):
    blocked = BlockingModelStream()
    requests = []

    def handler(request):
        requests.append(json.loads(request.content))
        if len(requests) == 1:
            return httpx.Response(
                200, stream=blocked, headers={"content-type": "text/event-stream"}
            )
        return model_stream({"content": "Done"})

    async with api(tmp_path, handler) as (client, _):
        skill = await import_skill(client, files={"guide.txt": "GUIDANCE"})
        created = data(await client.post("/api/sessions", json={"skill_ids": [skill["id"]]}), 201)
        run = data(await submit(client, created["id"], body=create_body(tools=[])), 202)
        await asyncio.wait_for(blocked.entered.wait(), 2)
        data(await client.post(f"/api/runs/{run['id']}/cancel"), 202)
        cancelled = await wait_terminal(client, run["id"])
        assert cancelled["status"] == "cancelled"
        assert blocked.closed.is_set()
        replay = events(await client.get(f"/api/runs/{run['id']}/events"))
        assert replay[-1]["event"]["type"] == "agent.cancelled"
        assert "Guidance for writing." in catalog_text(requests[0])
        assert "WRITING_GUIDANCE" not in json.dumps(requests[0])
        assert declared_tools(requests[0]) == {LOAD_TOOL, RESOURCE_TOOL}
        updated = data(await client.patch(f"/api/sessions/{created['id']}", json={"skill_ids": []}))
        assert updated["active_run_id"] is None
        followup = data(
            await submit(
                client,
                created["id"],
                key="followup-after-cancel",
                body=create_body(
                    tools=[],
                    expected_last_message_sequence=updated["last_message_sequence"],
                ),
            ),
            202,
        )
        assert (await wait_terminal(client, followup["id"]))["status"] == "completed"
        assert selected_ids(followup) == []
        assert "WRITING_GUIDANCE" not in system_text(requests[-1])
        assert declared_tools(requests[-1]) == set()
