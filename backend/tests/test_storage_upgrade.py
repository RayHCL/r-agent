"""Normalize saved event envelopes without losing history or replay cursors."""

import json
import sqlite3

import pytest
from test_persistence import create_run, output

from app.persistence import PersistenceError, Repository
from app.session_contracts import PersistentEvent


async def test_v3_upgrade_preserves_history_and_creates_a_versioned_backup(tmp_path):
    path = tmp_path / "v3.sqlite3"
    repository = Repository(path)
    await repository.open()
    run, _ = await create_run(repository)
    await repository.close()
    with sqlite3.connect(path) as db:
        db.execute("DROP TABLE run_branches")
        db.execute("DROP TABLE session_compactions")
        db.execute("PRAGMA user_version=3")
    await repository.open()
    assert (await repository.load_run(run["id"]))[0]["id"] == run["id"]
    await repository.close()
    backups = list(tmp_path.glob("v3.sqlite3.pre-v3-*.sqlite3"))
    assert len(backups) == 1
    with sqlite3.connect(backups[0]) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 3
    with sqlite3.connect(path) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 6
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


async def saved_database(path):
    repo = Repository(path)
    await repo.open()
    try:
        completed, _ = await create_run(repo)
        assert await repo.claim(completed["id"])
        _, message_id = await repo.begin_step(completed["id"])
        assert await repo.record_model_output(completed["id"], message_id, output(), True)
        queued, _ = await create_run(repo)
        records = []
        for run_id in (completed["id"], queued["id"]):
            run = await repo.get_run("local", run_id)
            records.append(
                {
                    "run": run,
                    "session": await repo.get_session("local", run["session_id"]),
                    "messages": await repo.list_messages("local", run["session_id"], 0, None, 50),
                    "events": await repo.events("local", run_id, -1),
                }
            )
    finally:
        await repo.close()
    # Recreate the previous on-disk envelope without keeping a previous API.
    with sqlite3.connect(path) as connection:
        for row in connection.execute("SELECT run_id,sequence,data FROM run_events").fetchall():
            event = json.loads(row[2]) | {"contract_version": "2"}
            connection.execute(
                "UPDATE run_events SET data=? WHERE run_id=? AND sequence=?",
                (json.dumps(event), row[0], row[1]),
            )
        connection.execute(
            "UPDATE runs SET snapshot=(SELECT data FROM run_snapshots WHERE run_id=runs.id)"
        )
        connection.execute("DROP TABLE run_snapshots")
        connection.execute("PRAGMA user_version=1")
    return records


async def test_storage_upgrade_preserves_records_and_event_cursors(tmp_path):
    path = tmp_path / "history.sqlite3"
    before = await saved_database(path)
    for _ in range(2):
        repo = Repository(path)
        await repo.open()
        try:
            for saved in before:
                run = saved["run"]
                assert await repo.get_run("local", run["id"]) == run
                assert await repo.get_session("local", run["session_id"]) == saved["session"]
                assert (
                    await repo.list_messages("local", run["session_id"], 0, None, 50)
                    == saved["messages"]
                )
                assert await repo.events("local", run["id"], -1) == saved["events"]
                assert await repo.events("local", run["id"], 0) == saved["events"][1:]
                for event in await repo.events("local", run["id"], -1):
                    PersistentEvent.model_validate(event)
                    assert "contract_version" not in event
        finally:
            await repo.close()
    with sqlite3.connect(path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 6
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []


async def test_storage_upgrade_failure_rolls_back_all_events_and_releases_lock(tmp_path):
    path = tmp_path / "history.sqlite3"
    before = await saved_database(path)
    with sqlite3.connect(path) as connection:
        connection.execute(
            "CREATE TRIGGER reject_upgrade BEFORE UPDATE OF data ON run_events "
            "WHEN NEW.sequence=1 BEGIN SELECT RAISE(ABORT, 'SECRET migration failure'); END"
        )
    repo = Repository(path)
    with pytest.raises(PersistenceError) as caught:
        await repo.open()
    assert caught.value.code == "storage_unavailable"
    assert "SECRET" not in str(caught.value)
    with sqlite3.connect(path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 1
        assert all(
            json.loads(row[0])["contract_version"] == "2"
            for row in connection.execute("SELECT data FROM run_events")
        )
        connection.execute("DROP TRIGGER reject_upgrade")
    # A failed migration releases ownership, so another Repository can retry.
    recovered = Repository(path)
    await recovered.open()
    try:
        for saved in before:
            assert await recovered.events("local", saved["run"]["id"], -1) == saved["events"]
    finally:
        await recovered.close()


async def test_v5_migration_backs_up_before_adding_private_state(tmp_path):
    path = tmp_path / "v5.sqlite3"
    repo = Repository(path)
    await repo.open()
    original, _ = await create_run(repo)
    await repo.close()
    with sqlite3.connect(path) as db:
        db.execute("DROP TABLE message_continuations")
        db.execute("PRAGMA user_version=5")
    await repo.open()
    try:
        assert (await repo.load_run(original["id"]))[0] == original
    finally:
        await repo.close()
    [backup] = tmp_path.glob("v5.sqlite3.pre-v5-*.sqlite3")
    with sqlite3.connect(backup) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 5
    with sqlite3.connect(path) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 6
        assert db.execute("SELECT count(*) FROM message_continuations").fetchone()[0] == 0
