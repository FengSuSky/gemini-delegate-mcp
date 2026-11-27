"""Drive server.py over real stdio the way the Gemini app launches it.

Unlike the unit tests this goes through the MCP wire protocol and starts the
server with a bare GUI-style environment, so the login-shell path for runners is
exercised as well.

Run:  .venv/bin/python tests/smoke.py
"""

import asyncio
import json
import os
import shutil
import tempfile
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


async def connect(config: Path):
    params = StdioServerParameters(
        command=str(PYTHON),
        args=[str(SERVER)],
        env={
            **GUI_ENV,
            "GDM_CONFIG": str(config),
            "GEMINI_DELEGATE_STATUS_DIR": str(config.parent / "status"),
            "STUB_SLEEP": "2",
        },
    )
    return stdio_client(params)


async def main() -> None:
    tmp_root = HERE / ".tmp"
    tmp_root.mkdir(exist_ok=True)
    root = Path(tempfile.mkdtemp(prefix="smoke-", dir=tmp_root))
    work = root / "work"
    work.mkdir()
    config = root / "config.json"
    config.write_text(
        json.dumps(
            {
                "allowed_dirs": [str(work)],
                "allowed_roles": ["coder"],
                "login_shell": True,
                "run_delegate": str(HERE / "stub_delegate.sh"),
                "state_dir": str(root / "state"),
            }
        ),
        encoding="utf-8",
    )
    try:
        async with await connect(config) as (read, write):
            async with ClientSession(read, write) as session:
                hello = await session.initialize()
                tools = (await session.list_tools()).tools
                summary = ", ".join(
                    f"{t.name} {t.annotations.model_dump(by_alias=True, exclude_none=True) if t.annotations else '(no annotations)'}"
                    for t in tools
                )
                print(f"protocol {hello.protocol_version}; server '{hello.server_info.name}'; tools: {summary}")
                assert [t.name for t in tools] == [
                    "delegate_start",
                    "delegate_check",
                    "delegate_list",
                    "delegate_cancel",
                ]
                wire = tools[0].annotations.model_dump(by_alias=True, exclude_none=True)
                assert wire == {
                    "readOnlyHint": False,
                    "destructiveHint": False,
                    "idempotentHint": False,
                    "openWorldHint": True,
                }, wire
                assert tools[1].annotations.model_dump(by_alias=True)["readOnlyHint"] is True
                assert tools[0].input_schema["required"] == ["role", "title", "brief", "cwd"]

                refused = payload(
                    await session.call_tool("delegate_start", {**START, "role": "scout", "cwd": str(work)})
                )
                assert refused["status"] == "refused", refused

                began = time.monotonic()
                started = payload(await session.call_tool("delegate_start", {**START, "cwd": str(work)}))
                elapsed = time.monotonic() - began
                print(f"delegate_start returned {started['status']} after {elapsed:.2f}s: {started['task_id']}")
                assert started["status"] == "running", started
                assert elapsed < 5, "delegate_start must answer well inside the client's ~30s cutoff"

                early = payload(
                    await session.call_tool("delegate_check", {"task_id": started["task_id"], "wait_seconds": 0})
                )
                assert early["status"] == "running", early

                began = time.monotonic()
                done = payload(
                    await session.call_tool("delegate_check", {"task_id": started["task_id"], "wait_seconds": 25})
                )
                print(f"delegate_check waited {time.monotonic() - began:.2f}s and saw status '{done['status']}'")
                assert done["status"] == "done", done
                assert done["output"]["text"] == START["brief"], done
                assert done["session_id"] == "stub-session-123", done

                marker = root / "status" / f"{started['task_id']}.done"
                deadline = time.monotonic() + 5
                while not marker.is_file() and time.monotonic() < deadline:
                    time.sleep(0.05)
                assert marker.read_text(encoding="utf-8") == "done", marker

                listed = payload(await session.call_tool("delegate_list", {}))
                assert [task["task_id"] for task in listed["tasks"]] == [started["task_id"]], listed

        # The client is free to restart the server between calls: state must survive.
        async with await connect(config) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                again = payload(await session.call_tool("delegate_check", {"task_id": started["task_id"]}))
                assert again["status"] == "done", again
                print("a fresh server process reads the same task state")
        print("smoke test passed")
    finally:
        shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    asyncio.run(main())
