import asyncio
import json
import sqlite3
import threading

import pytest

from app.contracts import ChatRequest, GenerationOptions, ModelOutput
from app.persistence import PersistenceError, Repository
from app.session_contracts import MessageRecord, PersistentEvent, RunRecord, SessionRecord

OWNER = "local"
INPUT = {"role": "user", "content": [{"type": "text", "text": "hello"}]}
CONFIG = {
    "model": "test",
    "protocol": "openai_chat",
    "tools": ["echo"],
    "options": GenerationOptions().model_dump(mode="json"),
    "max_steps": None,
}


@pytest.fixture
async def repo(tmp_path):
    repository = Repository(tmp_path / "sessions.sqlite3")
    await repository.open()
    yield repository
    try:

        def validate_records():
            for row in repository._db.execute("SELECT id,owner_id FROM sessions"):
                SessionRecord.model_validate(repository._session(row["owner_id"], row["id"]))
            for table, contract in (
                ("runs", RunRecord),
                ("messages", MessageRecord),
                ("run_events", PersistentEvent),
            ):
                for row in repository._db.execute(f"SELECT data FROM {table}"):
                    contract.model_validate_json(row[0])

        await repository._call(validate_records)
    finally:
        await repository.close()


async def create_run(repo, *, sid=None, key="submission-1", fingerprint="request-1", expected=0):
    if sid is None:
        sid = (await repo.create_session(OWNER, "test session"))["id"]
    return await repo.create_run(
        OWNER,
        sid,
        key,
        fingerprint,
        "request-id",
        expected,
        CONFIG,
        {"model": {"id": "test"}, "tool_version": "1"},
        INPUT,
    )


def output(*calls):
    content = list(calls) if calls else [{"type": "text", "text": "final"}]
    return ModelOutput.model_validate(
        {
            "message": {"role": "assistant", "content": content},
            "finish_reason": "tool_calls" if calls else "stop",
            "usage": {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15},
        }
    ).model_dump(mode="json")


def tool(call_id):
    return {"type": "tool_call", "id": call_id, "name": "echo", "arguments": {"text": "hello"}}


def result(call_id):
    return {"type": "tool_result", "tool_call_id": call_id, "content": "hello", "is_error": False}


async def tool_step(repo, run, *call_ids):
    rid = run["id"]
    assert await repo.claim(rid)
    step_id, mid = await repo.begin_step(rid)
    assert await repo.record_model_output(rid, mid, output(*(tool(cid) for cid in call_ids)), False)
    return step_id, mid


def assert_error(error, code, status=409):
    assert isinstance(error, PersistenceError)
    assert error.code == code
    assert error.status == status


async def test_session_metadata_and_owner_filtered_cursor(repo):
    first = await repo.create_session(OWNER, "first")
    second = await repo.create_session(OWNER, "second")
    await repo.create_session("other-owner", "private")
    page = await repo.list_sessions(OWNER, "active", None, 1)
    assert len(page["items"]) == 1
    assert page["next_cursor"]
    next_page = await repo.list_sessions(OWNER, "active", page["next_cursor"], 1)
    assert {page["items"][0]["id"], next_page["items"][0]["id"]} == {first["id"], second["id"]}
    assert next_page["next_cursor"] is None
    with pytest.raises(PersistenceError) as caught:
        await repo.list_sessions("other-owner", "active", page["next_cursor"], 1)
    assert_error(caught.value, "invalid_request", 422)
    updated = await repo.update_session(
        OWNER, first["id"], {"status": "archived", "title": "renamed"}
    )
    assert updated["title"] == "renamed"
    assert updated["status"] == "archived"
    assert len((await repo.list_sessions(OWNER, "active", None, 50))["items"]) == 1
    with pytest.raises(PersistenceError) as caught:
        await repo.get_session("other-owner", first["id"])
    assert_error(caught.value, "session_not_found", 404)


