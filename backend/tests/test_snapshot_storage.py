"""Large immutable snapshots stay off the streaming/status path and survive upgrades."""

import sqlite3

import pytest
from test_persistence import create_run

from app.persistence import PersistenceError, Repository


async def seed(path):
    repo = Repository(path)
    await repo.open()
    try:
        run, _ = await create_run(repo)
        loaded, snapshot = await repo.load_run(run["id"])
        events = await repo.events("local", run["id"], -1)
        messages = await repo.list_messages("local", run["session_id"], 0, None, 50)
        return loaded, snapshot, events, messages
    finally:
        await repo.close()


def downgrade(path):
    with sqlite3.connect(path) as db:
        db.execute("UPDATE runs SET snapshot=(SELECT data FROM run_snapshots WHERE run_id=runs.id)")
        db.execute("DROP TABLE run_snapshots")
        db.execute("PRAGMA user_version=2")


async def test_v2_upgrade_preserves_private_snapshots_events_and_creates_secure_backup(tmp_path):
    path = tmp_path / "old.sqlite3"
    run, snapshot, events, messages = await seed(path)
    downgrade(path)
    for _ in range(2):
        repo = Repository(path)
        await repo.open()
        try:
            assert await repo.load_run(run["id"]) == (run, snapshot)
            assert await repo.events("local", run["id"], -1) == events
            assert await repo.list_messages("local", run["session_id"], 0, None, 50) == messages
            assert repo._db.execute("SELECT snapshot FROM runs").fetchone()[0] == "{}"
            assert repo._db.execute("PRAGMA foreign_key_check").fetchall() == []
        finally:
            await repo.close()
    backups = list(tmp_path.glob("*.pre-v2-*.sqlite3"))
    assert len(backups) == 1
    assert backups[0].stat().st_mode & 0o777 == 0o600
    with sqlite3.connect(backups[0]) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 2
        assert db.execute("SELECT snapshot FROM runs").fetchone()[0] != "{}"
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


async def test_snapshot_upgrade_rolls_back_and_can_retry(tmp_path):
    path = tmp_path / "old.sqlite3"
    run, snapshot, *_ = await seed(path)
    downgrade(path)
    with sqlite3.connect(path) as db:
        db.execute(
            "CREATE TRIGGER reject_move BEFORE UPDATE OF snapshot ON runs "
            "BEGIN SELECT RAISE(ABORT,'fail'); END"
        )
    failed = Repository(path)
    with pytest.raises(PersistenceError):
        await failed.open()
    with sqlite3.connect(path) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 2
        assert db.execute("SELECT snapshot FROM runs").fetchone()[0] != "{}"
        assert (
            db.execute("SELECT 1 FROM sqlite_master WHERE name='run_snapshots'").fetchone() is None
        )
        db.execute("DROP TRIGGER reject_move")
    repo = Repository(path)
    await repo.open()
    try:
        assert await repo.load_run(run["id"]) == (run, snapshot)
    finally:
        await repo.close()


async def test_delta_status_cancel_and_replay_never_read_snapshot(tmp_path):
    repo = Repository(tmp_path / "perf.sqlite3")
    await repo.open()
    try:
        run, _ = await create_run(repo)
        # A large persisted snapshot makes accidental reads expensive. The SQL
        # authorizer asserts the boundary without flaky wall-clock CI thresholds.
        import json

        snapshot = {"skill_configs": [{"resources": "x" * (4 * 1024 * 1024)}]}
        repo._db.execute(
            "UPDATE run_snapshots SET data=? WHERE run_id=?", (json.dumps(snapshot), run["id"])
        )

        def authorize(action, table, column, *_):
            if action == sqlite3.SQLITE_READ and (
                table == "run_snapshots" or (table == "runs" and column == "snapshot")
            ):
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        repo._db.set_authorizer(authorize)
        assert await repo.claim(run["id"])
        _, mid = await repo.begin_step(run["id"])
        for _ in range(100):
            assert await repo.append_delta(
                run["id"], mid, {"type": "text.delta", "index": 0, "delta": "hello"}
            )
        assert (await repo.get_run("local", run["id"]))["status"] == "running"
        assert len((await repo.list_runs("local", run["session_id"], None, 50))["items"]) == 1
        before = await repo.events("local", run["id"], -1)
        assert sum(e["event"]["type"] == "text.delta" for e in before) == 100
        await repo.cancel("local", run["id"])
        await repo.finish(run["id"], "cancelled")
        events = await repo.events("local", run["id"], -1)
        assert [e["sequence"] for e in events] == list(range(len(events)))
        assert events[-1]["event"]["type"] == "agent.cancelled"
        repo._db.set_authorizer(None)
        assert (await repo.load_run(run["id"]))[1] == snapshot
    finally:
        repo._db.set_authorizer(None)
        await repo.close()
