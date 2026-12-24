"""Revisions select a new history path while retaining immutable old results."""

import hashlib
import json

from model_helpers import model_stream
from test_session_api import api, create_body, data, error, session, submit, wait_terminal


async def send(client, sid, text, **fields):
    current = data(await client.get(f"/api/sessions/{sid}"))
    run = data(
        await submit(
            client,
            sid,
            key=hashlib.sha256(text.encode()).hexdigest(),
            body=create_body(
                input={"role": "user", "content": [{"type": "text", "text": text}]},
                expected_last_message_sequence=current["last_message_sequence"],
                **fields,
            ),
        ),
        202,
    )
    terminal = await wait_terminal(client, run["id"])
    assert terminal["status"] == "completed", terminal.get("error")
    return terminal


async def test_edit_regenerate_branch_and_replay_preserve_original_history(tmp_path):
    requests = []

    def model(request):
        body = json.loads(request.content)
        requests.append(body["messages"])
        return model_stream({"content": "answer-" + body["messages"][-1]["content"]})

    async with api(tmp_path, model) as (client, app):
        sid = (await session(client))["id"]
        first = await send(client, sid, "first")
        original = (await client.get(f"/api/runs/{first['id']}/events")).text
        await send(client, sid, "second")
        edited = await send(client, sid, "edited", revision_of=first["id"])
        assert edited["revision_of"] == first["id"]
        assert [item["content"] for item in requests[-1] if item["role"] != "system"] == ["edited"]
        await send(client, sid, "followup")
        assert [item["content"] for item in requests[-1] if item["role"] != "system"] == [
            "edited",
            "answer-edited",
            "followup",
        ]
        # Regenerating an older, now inactive branch uses that branch's prefix.
        again = await send(client, sid, "again", revision_of=edited["id"])
        assert [item["content"] for item in requests[-1] if item["role"] != "system"] == ["again"]
        assert (await client.get(f"/api/runs/{first['id']}/events")).text == original
        messages = data(await client.get(f"/api/sessions/{sid}/messages"))["items"]
        assert len(messages) == 10
        assert any(item["content"] == [{"type": "text", "text": "first"}] for item in messages)
        assert await app.state.repository.revision_cutoff("local", sid, again["id"]) == 0


async def test_revision_cannot_reference_another_session_and_is_idempotent(tmp_path):
    async with api(tmp_path) as (client, _):
        sid = (await session(client))["id"]
        other = (await session(client))["id"]
        first = await send(client, sid, "first")
        error(
            await submit(client, other, body=create_body(revision_of=first["id"])),
            404,
            "run_not_found",
        )
        current = data(await client.get(f"/api/sessions/{sid}"))
        body = create_body(
            revision_of=first["id"], expected_last_message_sequence=current["last_message_sequence"]
        )
        a = data(await submit(client, sid, key="revision-key", body=body), 202)
        b = data(await submit(client, sid, key="revision-key", body=body))
        assert a["id"] == b["id"]
        await wait_terminal(client, a["id"])
        assert len(data(await client.get(f"/api/sessions/{sid}/messages"))["items"]) == 4