async def test_create_atomically_persists_input_events_and_private_snapshot(repo):
    run, created = await create_run(repo)
    assert created and run["status"] == "queued"
    assert run["last_event_sequence"] == 1
    assert run["context_cutoff_sequence"] == 1
    assert not {"snapshot", "owner_id", "idempotency_key", "fingerprint"} & run.keys()
    loaded, snapshot = await repo.load_run(run["id"])
    assert loaded == run
    assert snapshot == {"model": {"id": "test"}, "tool_version": "1"}
    events = await repo.events(OWNER, run["id"], -1)
    assert [event["sequence"] for event in events] == [0, 1]
    assert [event["event"]["type"] for event in events] == ["agent.queued", "message.created"]
    assert events[1]["event"]["message"]["id"] == run["input_message_id"]
    assert events[1]["event"]["message"]["context_eligible"] is True
    assert (await repo.get_session(OWNER, run["session_id"]))["active_run_id"] == run["id"]
    assert await repo.context(OWNER, run["session_id"], run["context_cutoff_sequence"]) == [INPUT]


async def test_same_key_concurrency_creates_exactly_one_run_and_input(repo):
    sid = (await repo.create_session(OWNER, "concurrent"))["id"]
    submissions = await asyncio.gather(*(create_run(repo, sid=sid) for _ in range(8)))
    assert sum(created for _, created in submissions) == 1
    assert len({run["id"] for run, _ in submissions}) == 1
    assert len((await repo.list_messages(OWNER, sid, 0, None, 50))["items"]) == 1
    rid = submissions[0][0]["id"]
    await repo.cancel(OWNER, rid)
    replayed, created = await create_run(repo, sid=sid)
    assert replayed["id"] == rid and not created
    assert replayed["status"] == "cancelled"
    with pytest.raises(PersistenceError) as caught:
        await create_run(repo, sid=sid, fingerprint="different")
    assert_error(caught.value, "idempotency_conflict")


async def test_different_keys_serialize_busy_check_without_orphan_input(repo):
    sid = (await repo.create_session(OWNER, "concurrent"))["id"]
    results = await asyncio.gather(
        create_run(repo, sid=sid, key="submission-A"),
        create_run(repo, sid=sid, key="submission-B"),
        return_exceptions=True,
    )
    accepted = [r for r in results if isinstance(r, tuple)]
    errors = [r for r in results if isinstance(r, Exception)]
    assert len(accepted) == len(errors) == 1
    assert_error(errors[0], "session_busy")
    assert len((await repo.list_messages(OWNER, sid, 0, None, 50))["items"]) == 1
    with pytest.raises(PersistenceError) as caught:
        await repo.update_session(OWNER, sid, {"status": "archived"})
    assert_error(caught.value, "session_busy")
    await repo.cancel(OWNER, accepted[0][0]["id"])
    with pytest.raises(PersistenceError) as caught:
        await create_run(repo, sid=sid, key="next-submission")
    assert_error(caught.value, "session_history_conflict")
    await repo.update_session(OWNER, sid, {"status": "archived"})
    with pytest.raises(PersistenceError) as caught:
        await create_run(repo, sid=sid, key="next-submission", expected=1)
    assert_error(caught.value, "session_archived")


async def test_owner_checked_for_all_read_and_mutating_run_paths(repo):
    run, _ = await create_run(repo)
    for operation in (
        repo.get_run("other", run["id"]),
        repo.cancel("other", run["id"]),
        repo.events("other", run["id"], -1),
    ):
        with pytest.raises(PersistenceError) as caught:
            await operation
        assert_error(caught.value, "run_not_found", 404)
    for operation in (
        repo.list_messages("other", run["session_id"], 0, None, 50),
        repo.list_runs("other", run["session_id"], None, 50),
        repo.context("other", run["session_id"]),
        repo.lookup_submission("other", run["session_id"], "submission-1", "request-1"),
    ):
        with pytest.raises(PersistenceError) as caught:
            await operation
        assert_error(caught.value, "session_not_found", 404)


