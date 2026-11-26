"""One real delegation through the MCP server, for this Mac only.

Uses the real config.json, so the real allowlist and command prefixes apply;
only the task state is moved to a scratch directory and no agent session is
kept. It spends real quota through whatever the 'coder' role maps to on this
machine. The server is launched the way the Gemini app launches it.

Run:  .venv/bin/python tests/e2e_real.py <directory open for delegation> [<directory that must be refused>]

The built-in brief is only a template: steps 5-6 are placeholder test commands, so
replace them with the ones your target repo's test_cmd allows, or pass your own
brief with --brief. It only reads and changes nothing.
"""

import argparse
import asyncio
import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
SERVER = ROOT / "server.py"
PYTHON = ROOT / ".venv" / "bin" / "python"
MAX_MINUTES = 20

BRIEF = """## Goal
对当前仓库做一次只读体检，证明你在这里能正常工作。不要修改、创建或删除任何文件，不要 git commit。

## Acceptance
在当前目录依次运行下面 6 条命令，记下每条的关键输出：
1. `hostname`
2. `git status --short`
3. `git log --oneline -3`
4. `ls`
5. `<你的 Python 测试命令>`
6. `<你的 Node 测试命令>`

## Scope
只允许运行上面 6 条命令。禁止：修改 / 新建 / 删除文件、git commit、运行任何其他命令。

## Background
这是一个新建的 git worktree。第 5、6 条命令替换成目标仓库真实使用的测试命令。

## Report back
6 行以内：每条命令一行，写明是否成功和关键数字（测试通过数等）。
"""


def payload(result):
    assert not result.is_error, result
    return result.structured_content


async def main(workdir: Path, refused_dir: Path | None, brief: str, title: str) -> int:
    tmp_root = HERE / ".tmp"
    tmp_root.mkdir(exist_ok=True)
    scratch = Path(tempfile.mkdtemp(prefix="e2e-", dir=tmp_root))
    real = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
    real.update(state_dir=str(scratch / "state"), keep_session=False)
    config = scratch / "config.json"
    config.write_text(json.dumps(real, ensure_ascii=False), encoding="utf-8")
    env = {
        "HOME": os.environ["HOME"],
        "USER": os.environ.get("USER", ""),
        "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
        "SHELL": "/bin/zsh",
        "GDM_CONFIG": str(config),
    }
    params = StdioServerParameters(command=str(PYTHON), args=[str(SERVER)], env=env)
    began = time.monotonic()
    try:
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                request = {"role": "coder", "title": title, "brief": brief}
                if refused_dir is not None:
                    outcome = payload(await session.call_tool("delegate_start", {**request, "cwd": str(refused_dir)}))
                    print(f"{refused_dir}: {outcome['status']} -> {outcome.get('reason', '')}")
                    if outcome["status"] != "refused":
                        return 1
                started = payload(await session.call_tool("delegate_start", {**request, "cwd": str(workdir)}))
                if started["status"] != "running":
                    print("not started:", json.dumps(started, ensure_ascii=False, indent=2))
                    return 1
                print(f"started {started['task_id']} -> {started['target']}")
                while time.monotonic() - began < MAX_MINUTES * 60:
                    view = payload(
                        await session.call_tool("delegate_check", {"task_id": started["task_id"], "wait_seconds": 25})
                    )
                    if view["status"] != "running":
                        break
                    print(f"  still running after {time.monotonic() - began:.0f}s")
                print(json.dumps({key: value for key, value in view.items() if key != "next"}, ensure_ascii=False, indent=2))
                print(f"finished after {time.monotonic() - began:.0f}s")
                return 0 if view["status"] == "done" and not view.get("is_error") else 1
    finally:
        if (scratch / "state").is_dir():
            print("task files kept for inspection:", scratch / "state")
        config.unlink(missing_ok=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("workdir", type=Path, help="directory open for delegation")
    parser.add_argument("refused_dir", type=Path, nargs="?", help="a directory that must be refused")
    parser.add_argument("--brief", type=Path, help="Markdown file to send instead of the built-in brief")
    opts = parser.parse_args()
    workdir = opts.workdir.resolve()
    if not workdir.is_dir() or not workdir.is_relative_to(Path.home()):
        sys.exit(__doc__)
    brief = opts.brief.read_text(encoding="utf-8") if opts.brief else BRIEF
    title = "自定义任务" if opts.brief else "链路验证：只读体检"
    refused_dir = opts.refused_dir.resolve() if opts.refused_dir else None
    sys.exit(asyncio.run(main(workdir, refused_dir, brief, title)))
