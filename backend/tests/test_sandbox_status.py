import asyncio
import json

import httpx
import pytest
from opensandbox.sandbox import Sandbox
from test_persistence import OWNER, create_run
from test_sandbox_backend import Remote, context, settings
from test_sandbox_sessions import api, run_files
from test_session_api import events, session

from app.persistence import Repository
from app.sandbox_backend import OpenSandboxBackend
from app.session_contracts import PersistentEvent, SandboxStatusEvent
from app.tools import ToolFailure


def observer():
    records = []

    async def record(run_id, payload):
        SandboxStatusEvent.model_validate(payload)
        records.append((run_id, payload))

    return records, record


async def test_status_waits_for_creation_and_confirmed_deletion(tmp_path):
    remote = Remote()
    remote.create_release, remote.kill_release = asyncio.Event(), asyncio.Event()
    records, record = observer()
    backend = OpenSandboxBackend(settings(), sandbox_factory=remote.create, status_callback=record)
    ctx = context(tmp_path)
    task = asyncio.create_task(backend.execute("read_file", {"path": "note.txt"}, ctx))
    await remote.create_entered.wait()
    assert [p["status"] for _, p in records] == ["creating"]
    remote.create_release.set()
    await task
    await backend.execute("list_files", {}, ctx)
    assert [p["status"] for _, p in records] == ["creating", "running"]
    release = asyncio.create_task(backend.release_run(ctx.run_id))
    await remote.kill_entered.wait()
    assert records[-1][1]["status"] == "releasing"
    remote.kill_release.set()
    await release
    assert records[-1][1]["status"] == "released"
    assert records[-1][1]["sandbox_id"] == "sandbox_0"
    assert len({p["lease_id"] for _, p in records}) == 1
    assert [p["duration_ms"] for _, p in records] == sorted(p["duration_ms"] for _, p in records)
    assert "private-api-key" not in json.dumps(records) and str(tmp_path) not in json.dumps(records)


async def test_renewal_keeps_each_container_lifecycle_and_cleanup_failure_is_unknown(tmp_path):
    remote = Remote()
    records, record = observer()
    backend = OpenSandboxBackend(settings(), sandbox_factory=remote.create, status_callback=record)
    ctx = context(tmp_path)
    await backend.execute("list_files", {}, ctx)
    backend._runs[ctx.run_id].expires_at = 0
    await backend.execute("list_files", {}, ctx)
    assert [p["status"] for _, p in records] == [
        "creating", "running", "releasing", "released", "creating", "running"
    ]
    assert records[0][1]["lease_id"] != records[-1][1]["lease_id"]
    remote.kill_error = RuntimeError("private remote details")
    with pytest.raises(ToolFailure):
        await backend.release_run(ctx.run_id)
    assert records[-1][1]["status"] == "unknown"
    assert records[-1][1]["sandbox_id"] == "sandbox_1"
    assert "private remote details" not in json.dumps(records)
    remote.kill_error = None
    await backend.close()
    assert records[-1][1]["status"] == "released"


async def test_cancel_during_creation_records_release_without_false_running(tmp_path):
    remote = Remote()
    remote.create_release = asyncio.Event()
    records, record = observer()
    backend = OpenSandboxBackend(settings(), sandbox_factory=remote.create, status_callback=record)
    task = asyncio.create_task(backend.execute("list_files", {}, context(tmp_path)))
    await remote.create_entered.wait()
    task.cancel()
    remote.create_release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not remote.commands and remote.kills == [0]
    assert records[-1][1]["status"] == "released"
    assert records[-1][1]["sandbox_id"] == "sandbox_0"
    assert "running" not in [p["status"] for _, p in records]


async def test_rejected_creation_is_failed_and_observer_errors_never_block_cleanup(tmp_path):
    records, record = observer()

    async def create(image, **kwargs):
        kwargs["connection_config"].transport = httpx.MockTransport(
            lambda request: httpx.Response(403, text="private rejection")
        )
        return await Sandbox.create(image, **kwargs)

    backend = OpenSandboxBackend(settings(), sandbox_factory=create, status_callback=record)
    with pytest.raises(ToolFailure):
        await backend.execute("list_files", {}, context(tmp_path))
    assert records[-1][1]["status"] == "failed" and not backend._runs
    assert "private rejection" not in json.dumps(records)

    async def broken(*_):
        raise RuntimeError("storage unavailable")

    remote = Remote()
    backend = OpenSandboxBackend(settings(), sandbox_factory=remote.create, status_callback=broken)
    await backend.execute("list_files", {}, context(tmp_path))
    await backend.close()
    assert remote.kills == [0] and not backend._runs


async def test_lifecycle_persists_and_replays_without_new_container(tmp_path):
    remote = Remote()
    backend = OpenSandboxBackend(settings(), sandbox_factory=remote.create)
    async with api(tmp_path, backend) as (client, _):
        created = await session(client)
        run, replay = await run_files(client, created["id"])
        statuses = [e for e in replay if e["event"]["type"] == "sandbox.status"]
        assert [e["event"]["status"] for e in statuses] == [
            "creating", "running", "releasing", "released"
        ]
        assert all(e["step_id"] is None and e["message_id"] is None for e in statuses)
        assert statuses[-1]["sequence"] < replay[-1]["sequence"]
    restarted = OpenSandboxBackend(settings(), sandbox_factory=remote.create)
    async with api(tmp_path, restarted) as (client, _):
        assert events(await client.get(f"/api/runs/{run['id']}/events")) == replay
        assert len(remote.creates) == 1


async def test_recovery_marks_active_sandbox_unknown_and_terminal_stream_is_immutable(tmp_path):
    path = tmp_path / "restart.sqlite3"
    repo = Repository(path)
    await repo.open()
    run, _ = await create_run(repo)
    rid = run["id"]
    await repo.claim(rid)
    payload = {
        "type": "sandbox.status", "lease_id": "lease", "sandbox_id": "container",
        "status": "running", "duration_ms": 20, "error": None,
    }
    await repo.record_sandbox_status(rid, payload)
    await repo.close()
    restarted = Repository(path)
    await restarted.open()
    try:
        await restarted.recover()
        replay = await restarted.events(OWNER, rid, -1)
        for item in replay:
            PersistentEvent.model_validate(item)
        statuses = [e["event"] for e in replay if e["event"]["type"] == "sandbox.status"]
        assert [e["status"] for e in statuses] == ["running", "unknown"]
        assert statuses[-1]["sandbox_id"] == "container"
        await restarted.record_sandbox_status(rid, {**payload, "status": "released"})
        assert await restarted.events(OWNER, rid, -1) == replay
    finally:
        await restarted.close()