async def test_normal_two_steps_atomic_completion_and_immutable_event_replay(repo):
    run, _ = await create_run(repo)
    rid = run["id"]
    await tool_step(repo, run, "call-1")
    assert await repo.begin_tool(rid, "call-1", "echo", {"text": "hello"})
    assert await repo.complete_tool(rid, "call-1", "echo", result("call-1"), None, 4)
    assert await repo.complete_step(rid)
    _, mid = await repo.begin_step(rid)
    assert await repo.append_delta(rid, mid, {"type": "text.delta", "index": 0, "delta": "fi"})
    assert await repo.append_delta(rid, mid, {"type": "text.delta", "index": 0, "delta": "nal"})
    before_completion = await repo.events(OWNER, rid, -1)
    assert await repo.record_model_output(rid, mid, output(), True)
    saved = await repo.get_run(OWNER, rid)
    assert saved["status"] == "completed" and saved["output_message_id"] == mid
    assert saved["steps"] == 2 and saved["tool_calls"] == 1
    assert saved["usage"] == {"input_tokens": 20, "output_tokens": 10, "total_tokens": 30}
    assert saved["output"]["usage"]["total_tokens"] == 15
    assert (await repo.get_session(OWNER, run["session_id"]))["active_run_id"] is None
    events = await repo.events(OWNER, rid, -1)
    assert events[: len(before_completion)] == before_completion
    assert [e["sequence"] for e in events] == list(range(len(events)))
    assert [e["event"]["type"] for e in events[-3:]] == [
        "message.updated",
        "agent.step.completed",
        "agent.completed",
    ]
    assert await repo.cancel(OWNER, rid) == saved
    assert await repo.finish(rid, "interrupted") == saved
    assert not await repo.claim(rid)
    assert not await repo.append_delta(
        rid, mid, {"type": "text.delta", "index": 0, "delta": "late"}
    )
    assert not await repo.record_model_output(rid, mid, output(), True)
    assert await repo.events(OWNER, rid, -1) == events
    context = await repo.context(OWNER, run["session_id"])
    assert len(context) == 4
    ChatRequest(model="test", messages=context)
    messages = (await repo.list_messages(OWNER, run["session_id"], 0, None, 50))["items"]
    assert messages[-1]["content"] == output()["message"]["content"]
    assert messages[-1]["draft"] is None


async def test_partial_draft_retained_and_excluded_from_next_context(repo):
    run, _ = await create_run(repo)
    rid = run["id"]
    await repo.claim(rid)
    _, mid = await repo.begin_step(rid)
    for delta in (
        {"type": "text.delta", "index": 0, "delta": "thinking aloud"},
        {
            "type": "tool_call.delta",
            "index": 1,
            "id": "call-1",
            "name": "echo",
            "arguments_delta": '{"text":',
        },
        {"type": "tool_call.delta", "index": 1, "arguments_delta": '"hello"'},
    ):
        assert await repo.append_delta(rid, mid, delta)
    first_cancel = await repo.cancel(OWNER, rid)
    assert first_cancel["status"] == "cancelling"
    assert await repo.cancel(OWNER, rid) == first_cancel
    assert not await repo.record_model_output(rid, mid, output(), True)
    saved = await repo.finish(rid, "cancelled")
    assert saved["usage"] == dict.fromkeys(("input_tokens", "output_tokens", "total_tokens"))
    messages = (await repo.list_messages(OWNER, run["session_id"], 0, None, 50))["items"]
    assert messages[-1]["status"] == "partial"
    assert messages[-1]["content"] == []
    assert messages[-1]["draft"] == {
        "text_blocks": [{"index": 0, "text": "thinking aloud"}],
        "tool_calls": [
            {"index": 1, "id": "call-1", "name": "echo", "arguments_text": '{"text":"hello"'}
        ],
    }
    assert await repo.context(OWNER, run["session_id"]) == [INPUT]
    events = await repo.events(OWNER, rid, -1)
    types = [e["event"]["type"] for e in events]
    assert types.count("agent.cancel_requested") == 1
    assert types[-3:] == ["message.updated", "agent.step.cancelled", "agent.cancelled"]
    assert not any(name in types for name in ("tool.started", "tool.skipped", "tool.interrupted"))


