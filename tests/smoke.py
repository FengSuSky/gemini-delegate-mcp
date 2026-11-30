"""Drive server.py over real stdio the way the Gemini app launches it.

Unlike the unit tests this goes through the MCP wire protocol and starts the
server with a bare GUI-style environment, so the login-shell path for runners is
exercised as well. Nothing here spends real quota: the delegate is the stub.

Run:  .venv/bin/python tests/smoke.py
"""

import asyncio
import json
import os
import shutil
import tempfile
import uuid
from pathlib import Path
import time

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

# What a GUI app hands a child process: no PATH from the shell profile, no proxy.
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


def connect(config: Path, sleep: int, outcome: str = ""):
    """A server process the way the Gemini app starts one; the stub's knobs travel in its environment."""
    env = {**GUI_ENV, "GDM_CONFIG": str(config), "GDM_STATUS_DIR": str(config.parent / "status"), "STUB_SLEEP": str(sleep)}
    if outcome:
        env["STUB_OUTCOME"] = outcome
    return stdio_client(StdioServerParameters(command=str(PYTHON), args=[str(SERVER)], env=env))


def load_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def stub_args(state: Path, task_id: str):
    text = (state / task_id / "stub-args.txt").read_text(encoding="utf-8")
    return dict(line.split("=", 1) for line in text.splitlines())


def usage_rows(state: Path, task_id: str):
    lines = (state / "usage.jsonl").read_text(encoding="utf-8").splitlines()
    return [row for row in map(json.loads, lines) if row.get("task_id") == task_id]


async def running_with_progress(session, task_id):
    """delegate_check without waiting until the running task shows its event stream."""
    for _ in range(50):
        view = payload(await session.call_tool("delegate_check", {"task_id": task_id, "wait_seconds": 0}))
        assert view["status"] == "running", f"the task finished before it showed any progress: {view}"
        if "progress" in view:
            return view
        await asyncio.sleep(0.1)
    raise AssertionError("the running task never reported progress")


async def settled(path: Path):
    """A file the runner writes a heartbeat after the status it reports has changed."""
    for _ in range(50):
        if path.is_file():
            return
        await asyncio.sleep(0.1)
    raise AssertionError(f"{path} was never written")


