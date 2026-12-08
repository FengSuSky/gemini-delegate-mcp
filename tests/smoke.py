"""Drive server.py over real stdio the way the Gemini app launches it.

Exercises local_exec + delegate_start/check/list/cancel through the real MCP
wire protocol with a bare GUI-style environment.

Run:  .venv/bin/python tests/smoke.py
"""

import asyncio
import json
import os
import shutil
import tempfile
import time
import uuid
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
SERVER = ROOT / "server.py"
PYTHON = ROOT / ".venv" / "bin" / "python"

START = {
    "role": "coder",
    "title": "smoke test",
    "brief": "## Goal\nprove the round trip\n\n## Acceptance\nnothing to run",
}

GUI_ENV = {
    "HOME": os.environ["HOME"],
    "USER": os.environ.get("USER", ""),
    "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
    "SHELL": "/bin/zsh",
}


def payload(result):
    assert not result.is_error, result
    assert result.structured_content is not None, "no structured content"
    assert json.loads(result.content[0].text) == result.structured_content, "text and structured content differ"
    return result.structured_content


def connect(config: Path, state: Path, sleep: int, outcome: str = ""):
    env = {
        **GUI_ENV,
        "GDM_CONFIG": str(config),
        "STUB_RECORD_DIR": str(state),
        "STUB_SLEEP": str(sleep),
    }
    if outcome:
        env["STUB_OUTCOME"] = outcome
    return stdio_client(StdioServerParameters(command=str(PYTHON), args=[str(SERVER)], env=env))


def stub_args(state: Path, session: str):
    text = (state / f"{session}.args").read_text(encoding="utf-8")
    return dict(line.split("=", 1) for line in text.splitlines())


async def running_with_progress(session, task_id):
    for _ in range(50):
        view = payload(await session.call_tool("delegate_check", {"task_id": task_id, "wait_seconds": 0}))
        assert view["status"] == "running", f"task finished before showing progress: {view}"
        if "progress" in view:
            return view
        await asyncio.sleep(0.1)
    raise AssertionError("the running task never reported progress")


async def main() -> None:
    tmp_root = HERE / ".tmp"
    tmp_root.mkdir(exist_ok=True)
    root = Path(tempfile.mkdtemp(prefix="smoke-", dir=tmp_root))
    work = root / "work"
    work.mkdir()
    config = root / "config.json"
    state = root / "state"
    config.write_text(
        json.dumps(
            {
                "allowed_dirs": [str(work)],
                "allowed_roles": ["coder"],
                "login_shell": True,
                "claude_bin": str(HERE / "stub_claude.sh"),
                "model": "stub",
                "state_dir": str(state),
            }
        ),
        encoding="utf-8",
    )
    first_task = None
    try:
        async with connect(config, state, sleep=3, outcome="done") as (read_stream, write_stream):
            async with ClientSession(read_stream, write_stream) as session:
                hello = await session.initialize()
                tools = (await session.list_tools()).tools
                print(f"protocol {hello.protocol_version}; server '{hello.server_info.name}'; tools: {[t.name for t in tools]}")
                assert [t.name for t in tools] == [
                    "local_exec",
                    "delegate_start",
                    "delegate_check",
                    "delegate_list",
                    "delegate_cancel",
                ]

                # 1. Verify fast sync local_exec works under bare GUI env via login shell
                fast = payload(await session.call_tool("local_exec", {"command": "echo fast-ok", "cwd": str(work)}))
                assert fast["status"] == "ok" and fast["stdout"].strip() == "fast-ok", fast
                print(f"local_exec ok in {fast['elapsed_ms']}ms")

                # 2. Verify guardrails
                refused = payload(await session.call_tool("delegate_start", {**START, "role": "scout", "cwd": str(work)}))
                assert refused["status"] == "refused", refused

                # 3. Start + live progress + completion + resume
                began = time.monotonic()
                started = payload(await session.call_tool("delegate_start", {**START, "cwd": str(work)}))
                elapsed = time.monotonic() - began
                print(f"delegate_start returned {started['status']} after {elapsed:.2f}s: {started['task_id']}")
                assert started["status"] == "running" and elapsed < 5, started
                session_id = started["session_id"]
                assert str(uuid.UUID(session_id)) == session_id, started
                first_task = started["task_id"]

                live = await running_with_progress(session, first_task)
                assert live["progress"]["tool_calls"] == 2, live
                assert live["progress"]["recent"][-1] == "Edit: server.py", live

                done = payload(await session.call_tool("delegate_check", {"task_id": first_task, "wait_seconds": 20}))
                assert done["status"] == "done" and done["outcome"] == "done", done
                assert done["session_id"] == session_id, done

                listed = payload(await session.call_tool("delegate_list", {}))
                assert [task["task_id"] for task in listed["tasks"]] == [first_task], listed

                resumed = payload(
                    await session.call_tool("delegate_start", {**START, "cwd": str(work), "resume_task": first_task})
                )
                assert resumed["session_id"] == session_id, resumed
                follow = payload(await session.call_tool("delegate_check", {"task_id": resumed["task_id"], "wait_seconds": 20}))
                assert follow["status"] == "done", follow
                assert stub_args(state, session_id)["resume"] == session_id

        # 4. Cancel from a fresh server process
        async with connect(config, state, sleep=30) as (read_stream, write_stream):
            async with ClientSession(read_stream, write_stream) as session:
                await session.initialize()
                started = payload(await session.call_tool("delegate_start", {**START, "cwd": str(work)}))
                await running_with_progress(session, started["task_id"])
                cancelled = payload(await session.call_tool("delegate_cancel", {"task_id": started["task_id"]}))
                assert cancelled["status"] == "cancelled" and cancelled["cancelled"] is True, cancelled
                again = payload(await session.call_tool("delegate_cancel", {"task_id": started["task_id"]}))
                assert again["outcome"] == "already_terminal" and again["cancelled"] is False, again

        # 5. State survives server restart
        async with connect(config, state, sleep=1) as (read_stream, write_stream):
            async with ClientSession(read_stream, write_stream) as session:
                await session.initialize()
                again = payload(await session.call_tool("delegate_check", {"task_id": first_task}))
                assert again["status"] == "done", again
        print("smoke test passed")
    finally:
        shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    asyncio.run(main())