async def test_cancellation_repairs_only_missing_tools_and_allows_real_result_after_intent(repo):
    run, _ = await create_run(repo)
    rid = run["id"]
    await tool_step(repo, run, "known", "unknown", "unstarted")
    await repo.begin_tool(rid, "known", "echo", {"text": "hello"})
    await repo.begin_tool(rid, "unknown", "echo", {"text": "hello"})
    await repo.cancel(OWNER, rid)
    assert await repo.complete_tool(rid, "known", "echo", result("known"), None, 5)
    assert not await repo.begin_tool(rid, "unstarted", "echo", {"text": "hello"})
    saved = await repo.finish(
        rid, "failed", {"code": "cleanup_failed", "message": "Cleanup failed.", "retryable": False}
    )
    assert saved["status"] == "cancelled" and saved["error"] is None
    assert saved["tool_calls"] == 2
    assert saved["usage"]["total_tokens"] == 15
    messages = (await repo.list_messages(OWNER, run["session_id"], 0, None, 50))["items"]
    assert [m["origin"] for m in messages] == ["user", "model", "tool", "runtime", "runtime"]
    assert messages[2]["content"] == [result("known")]
    assert json.loads(messages[3]["content"][0]["content"])["code"] == "tool_outcome_unknown"
    assert json.loads(messages[4]["content"][0]["content"])["code"] == "tool_not_started"
    events = await repo.events(OWNER, rid, -1)
    endings = [
        e["event"]
        for e in events
        if e["event"]["type"] in {"tool.completed", "tool.interrupted", "tool.skipped"}
    ]
    assert [(e["tool_call_id"], e["type"]) for e in endings] == [
        ("known", "tool.completed"),
        ("unknown", "tool.interrupted"),
        ("unstarted", "tool.skipped"),
    ]
    assert endings[1]["outcome"] == "unknown"
    assert endings[1]["reason"] == "run_cancelled"
    next_run, _ = await create_run(repo, sid=run["session_id"], key="submission-2", expected=5)
    history = await repo.context(OWNER, run["session_id"], next_run["context_cutoff_sequence"])
    assert len(history) == 6
    ChatRequest(model="test", messages=history)


async def test_queued_cancel_and_claim_race_has_single_valid_outcome(repo):
    for _ in range(10):
        run, _ = await create_run(repo)
        cancel, claimed = await asyncio.gather(repo.cancel(OWNER, run["id"]), repo.claim(run["id"]))
        assert not claimed and cancel["status"] == "cancelled"
        assert cancel["steps"] == cancel["tool_calls"] == 0
        assert cancel["usage"]["total_tokens"] == 0
        events = await repo.events(OWNER, run["id"], -1)
        assert [e["event"]["type"] for e in events] == [
            "agent.queued",
            "message.created",
            "agent.cancel_requested",
            "agent.cancelled",
        ]


@pytest.mark.parametrize("completion_first", [True, False])
async def test_final_commit_and_cancel_compete_in_transaction_order(repo, completion_first):
    run, _ = await create_run(repo)
    rid = run["id"]
    await repo.claim(rid)
    _, mid = await repo.begin_step(rid)
    operations = [repo.record_model_output(rid, mid, output(), True), repo.cancel(OWNER, rid)]
    if not completion_first:
        operations.reverse()
    await asyncio.gather(*operations)
    saved = await repo.get_run(OWNER, rid)
    if completion_first:
        assert saved["status"] == "completed"
    else:
        assert saved["status"] == "cancelling"
        saved = await repo.finish(rid, "cancelled")
    events = await repo.events(OWNER, rid, -1)
    terminal = [e for e in events if e["event"]["type"] in {"agent.completed", "agent.cancelled"}]
    assert len(terminal) == 1
    assert terminal[0]["event"]["type"] == f"agent.{saved['status']}"


async def test_reopen_recovers_interrupted_leaves_queued_and_preserves_events(tmp_path):
    path = tmp_path / "restart.sqlite3"
    repo = Repository(path)
    await repo.open()
    interrupted_run, _ = await create_run(repo)
    rid = interrupted_run["id"]
    await tool_step(repo, interrupted_run, "call-1", "call-2")
    await repo.begin_tool(rid, "call-1", "echo", {"text": "hello"})
    await repo.cancel(OWNER, rid)
    queued_run, _ = await create_run(repo)
    before = await repo.events(OWNER, rid, -1)
    await repo.close()
    restarted = Repository(path)
    await restarted.open()
    try:
        await restarted.recover()
        saved = await restarted.get_run(OWNER, rid)
        assert saved["status"] == "interrupted"
        assert saved["error"]["code"] == "executor_lost"
        assert await restarted.queued() == [queued_run["id"]]
        events = await restarted.events(OWNER, rid, -1)
        assert events[: len(before)] == before
        assert events[-1]["event"]["type"] == "agent.interrupted"
        assert events[-2]["event"]["type"] == "agent.step.interrupted"
        ChatRequest(model="test", messages=await restarted.context(OWNER, saved["session_id"]))
        await restarted.recover()
        assert await restarted.events(OWNER, rid, -1) == events
    finally:
        await restarted.close()


