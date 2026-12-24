"""Delivery boundary regressions: replay must survive races and read failures."""

import pytest
from test_session_api import api, create_body, data, error, events, session, submit, wait_terminal

from app.api import event_cursor
from app.persistence import PersistenceError
from app.session_contracts import CreateRun


@pytest.mark.parametrize("field", ["after_sequence", "before_sequence"])
async def test_message_cursor_outside_sqlite_integer_range_is_validation_error(tmp_path, field):
    async with api(tmp_path) as (client, _):
        conversation = await session(client)
        error(
            await client.get(
                f"/api/sessions/{conversation['id']}/messages", params={field: str(2**63)}
            ),
            422,
            "invalid_request",
        )


async def test_queued_run_resumes_after_restart_with_same_id_and_input(tmp_path):
    async with api(tmp_path) as (client, app):
        # Persist a submission without a running dispatcher, matching a crash
        # between the create transaction and its in-memory wakeup.
        await app.state.run_manager.close()
        conversation = await session(client)
        created, fresh = await app.state.run_manager.submit(
            conversation["id"],
            CreateRun.model_validate(create_body()),
            "queued-submit",
            "req_saved",
        )
        assert fresh and created["status"] == "queued"
    async with api(tmp_path) as (client, _):
        done = await wait_terminal(client, created["id"])
        assert done["status"] == "completed"
        history = data(await client.get(f"/api/sessions/{conversation['id']}/messages"))["items"]
        assert [message["role"] for message in history] == ["user", "assistant"]
        assert history[0]["id"] == created["input_message_id"]
        replay = events(await client.get(f"/api/runs/{created['id']}/events"))
        assert {event["request_id"] for event in replay} == {"req_saved"}


async def test_event_created_after_empty_read_is_not_lost_on_terminal_check(tmp_path, monkeypatch):
    async with api(tmp_path) as (client, app):
        conversation = await session(client)
        run = data(await submit(client, conversation["id"]), 202)
        await wait_terminal(client, run["id"])
        repo = app.state.repository
        original = repo.events
        read_count = 0

        async def race_read(*args, **kwargs):
            nonlocal read_count
            read_count += 1
            if read_count == 1:
                # Model the gap between reading no new events and observing a
                # newer terminal Run/high-water mark in the following query.
                return []
            return await original(*args, **kwargs)

        monkeypatch.setattr(repo, "events", race_read)
        replay = events(await client.get(f"/api/runs/{run['id']}/events"))
        assert read_count >= 2
        assert replay[-1]["event"]["type"] == "agent.completed"


async def test_subscription_storage_failure_never_rewrites_terminal_run(tmp_path, monkeypatch):
    async with api(tmp_path) as (client, app):
        conversation = await session(client)
        run = data(await submit(client, conversation["id"]), 202)
        terminal = await wait_terminal(client, run["id"])
        repo = app.state.repository
        original = repo.events
        before = await original("local", run["id"], -1)

        async def fail_read(*args, **kwargs):
            raise PersistenceError("storage_unavailable", "Storage is unavailable.", 503)

        monkeypatch.setattr(repo, "events", fail_read)
        response = await client.get(f"/api/runs/{run['id']}/events")
        assert response.status_code == 200 and not response.content
        assert data(await client.get(f"/api/runs/{run['id']}")) == terminal
        monkeypatch.setattr(repo, "events", original)
        assert events(await client.get(f"/api/runs/{run['id']}/events")) == before


def test_cursor_expired_boundary_and_invalid_oversized_cursor():
    run = {"id": "run_test", "first_available_event_sequence": 5, "last_event_sequence": 9}
    assert event_cursor(run, "run_test:4") == 4
    for cursor in [None, "run_test:3"]:
        with pytest.raises(PersistenceError) as caught:
            event_cursor(run, cursor)
        assert caught.value.code == "event_history_expired"
    with pytest.raises(PersistenceError) as caught:
        event_cursor(run, "run_test:" + "9" * 5000)
    assert caught.value.code == "event_cursor_ahead"


async def test_all_openapi_references_resolve(tmp_path):
    async with api(tmp_path) as (client, _):
        schema = (await client.get("/openapi.json")).json()

    def visit(value):
        if isinstance(value, dict):
            if "$ref" in value:
                reference = value["$ref"]
                assert reference.startswith("#/")
                target = schema
                for part in reference[2:].split("/"):
                    target = target[part.replace("~1", "/").replace("~0", "~")]
            for child in value.values():
                visit(child)
        elif isinstance(value, list):
            for child in value:
                visit(child)

    visit(schema)
