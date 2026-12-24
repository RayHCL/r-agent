"""Run from backend/: uv run python benchmarks/snapshot_streaming.py."""

import asyncio
import io
import json
import tempfile
import time
import zipfile
from pathlib import Path

from app.persistence import Repository
from app.skill_archive import parse_upload


def valid_skill(i):
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w", compression=zipfile.ZIP_DEFLATED) as z:
        z.writestr(
            "SKILL.md",
            f"---\nname: audit-{i}\ndescription: Test references\n---\n"
            "Read resources when needed.\n",
        )
        for n in range(15):
            z.writestr(f"references/{n}.txt", "x" * (256 * 1024))
    r = parse_upload("audit.zip", b.getvalue())
    return {
        k: r[k] for k in ("id", "name", "description", "instructions", "content", "files", "digest")
    }


async def main():
    for count in (0, 4):
        snapshot = {"skill_configs": [valid_skill(i) for i in range(count)]}
        with tempfile.TemporaryDirectory(prefix="r-agent-valid-bench-") as tmp:
            repo = Repository(Path(tmp) / "audit.sqlite3")
            await repo.open()
            session = await repo.create_session("local", "audit")
            config = {
                "model": "test",
                "protocol": "openai_chat",
                "tools": [],
                "options": {"max_output_tokens": 8192},
                "max_steps": 8,
            }
            run, _ = await repo.create_run(
                "local",
                session["id"],
                "audit-key",
                "fingerprint",
                "request",
                0,
                config,
                snapshot,
                {"role": "user", "content": [{"type": "text", "text": "hello"}]},
            )
            await repo.claim(run["id"])
            _, mid = await repo.begin_step(run["id"])
            start = time.perf_counter()
            for _ in range(100):
                await repo.append_delta(
                    run["id"], mid, {"type": "text.delta", "index": 0, "delta": "hello"}
                )
            print(
                {
                    "valid_skills": count,
                    "snapshot_MiB": round(len(json.dumps(snapshot)) / 1024 / 1024, 2),
                    "deltas": 100,
                    "seconds": round(time.perf_counter() - start, 3),
                },
                flush=True,
            )
            await repo.close()


if __name__ == "__main__":
    asyncio.run(main())