async def test_message_and_run_pagination_use_distinct_stable_cursors(repo):
    run, _ = await create_run(repo)
    sid = run["session_id"]
    await repo.claim(run["id"])
    _, mid = await repo.begin_step(run["id"])
    await repo.record_model_output(run["id"], mid, output(), True)
    run2, _ = await create_run(repo, sid=sid, key="submission-2", expected=2)
    page = await repo.list_messages(OWNER, sid, 0, None, 1)
    assert page["next_after_sequence"] == 1
    second = await repo.list_messages(OWNER, sid, 1, run2["context_cutoff_sequence"], 1)
    assert [m["sequence"] for m in second["items"]] == [2]
    assert second["next_after_sequence"] is None
    runs = await repo.list_runs(OWNER, sid, None, 1)
    older = await repo.list_runs(OWNER, sid, runs["next_cursor"], 1)
    assert {runs["items"][0]["id"], older["items"][0]["id"]} == {run["id"], run2["id"]}
    assert older["next_cursor"] is None
    with pytest.raises(PersistenceError) as caught:
        await repo.list_sessions(OWNER, "active", runs["next_cursor"], 1)
    assert_error(caught.value, "invalid_request", 422)


async def test_file_ownership_lock_prevents_second_executor(tmp_path):
    first = Repository(tmp_path / "locked.sqlite3")
    second = Repository(tmp_path / "locked.sqlite3")
    await first.open()
    try:
        with pytest.raises(PersistenceError) as caught:
            await second.open()
        assert_error(caught.value, "storage_unavailable", 503)
        assert caught.value.retryable
        await first.close()
        await second.open()
        assert (await second.create_session(OWNER, "available"))["title"] == "available"
    finally:
        await first.close()
        await second.close()


async def test_failed_transaction_rolls_back_message_events_and_slot(repo, monkeypatch):
    sid = (await repo.create_session(OWNER, "rollback"))["id"]
    original = repo._event

    def fail_second(run, payload, **kwargs):
        original(run, payload, **kwargs)
        if payload["type"] == "message.created":
            raise sqlite3.OperationalError("secret database path should not escape")

    monkeypatch.setattr(repo, "_event", fail_second)
    with pytest.raises(PersistenceError) as caught:
        await create_run(repo, sid=sid)
    assert_error(caught.value, "storage_unavailable", 503)
    assert "secret" not in caught.value.message
    session = await repo.get_session(OWNER, sid)
    assert session["last_message_sequence"] == 0 and session["active_run_id"] is None
    assert (await repo.list_messages(OWNER, sid, 0, None, 50))["items"] == []
    assert (await repo.list_runs(OWNER, sid, None, 50))["items"] == []
    monkeypatch.setattr(repo, "_event", original)
    assert (await create_run(repo, sid=sid))[1]


async def test_final_transaction_failure_does_not_release_slot_or_publish_partial_final(
    repo, monkeypatch
):
    run, _ = await create_run(repo)
    rid = run["id"]
    await repo.claim(rid)
    _, mid = await repo.begin_step(rid)
    original = repo._event
    before = await repo.events(OWNER, rid, -1)

    def fail_terminal(run, payload, **kwargs):
        original(run, payload, **kwargs)
        if payload["type"] == "agent.completed":
            raise sqlite3.OperationalError("disk full")

    monkeypatch.setattr(repo, "_event", fail_terminal)
    with pytest.raises(PersistenceError):
        await repo.record_model_output(rid, mid, output(), True)
    assert (await repo.get_run(OWNER, rid))["status"] == "running"
    assert (await repo.get_session(OWNER, run["session_id"]))["active_run_id"] == rid
    assert await repo.events(OWNER, rid, -1) == before
    messages = (await repo.list_messages(OWNER, run["session_id"], 0, None, 50))["items"]
    assert messages[-1]["status"] == "streaming"
    monkeypatch.setattr(repo, "_event", original)
    await repo.finish(rid, "failed")