async def main() -> None:
    tmp_root = HERE / ".tmp"
    tmp_root.mkdir(exist_ok=True)
    root = Path(tempfile.mkdtemp(prefix="smoke-", dir=tmp_root))
    work = root / "work"
    work.mkdir()
    config = root / "config.json"
    state, status = root / "state", root / "status"
    config.write_text(
        json.dumps(
            {
                "allowed_dirs": [str(work)],
                "allowed_roles": ["coder"],
                "login_shell": True,
                "run_delegate": str(HERE / "stub_delegate.sh"),
                "state_dir": str(state),
            }
        ),
        encoding="utf-8",
    )
    first_task = None
    try:
        async with connect(config, sleep=3, outcome="done") as (read_stream, write_stream):
            async with ClientSession(read_stream, write_stream) as session:
                hello = await session.initialize()
                tools = (await session.list_tools()).tools
                summary = ", ".join(
                    f"{t.name} {t.annotations.model_dump(by_alias=True, exclude_none=True) if t.annotations else '(no annotations)'}"
                    for t in tools
                )
                print(f"protocol {hello.protocol_version}; server '{hello.server_info.name}'; tools: {summary}")
                assert [t.name for t in tools] == ["delegate_start", "delegate_check", "delegate_list", "delegate_cancel"]
                wire = [t.annotations.model_dump(by_alias=True, exclude_none=True) for t in tools]
                assert wire[0] == {
                    "readOnlyHint": False,
                    "destructiveHint": False,
                    "idempotentHint": False,
                    "openWorldHint": True,
                }, wire[0]
                assert wire[3] == {
                    "readOnlyHint": False,
                    "destructiveHint": True,
                    "idempotentHint": True,
                    "openWorldHint": False,
                }, wire[3]
                assert tools[1].annotations.model_dump(by_alias=True)["readOnlyHint"] is True
                start_schema = tools[0].input_schema
                assert start_schema["required"] == ["role", "title", "brief", "cwd"]
                assert (start_schema["properties"]["no_skills"]["default"], start_schema["properties"]["strict_mcp"]["default"]) == (
                    False,
                    False,
                )
                assert tools[1].input_schema["properties"]["wait_seconds"]["default"] == 15

                refused = payload(
                    await session.call_tool("delegate_start", {**START, "role": "scout", "cwd": str(work)})
                )
                assert refused["status"] == "refused", refused

                began = time.monotonic()
                started = payload(
                    await session.call_tool(
                        "delegate_start", {**START, "cwd": str(work), "no_skills": True, "strict_mcp": True}
                    )
                )
                elapsed = time.monotonic() - began
                print(f"delegate_start returned {started['status']} after {elapsed:.2f}s: {started['task_id']}")
                assert started["status"] == "running", started
                assert elapsed < 5, "delegate_start must answer well inside the client's ~30s cutoff"
                session_id = started["session_id"]
                assert str(uuid.UUID(session_id)) == session_id, started
                first_task = started["task_id"]

                live = await running_with_progress(session, first_task)
                print(f"while running: {live['progress']['tool_calls']} tool calls, last: {live['progress']['recent'][-1]}")
                assert live["progress"]["tool_calls"] == 2, live
                assert live["progress"]["recent"][-1] == {"type": "tool_use", "name": "Edit", "target": "server.py"}, live

                began = time.monotonic()
                done = payload(await session.call_tool("delegate_check", {"task_id": first_task, "wait_seconds": 20}))
                print(
                    f"delegate_check waited {time.monotonic() - began:.2f}s and saw status '{done['status']}' "
                    f"with outcome '{done.get('outcome')}'"
                )
                assert done["status"] == "done", done
                assert done["outcome"] == "done", done
                assert done["output"]["text"] == START["brief"] + "\n\nSTATUS: done", done
                assert done["session_id"] == session_id, done
                assert "progress" not in done

                args = stub_args(state, first_task)
                assert (args["session_id"], args["no_skills"], args["strict_mcp"]) == (session_id, "1", "1"), args
                await settled(status / f"{first_task}.done")
                await settled(state / "usage.jsonl")
                marker = load_json(status / f"{first_task}.done")
                assert (marker["task_id"], marker["status"]) == (first_task, "done"), marker
                rows = usage_rows(state, first_task)
                assert [(row["status"], row["outcome"], row["cost_bucket"]) for row in rows] == [("done", "done", "virtual")], rows
                print("the finished task left its .done marker and its usage line")

                listed = payload(await session.call_tool("delegate_list", {}))
                assert [task["task_id"] for task in listed["tasks"]] == [first_task], listed

                resumed = payload(
                    await session.call_tool("delegate_start", {**START, "cwd": str(work), "resume_task": first_task})
                )
                assert resumed["session_id"] == session_id, resumed
                follow = payload(await session.call_tool("delegate_check", {"task_id": resumed["task_id"], "wait_seconds": 20}))
                assert follow["status"] == "done", follow
                args = stub_args(state, resumed["task_id"])
                assert (args["resume"], args["session_id"]) == (session_id, ""), args
                print("resume_task handed the earlier session to --resume")

        # A later call may well arrive at a fresh server process; cancelling must work from there too.
        async with connect(config, sleep=30) as (read_stream, write_stream):
            async with ClientSession(read_stream, write_stream) as session:
                await session.initialize()
                started = payload(await session.call_tool("delegate_start", {**START, "cwd": str(work)}))
                assert "progress" in await running_with_progress(session, started["task_id"])
                cancelled = payload(await session.call_tool("delegate_cancel", {"task_id": started["task_id"]}))
                print(f"delegate_cancel -> {cancelled}")
                assert (
                    cancelled["task_id"],
                    cancelled["status"],
                    cancelled["outcome"],
                    cancelled["cancelled"],
                ) == (started["task_id"], "cancelled", "cancelled", True), cancelled
                again = payload(await session.call_tool("delegate_cancel", {"task_id": started["task_id"]}))
                assert (
                    again["task_id"],
                    again["status"],
                    again["outcome"],
                    again["cancelled"],
                ) == (started["task_id"], "cancelled", "already_terminal", False), again
                view = payload(await session.call_tool("delegate_check", {"task_id": started["task_id"], "wait_seconds": 0}))
                assert view["status"] == "cancelled", view
                assert load_json(status / f"{started['task_id']}.done")["status"] == "cancelled"
                rows = usage_rows(state, started["task_id"])
                assert [(row["status"], row["outcome"]) for row in rows] == [("cancelled", "cancelled")], rows

        # The client is free to restart the server between calls: state must survive.
        async with connect(config, sleep=1) as (read_stream, write_stream):
            async with ClientSession(read_stream, write_stream) as session:
                await session.initialize()
                again = payload(await session.call_tool("delegate_check", {"task_id": first_task}))
                assert again["status"] == "done", again
                print("a fresh server process reads the same task state")
        print("smoke test passed")
    finally:
        shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    asyncio.run(main())