async def test_cancellation_waits_for_inflight_commit_before_releasing_connection(
    repo, monkeypatch
):
    started = threading.Event()
    release = threading.Event()
    original = repo._event

    def block_commit(run, payload, **kwargs):
        original(run, payload, **kwargs)
        if payload["type"] == "message.created":
            started.set()
            assert release.wait(5)

    monkeypatch.setattr(repo, "_event", block_commit)
    sid = (await repo.create_session(OWNER, "cancel transaction"))["id"]
    submission = asyncio.create_task(create_run(repo, sid=sid))
    assert await asyncio.to_thread(started.wait, 5)
    submission.cancel()
    lookup = asyncio.create_task(repo.get_session(OWNER, sid))
    await asyncio.sleep(0)
    assert not submission.done() and not lookup.done()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await submission
    saved = await lookup
    assert saved["active_run_id"] and saved["last_message_sequence"] == 1
    assert len(await repo.events(OWNER, saved["active_run_id"], -1)) == 2


async def test_database_constraints_reject_second_active_run_and_terminal_event(repo):
    run, _ = await create_run(repo)

    def duplicate_active():
        row = dict(repo._db.execute("SELECT * FROM runs WHERE id=?", (run["id"],)).fetchone())
        row.update(id="run-duplicate", idempotency_key="other-key")
        repo._db.execute("INSERT INTO runs VALUES (?,?,?,?,?,?,?,?,?,?,?)", tuple(row.values()))

    with pytest.raises(PersistenceError):
        await repo._call(duplicate_active)
    await repo.cancel(OWNER, run["id"])

    def duplicate_terminal():
        row = dict(
            repo._db.execute(
                "SELECT * FROM run_events WHERE run_id=? AND event_type='agent.cancelled'",
                (run["id"],),
            ).fetchone()
        )
        row["sequence"] += 1
        repo._db.execute("INSERT INTO run_events VALUES (?,?,?,?,?,?)", tuple(row.values()))

    with pytest.raises(PersistenceError):
        await repo._call(duplicate_terminal)


async def test_memory_storage_and_unknown_schema_version(tmp_path):
    memory = Repository(":memory:")
    await memory.open()
    try:
        assert (await create_run(memory))[0]["status"] == "queued"
    finally:
        await memory.close()
    path = tmp_path / "future.sqlite3"
    with sqlite3.connect(path) as connection:
        connection.execute("PRAGMA user_version=999")
    future = Repository(path)
    with pytest.raises(PersistenceError) as caught:
        await future.open()
    assert_error(caught.value, "storage_unavailable", 503)
    await future.close()


@pytest.mark.parametrize("cancelled", [False, True])
async def test_confirmed_usage_survives_invalid_or_cancelled_output(repo, cancelled):
    run, _ = await create_run(repo)
    rid = run["id"]
    await repo.claim(rid)
    _, mid = await repo.begin_step(rid)
    if cancelled:
        await repo.cancel(OWNER, rid)
    assert await repo.record_usage(rid, mid, output()["usage"])
    assert not await repo.record_usage(rid, mid, output()["usage"])
    saved = await repo.finish(
        rid,
        "failed",
        {
            "code": "step_limit_exceeded",
            "message": "Step limit exceeded.",
            "retryable": False,
        },
    )
    assert saved["status"] == ("cancelled" if cancelled else "failed")
    assert saved["usage"] == output()["usage"]
    assert (await repo.events(OWNER, rid, -1))[-1]["event"]["usage"] == output()["usage"]
    messages = (await repo.list_messages(OWNER, run["session_id"], 0, None, 50))["items"]
    assert messages[-1]["status"] == "partial"


async def test_usage_recorded_before_final_output_is_not_counted_twice(repo):
    run, _ = await create_run(repo)
    rid = run["id"]
    await repo.claim(rid)
    _, mid = await repo.begin_step(rid)
    assert await repo.record_usage(rid, mid, output()["usage"])
    assert await repo.record_model_output(rid, mid, output(), True)
    assert (await repo.get_run(OWNER, rid))["usage"] == output()["usage"]


async def test_queued_run_cannot_be_interrupted(repo):
    run, _ = await create_run(repo)
    with pytest.raises(ValueError, match="queued"):
        await repo.finish(run["id"], "interrupted")
    assert (await repo.get_run(OWNER, run["id"]))["status"] == "queued"


async def test_run_cannot_be_cancelled_without_persisted_stop_intent(repo):
    run, _ = await create_run(repo)
    await repo.claim(run["id"])
    with pytest.raises(ValueError, match="cancellation request"):
        await repo.finish(run["id"], "cancelled")
    assert (await repo.get_run(OWNER, run["id"]))["status"] == "running"


async def test_delta_index_cannot_change_content_type(repo):
    run, _ = await create_run(repo)
    await repo.claim(run["id"])
    _, mid = await repo.begin_step(run["id"])
    await repo.append_delta(run["id"], mid, {"type": "text.delta", "index": 0, "delta": "hello"})
    with pytest.raises(ValueError, match="content type"):
        await repo.append_delta(
            run["id"],
            mid,
            {
                "type": "tool_call.delta",
                "index": 0,
                "id": "call-1",
                "name": "echo",
            },
        )
    await repo.finish(run["id"], "failed")


async def test_cancellation_cleanup_rolls_back_synthetic_results_and_terminal(repo, monkeypatch):
    run, _ = await create_run(repo)
    rid = run["id"]
    await tool_step(repo, run, "call-1")
    await repo.begin_tool(rid, "call-1", "echo", {"text": "hello"})
    await repo.cancel(OWNER, rid)
    before = await repo.events(OWNER, rid, -1)
    original = repo._event

    def fail_cancel(run, payload, **kwargs):
        original(run, payload, **kwargs)
        if payload["type"] == "agent.cancelled":
            raise sqlite3.OperationalError("disk full")

    monkeypatch.setattr(repo, "_event", fail_cancel)
    with pytest.raises(PersistenceError):
        await repo.finish(rid, "cancelled")
    assert (await repo.get_run(OWNER, rid))["status"] == "cancelling"
    assert await repo.events(OWNER, rid, -1) == before
    session = await repo.get_session(OWNER, run["session_id"])
    assert session["active_run_id"] == rid and session["last_message_sequence"] == 2
    monkeypatch.setattr(repo, "_event", original)
    await repo.finish(rid, "cancelled")
    assert (await repo.get_session(OWNER, run["session_id"]))["last_message_sequence"] == 3


async def test_nullable_usage_sums_known_fields_without_turn_double_count(repo):
    run, _ = await create_run(repo)
    rid = run["id"]
    await repo.claim(rid)
    _, mid = await repo.begin_step(rid)
    unknown_input = output(tool("call-1"))
    unknown_input["usage"]["input_tokens"] = None
    await repo.record_usage(rid, mid, unknown_input["usage"])
    await repo.record_model_output(rid, mid, unknown_input, False)
    await repo.begin_tool(rid, "call-1", "echo", {"text": "hello"})
    await repo.complete_tool(rid, "call-1", "echo", result("call-1"), None, 5)
    await repo.complete_step(rid)
    _, mid = await repo.begin_step(rid)
    await repo.record_usage(rid, mid, output()["usage"])
    await repo.record_model_output(rid, mid, output(), True)
    assert (await repo.get_run(OWNER, rid))["usage"] == {
        "input_tokens": None,
        "output_tokens": 10,
        "total_tokens": 30,
    }


async def test_cancelled_open_releases_lifetime_file_lock(tmp_path, monkeypatch):
    path = tmp_path / "cancel-startup.sqlite3"
    repository = Repository(path)
    started = threading.Event()
    release = threading.Event()
    original = repository._execute

    def block_open(operation, transaction):
        result = original(operation, transaction)
        if operation.__name__ == "operation":
            started.set()
            assert release.wait(5)
        return result

    monkeypatch.setattr(repository, "_execute", block_open)
    opening = asyncio.create_task(repository.open())
    assert await asyncio.to_thread(started.wait, 5)
    opening.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await opening
    assert repository._connection is None
    assert repository._lock_file is None
    replacement = Repository(path)
    await replacement.open()
    await replacement.close()
