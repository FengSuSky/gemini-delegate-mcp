#!/usr/bin/env python3
"""Expose the local multi-agent delegation script (run_delegate.sh) to the Gemini
desktop app as four MCP tools.

The Gemini client cuts a single tool call off at roughly 30 seconds, so a
delegation is split the way any long job is: ``delegate_start`` hands the work to
a detached runner and returns at once, ``delegate_check`` polls for it, and
``delegate_cancel`` stops it.

    MCP server (stdio):  python server.py
    Run one task:        python server.py --run <task_dir>
    Validate config:     python server.py --check-config

State lives on disk only, so a check still works when the client has restarted
the server process in between. A finished task also leaves
``$GDM_STATUS_DIR/<task_id>.done`` (default ``/tmp/gemini-delegate-status``) for
anything that would rather poll a file than call a tool, and one line in
``<state_dir>/usage.jsonl`` saying how long it ran and what it cost.
"""

from __future__ import annotations

import argparse
from contextlib import contextmanager
import fcntl
import json
import math
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
import traceback
import uuid
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations
from pydantic import Field

BASE_DIR = Path(__file__).resolve().parent
TASK_ID_RE = re.compile(r"^\d{8}T\d{6}Z-[0-9a-f]{8}$")
SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_.\-]{1,200}$")
# The verdict the delegation protocol asks the agent to end with; models add bold, a bullet or a full stop.
STATUS_LINE_RE = re.compile(r"^\s*(?:[-*>]\s*)?\**\s*STATUS\s*\**\s*[:：]\s*\**\s*(done|partial|blocked)\b", re.I)
RESUMABLE_STATUSES = ("done", "timeout", "failed")
KILL_GRACE_SECONDS = 5
STARTUP_GRACE_SECONDS = 5
# A runner kills its own task at the deadline, so a task still marked running this
# long after it means the runner itself died.
LOST_AFTER_SECONDS = 120
# The Gemini client drops a tool call at about 25s, so a wait near that mark only loses the call.
MAX_WAIT_SECONDS = 20
DEFAULT_WAIT_SECONDS = 15
RECENT_PROGRESS = 10
USAGE_FILE = "usage.jsonl"
SANDBOX_HINT = " (in the Gemini app, turn on 'Allow full file access' for this MCP server)"
# Terminal completions are mirrored under /tmp so a read-only main session can
# see them without polling this server or mounting the task directory.
STATUS_DIR_ENV = "GDM_STATUS_DIR"
STATUS_DIR_FALLBACK_ENV = "GEMINI_DELEGATE_STATUS_DIR"
DEFAULT_STATUS_DIR = "/tmp/gemini-delegate-status"
TERMINAL_STATUSES = ("done", "failed", "cancelled", "lost", "timeout")
DELEGATE_KIT_URL = "https://github.com/FengSuSky/multi-agent-delegation-kit"
# Flags this server passes to run_delegate.sh; --check-config refuses a script that lacks any of them.
DELEGATE_FLAGS = ("--resolve-only", "--fallback", "--timeout", "--session-id", "--resume", "--no-skills", "--strict-mcp")
DELEGATE_KIT_GUIDE = (
    f"gemini-delegate-mcp runs the multi-agent-delegation-kit script {DELEGATE_KIT_URL}; "
    "install or update it with ./install.sh and point run_delegate in config.json at the installed "
    "~/.agents/skills/multi-agent-delegation/scripts/run_delegate.sh"
)

DEFAULTS: dict[str, Any] = {
    "allowed_dirs": [],
    "allowed_roles": ["coder"],
    "max_concurrent": 2,
    "min_timeout_seconds": 30,
    "default_timeout_seconds": 900,
    "max_timeout_seconds": 3600,
    "max_brief_chars": 20000,
    # Command prefixes the delegated Claude Code may run unattended; each becomes a
    # Bash(<prefix>:*) rule. Empty leaves it to run_delegate.sh's layered config,
    # whose default (python3) cannot run tests in a Node/Go/uv repo.
    "test_cmd": "",
    # run_delegate.sh falls back to the "fast" role (AGY quota) when a channel
    # fails; keep that opt-in so a delegation never drifts to another quota pool.
    "allow_fallback": False,
    "keep_session": True,
    "retention_days": 14,
    "shell": "/bin/zsh",
    # A login shell supplies the PATH, proxy and endpoint variables the CLIs need;
    # the Gemini app spawns MCP servers with a bare GUI environment.
    "login_shell": True,
    "run_delegate": "~/.agents/skills/multi-agent-delegation/scripts/run_delegate.sh",
    # AGY refuses to work outside $HOME, so tasks never go to /tmp.
    "state_dir": "~/work/gemini-delegate-mcp/tasks",
}


class Refused(Exception):
    """A request the guardrails reject; the message is meant for the caller."""


def log(message: str) -> None:
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    sys.stderr.write(f"[gemini-delegate {stamp}] {message}\n")
    sys.stderr.flush()


def squeeze(text: Any, limit: int) -> str:
    return " ".join(str(text).split())[:limit]


# --------------------------------------------------------------------------- config


def config_path() -> Path:
    return Path(os.environ.get("GDM_CONFIG") or BASE_DIR / "config.json").expanduser()


def load_config() -> dict[str, Any]:
    cfg = dict(DEFAULTS)
    path = config_path()
    if path.exists():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except ValueError as exc:
            raise Refused(f"{path} is not valid JSON: {exc}") from None
        unknown = sorted(set(raw) - set(DEFAULTS))
        if unknown:
            raise Refused(f"{path}: unknown settings {unknown}")
        cfg.update(raw)
    for key in ("allowed_dirs", "allowed_roles"):
        if not isinstance(cfg[key], list) or not all(isinstance(item, str) for item in cfg[key]):
            raise Refused(f"{path}: {key} must be a list of strings")
    if not isinstance(cfg["test_cmd"], str) or "\n" in cfg["test_cmd"]:
        raise Refused(f"{path}: test_cmd must be a single line of comma-separated command prefixes")
    cfg["run_delegate"] = Path(cfg["run_delegate"]).expanduser()
    cfg["state_dir"] = Path(cfg["state_dir"]).expanduser()
    cfg["allowed_dirs"] = [Path(p).expanduser() for p in cfg["allowed_dirs"]]
    if not cfg["run_delegate"].is_file():
        raise Refused(
            f"run_delegate not found: {cfg['run_delegate']}. {DELEGATE_KIT_GUIDE}"
        )
    if not Path(cfg["shell"]).is_file():
        raise Refused(f"shell not found: {cfg['shell']} (edit config.json)")
    return cfg


# --------------------------------------------------------------------------- task store


def is_under(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


def pid_alive(pid: int | None) -> bool:
    if not pid:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


_spawned: list[subprocess.Popen] = []
# Reentrant: start_task holds it across running_tasks(), which collects exited runners.
_spawned_lock = threading.RLock()


def reap() -> None:
    """Collect exited runners so they do not linger as zombies and look alive."""
    with _spawned_lock:
        for proc in _spawned:
            proc.poll()
        _spawned[:] = [proc for proc in _spawned if proc.returncode is None]


def task_path(cfg: dict[str, Any], task_id: str) -> Path:
    if not TASK_ID_RE.match(task_id):
        raise Refused(f"'{task_id}' is not a task id (expected the form returned by delegate_start).")
    path = cfg["state_dir"] / task_id
    if not (path / "meta.json").is_file():
        raise Refused(f"unknown task '{task_id}'; call delegate_list to see the tasks on this Mac.")
    return path


@contextmanager
def meta_lock(path: Path):
    lock_path = path / ".meta.lock"
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def read_meta(path: Path) -> dict[str, Any]:
    return json.loads((path / "meta.json").read_text(encoding="utf-8"))


def write_meta(path: Path, meta: dict[str, Any]) -> None:
    tmp = path / f"meta.json.{os.getpid()}.{threading.get_ident()}.tmp"
    tmp.write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path / "meta.json")


def update_meta(path: Path, only_if_status: str | None = None, **fields: Any) -> dict[str, Any]:
    """Change the given fields atomically under an advisory file lock."""
    with meta_lock(path):
        meta = read_meta(path)
        if only_if_status is not None and meta.get("status") != only_if_status:
            return meta
        meta.update(fields)
        write_meta(path, meta)
        return meta


# ------------------------------------------------------------------ completion markers


def status_dir() -> Path:
    """GDM_STATUS_DIR wins; the older GEMINI_DELEGATE_STATUS_DIR still works as a fallback."""
    configured = os.environ.get(STATUS_DIR_ENV) or os.environ.get(STATUS_DIR_FALLBACK_ENV) or DEFAULT_STATUS_DIR
    return Path(configured).expanduser()


def write_done_marker(task_id: str, status: str) -> None:
    """Best-effort atomic marker; /tmp I/O errors must never affect the task."""
    if status not in TERMINAL_STATUSES:
        return
    directory = status_dir()
    tmp = directory / f".{task_id}.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        tmp.write_text(
            json.dumps(
                {
                    "task_id": task_id,
                    "status": status,
                    "finished_at": iso(time.time()),
                },
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )
        os.chmod(tmp, 0o600)
        os.replace(tmp, directory / f"{task_id}.done")
    except OSError as exc:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        log(f"completion marker for {task_id} not written: {exc}")


def remove_done_marker(task_id: str) -> None:
    """Best-effort removal, used when a task directory is pruned."""
    try:
        (status_dir() / f"{task_id}.done").unlink(missing_ok=True)
    except OSError as exc:
        log(f"completion marker for {task_id} not removed: {exc}")


def iso(stamp: float) -> str:
    return datetime.fromtimestamp(stamp, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def task_dirs(cfg: dict[str, Any]) -> list[tuple[Path, dict[str, Any]]]:
    root = cfg["state_dir"]
    if not root.is_dir():
        return []
    found = []
    # Task ids start with their UTC start time, so name order is age order.
    for path in sorted(root.iterdir(), reverse=True):
        if not (TASK_ID_RE.match(path.name) and path.is_dir() and not path.is_symlink()):
            continue
        if not (path / "meta.json").is_file():
            continue
        try:
            found.append((path, read_meta(path)))
        except (OSError, ValueError):
            continue
    return found


def mark_done(task_id: str, meta: dict[str, Any]) -> None:
    """Leave <task_id>.done for anything that polls a file rather than calling a tool.
    Best-effort by design: a bookkeeping failure must never keep a task from finishing."""
    write_done_marker(task_id, meta.get("status"))


def forget_done(task_id: str) -> None:
    remove_done_marker(task_id)


def refresh(path: Path, meta: dict[str, Any]) -> dict[str, Any]:
    """Reconcile a task still marked running with what its runner is doing."""
    if meta.get("status") != "running":
        return meta
    reap()
    now = time.time()
    started_at = meta.get("started_at") or 0
    if meta.get("pid") is None and (now - started_at) < STARTUP_GRACE_SECONDS:
        return meta
    deadline = started_at + meta.get("timeout_seconds", 0) + LOST_AFTER_SECONDS
    if now < deadline and pid_alive(meta.get("pid")):
        return meta
    lost = finish(path, "lost", error="the runner stopped without reporting; the task outcome is unknown")
    return lost or read_meta(path)


def running_tasks(cfg: dict[str, Any]) -> list[dict[str, Any]]:
    return [meta for path, meta in task_dirs(cfg) if refresh(path, meta).get("status") == "running"]


def prune(cfg: dict[str, Any]) -> None:
    cutoff = time.time() - cfg["retention_days"] * 86400
    for path, meta in task_dirs(cfg):
        if meta.get("status") != "running" and (meta.get("created_at") or 0) < cutoff:
            shutil.rmtree(path, ignore_errors=True)
            remove_done_marker(path.name)


# --------------------------------------------------------------------------- results


def log_tail(path: Path, limit: int = 2000) -> str:
    log_path = path / "runner.log"
    if not log_path.is_file():
        return ""
    with open(log_path, "rb") as handle:
        handle.seek(0, os.SEEK_END)
        handle.seek(max(0, handle.tell() - limit * 4))
        return handle.read().decode("utf-8", errors="replace")[-limit:]


def _tool_summary(name: str, tool_input: Any) -> str:
    if not isinstance(tool_input, dict):
        return name
    detail = (
        tool_input.get("description")
        or tool_input.get("command")
        or tool_input.get("file_path")
        or tool_input.get("path")
        or tool_input.get("pattern")
        or ""
    )
    if isinstance(detail, str) and detail.strip():
        snippet = " ".join(detail.split())[:120]
        return f"{name}: {snippet}"
    return name


def parse_event_progress(path: Path, max_bytes: int = 524288) -> dict[str, Any] | None:
    """Extract live progress from out.json.events.jsonl written during execution."""
    events_path = path / "out.json.events.jsonl"
    if not events_path.is_file():
        return None
    try:
        with open(events_path, "rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            start = max(0, size - max_bytes)
            handle.seek(start)
            raw = handle.read().decode("utf-8", errors="replace")
    except OSError:
        return None
    lines = raw.splitlines()
    if start > 0 and lines:
        lines = lines[1:]  # drop potentially truncated first line
    tool_calls = 0
    recent: deque[dict[str, str]] = deque(maxlen=RECENT_PROGRESS)
    recent_tools: list[str] = []
    denials = 0
    last_message = ""
    for line in lines:
        line = line.strip()
        if not line or '"thinking_tokens"' in line:
            continue
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if not isinstance(ev, dict):
            continue
        ev_type = ev.get("type")
        if ev_type == "system" and ev.get("subtype") == "permission_denied":
            denials += 1
        elif ev_type == "assistant":
            msg = ev.get("message")
            content = msg.get("content") if isinstance(msg, dict) else None
            if isinstance(content, list):
                for item in content:
                    if not isinstance(item, dict):
                        continue
                    if item.get("type") == "tool_use":
                        tool_calls += 1
                        name = str(item.get("name") or "?")
                        tool_input = item.get("input") if isinstance(item.get("input"), dict) else {}
                        recent_tools.append(_tool_summary(name, item.get("input")))
                        recent.append(
                            {
                                "type": "tool_use",
                                "name": name,
                                "target": next(
                                    (squeeze(tool_input[key], 120) for key in ("file_path", "command", "pattern", "path", "prompt") if tool_input.get(key)),
                                    "",
                                ),
                            }
                        )
                    elif item.get("type") == "text" and isinstance(item.get("text"), str) and item["text"].strip():
                        last_message = " ".join(item["text"].split())[:200]
                        recent.append({"type": "text", "text": squeeze(item["text"], 160)})
    if not (tool_calls or denials or last_message):
        return None
    progress: dict[str, Any] = {
        "tool_calls": tool_calls,
        "recent": list(recent),
        "recent_tools": recent_tools[-RECENT_PROGRESS:],
        "permission_denials": denials,
    }
    if last_message:
        progress["last_message"] = last_message
    return progress


def reported_outcome(text: str) -> str | None:
    """The verdict of the STATUS line the delegation protocol asks the agent to end with, when it is there."""
    lines = [line for line in text.strip().splitlines() if line.strip()]
    for line in reversed(lines[-3:]):
        found = STATUS_LINE_RE.match(line)
        if found:
            return found.group(1).lower()
    return None


def parse_output(path: Path) -> tuple[str, dict[str, Any]]:
    """-> (result text, what is worth knowing about the run) from the harness JSON."""
    out = path / "out.json"
    raw = out.read_text(encoding="utf-8", errors="replace") if out.is_file() else ""
    info: dict[str, Any] = {}
    try:
        data = json.loads(raw) if raw.strip() else None
    except ValueError:
        data = None
    if not isinstance(data, dict):
        outcome = reported_outcome(raw)
        if outcome:
            info["outcome"] = outcome
        return raw, info
    # run_delegate.sh writes this report when every channel failed.
    if data.get("status") == "failed" and isinstance(data.get("attempts"), list):
        info["failed"] = {"attempts": data["attempts"], "next": data.get("next", "")}
        return "", info
    for key in ("is_error", "subtype", "terminal_reason", "errors", "num_turns", "duration_ms", "total_cost_usd"):
        if key in data:
            info[key] = data[key]
    denials = [d for d in data.get("permission_denials") or [] if isinstance(d, dict)]
    if denials:
        samples = []
        for d in denials[:5]:
            samples.append(_tool_summary(str(d.get("tool_name", "?")), d.get("tool_input")))
        info["permission_denials"] = {
            "count": len(denials),
            "tools": [d.get("tool_name", "?") for d in denials[:10]],
            "samples": samples,
        }
    session_id = data.get("session_id") or data.get("conversation_id")
    if isinstance(session_id, str) and SESSION_ID_RE.match(session_id):
        info["session_id"] = session_id
    text = data.get("result") or data.get("response") or ""
    if not isinstance(text, str):
        text = json.dumps(text, ensure_ascii=False)
    outcome = reported_outcome(text)
    if outcome:
        info["outcome"] = outcome
    return text, info


def progress_tail(path: Path) -> dict[str, Any] | None:
    """What the agent has been doing, from the event stream run_delegate.sh keeps next to out.json
    for the claude harness: every tool call is counted, the last few are described."""
    events = path / "out.json.events.jsonl"
    if not events.is_file():
        return None
    tool_calls = 0
    recent: deque[dict[str, str]] = deque(maxlen=RECENT_PROGRESS)
    try:
        with open(events, encoding="utf-8", errors="replace") as handle:
            for line in handle:
                if '"assistant"' not in line:
                    continue
                try:
                    event = json.loads(line)
                except ValueError:
                    continue  # the last line is still being written
                if not isinstance(event, dict) or event.get("type") != "assistant":
                    continue
                message = event.get("message")
                content = message.get("content") if isinstance(message, dict) else None
                for block in content if isinstance(content, list) else []:
                    if not isinstance(block, dict):
                        continue
                    if block.get("type") == "tool_use":
                        args = block.get("input") if isinstance(block.get("input"), dict) else {}
                        tool_calls += 1
                        recent.append(
                            {
                                "type": "tool_use",
                                "name": str(block.get("name") or "?"),
                                "target": next(
                                    (squeeze(args[key], 120) for key in ("file_path", "command", "pattern", "path", "prompt") if args.get(key)),
                                    "",
                                ),
                            }
                        )
                    elif block.get("type") == "text" and str(block.get("text") or "").strip():
                        recent.append({"type": "text", "text": squeeze(block["text"], 160)})
    except OSError:
        pass
    return {"tool_calls": tool_calls, "recent": list(recent)}


def task_view(cfg: dict[str, Any], task_id: str, offset: int = 0, max_chars: int = 6000) -> dict[str, Any]:
    path = task_path(cfg, task_id)
    meta = refresh(path, read_meta(path))
    view: dict[str, Any] = {
        "task_id": task_id,
        "title": meta.get("title", ""),
        "status": meta.get("status"),
        "role": meta.get("role"),
        "cwd": meta.get("cwd"),
        "started_at": iso(meta["started_at"]) if meta.get("started_at") else None,
        "elapsed_seconds": int((meta.get("finished_at") or time.time()) - meta["started_at"]) if meta.get("started_at") else 0,
        "timeout_seconds": meta.get("timeout_seconds"),
        "exit_code": meta.get("exit_code"),
    }
    if meta.get("worktree"):
        view["worktree"] = meta["worktree"]
    if meta.get("changes"):
        view["changes"] = meta["changes"]
    text, info = parse_output(path)
    view.update(info)
    if "session_id" not in view and SESSION_ID_RE.match(meta.get("session_id") or ""):
        view["session_id"] = meta["session_id"]  # allocated up front, so a timed-out run can still be continued
    if meta.get("error"):
        view["error"] = meta["error"]
    if meta.get("status") == "running":
        progress = parse_event_progress(path)
        if progress:
            view["progress"] = progress
    if not text and meta.get("status") != "done":
        text = log_tail(path)
    page = text[offset : offset + max_chars]
    view["output"] = {
        "text": page,
        "offset": offset,
        "returned_chars": len(page),
        "total_chars": len(text),
        "truncated": offset + len(page) < len(text),
    }
    status = meta.get("status")
    if status == "running":
        progress = view.get("progress")
        view["next"] = f"Still running. Call delegate_check again with wait_seconds={MAX_WAIT_SECONDS}."
        if progress:
            view["next"] = (
                f"Still running, {progress['tool_calls']} tool call(s) so far (see progress). "
                f"Call delegate_check again with wait_seconds={MAX_WAIT_SECONDS}."
            )
    elif status == "done" and info.get("permission_denials"):
        view["next"] = (
            "The agent finished with permission denial(s); inspect permission_denials "
            "and verify whether required commands actually ran."
        )
    elif status == "done":
        outcome = view.get("outcome")
        if outcome == "partial":
            view["next"] = "The agent reports partial success: tell the user what remains before continuing."
        elif outcome == "blocked":
            view["next"] = "The agent reports it was blocked: tell the user why before retrying."
        else:
            view["next"] = "The agent reports success. Verify the changes yourself before telling the user."
    elif status == "timeout":
        view["next"] = (
            "It ran out of time; its partial changes, if any, are still in the directory. "
            "delegate_start with resume_task continues the same session, with a longer timeout_seconds."
        )
    elif status == "cancelled":
        view["next"] = "The task was cancelled. Tell the user; start again only when they want it."
    else:
        view["next"] = "Tell the user what failed; retry only after they agree on a changed brief."
    return view


# --------------------------------------------------------------------------- guardrails


def resolve_cwd(cfg: dict[str, Any], cwd: str) -> Path:
    allowed = [p.resolve() for p in cfg["allowed_dirs"]]
    if not allowed:
        raise Refused("No directory is open for delegation yet: add one to allowed_dirs in config.json.")
    try:
        path = Path(cwd).expanduser().resolve(strict=True)
    except (OSError, RuntimeError):
        raise Refused(f"'{cwd}' is not an existing directory.") from None
    if not path.is_dir():
        raise Refused(f"'{cwd}' is not a directory.")
    if not is_under(path, Path.home().resolve()):
        raise Refused("Delegated work must stay under your home directory.")
    if not any(is_under(path, root) for root in allowed):
        raise Refused(
            f"'{path}' is outside the directories open for delegation: {[str(root) for root in allowed]}"
        )
    return path


def _git_run(cwd: Path, args: list[str], timeout: int = 10) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(
            ["git", "-C", str(cwd), *args],
            capture_output=True,
            text=True,
            timeout=timeout,
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None


def git_toplevel(cwd: Path) -> Path | None:
    proc = _git_run(cwd, ["rev-parse", "--show-toplevel"], timeout=5)
    if proc and proc.returncode == 0 and proc.stdout.strip():
        return Path(proc.stdout.strip()).resolve()
    return None


def git_head(cwd: Path) -> str:
    proc = _git_run(cwd, ["rev-parse", "HEAD"], timeout=5)
    if proc and proc.returncode == 0:
        return proc.stdout.strip()
    return ""


def capture_git_changes(cwd: Path, head_before: str | None) -> dict[str, Any] | None:
    """Collect a concise git summary (commits, dirty files, diff --stat) for cwd."""
    if git_toplevel(cwd) is None:
        return None
    head_after = git_head(cwd)
    commits_made = 0
    if head_before and head_after and head_before != head_after:
        rev = _git_run(cwd, ["rev-list", "--count", f"{head_before}..{head_after}"], timeout=5)
        if rev and rev.returncode == 0 and rev.stdout.strip().isdigit():
            commits_made = int(rev.stdout.strip())
    status_proc = _git_run(cwd, ["status", "--short"], timeout=10)
    dirty_lines = [line for line in (status_proc.stdout.splitlines() if status_proc and status_proc.returncode == 0 else []) if line.strip()]
    diff_args = ["diff", "--stat", head_before] if (head_before and commits_made > 0) else ["diff", "--stat"]
    diff_proc = _git_run(cwd, diff_args, timeout=10)
    diff_stat = (diff_proc.stdout.strip() if diff_proc and diff_proc.returncode == 0 else "")[:2000]
    return {
        "head_before": head_before or "",
        "head_after": head_after,
        "commits_made": commits_made,
        "dirty_count": len(dirty_lines),
        "dirty_files": dirty_lines[:50],
        "diff_stat": diff_stat,
    }


def create_worktree(cwd: Path, task_id: str, allowed_dirs: list[Path]) -> dict[str, str]:
    toplevel = workspace_git_root(cwd, allowed_dirs)
    if toplevel is None:
        raise Refused("worktree=True requires cwd to be inside a git repository.")
    branch = f"gdm/{task_id}"
    wt_path = toplevel / ".trees" / f"gdm-{task_id}"
    wt_path.parent.mkdir(parents=True, exist_ok=True)
    proc = _git_run(toplevel, ["worktree", "add", "-b", branch, str(wt_path)], timeout=30)
    if not proc or proc.returncode != 0:
        detail = " ".join(((proc.stderr or proc.stdout) if proc else "timeout").split())[-300:]
        raise Refused(f"could not create git worktree: {detail}")
    return {"path": str(wt_path.resolve()), "branch": branch, "source_repo": str(toplevel)}


def cleanup_worktree(wt_info: dict[str, str]) -> None:
    source = Path(wt_info["source_repo"])
    _git_run(source, ["worktree", "remove", "--force", wt_info["path"]], timeout=15)
    _git_run(source, ["branch", "-D", wt_info["branch"]], timeout=10)


def workspace_git_root(cwd: Path, allowed_dirs: list[Path]) -> Path | None:
    """The working-tree root for cwd, but only when that root is itself open for delegation.

    A directory that merely lives inside some enclosing checkout (for example a
    scratch dir under a project) is not a shared workspace: treating its outer repo
    as the root would block unrelated directories and let worktree=True write
    outside the allowlist.
    """
    top = git_toplevel(cwd)
    if top is None:
        return None
    roots = [p.resolve() for p in allowed_dirs]
    return top if any(is_under(top, root) for root in roots) else None


def workspace_lock_key(cwd: Path, allowed_dirs: list[Path]) -> str:
    """Return the git working-tree root for cwd, or resolved cwd if not an open repo.

    Subdirectories of the same repo share a lock key so two tasks cannot stomp on
    one another, while separate git worktrees have distinct toplevel paths and
    remain free to run in parallel.
    """
    top = workspace_git_root(cwd, allowed_dirs)
    return str(top) if top is not None else str(cwd.resolve())


def resolve_role(cfg: dict[str, Any], role: str, cwd: Path) -> dict[str, Any]:
    """Ask the script which harness and model a role maps to, so the caller sees the quota it burns."""
    command = ["/bin/bash", str(cfg["run_delegate"]), "--role", role, "--dir", str(cwd), "--resolve-only"]
    try:
        proc = subprocess.run(command, capture_output=True, text=True, timeout=15, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise Refused(f"could not resolve role '{role}': {exc}") from None
    if proc.returncode != 0:
        detail = " ".join((proc.stderr or proc.stdout).split())[-400:]
        raise Refused(f"could not resolve role '{role}': {detail or f'exit code {proc.returncode}'}")
    try:
        data = json.loads(proc.stdout)
    except ValueError:
        raise Refused(f"could not resolve role '{role}': run_delegate.sh printed nothing usable{SANDBOX_HINT}") from None
    return {key: data.get(key) or "" for key in ("harness", "model", "mode", "base_url")}


def effective_target(target: dict[str, Any], settings_path: Path | None = None) -> dict[str, Any]:
    """Name what really runs. Behind an Anthropic-compatible endpoint the requested
    alias ('sonnet') can map to another vendor's model, so the endpoint decides
    whose quota the task spends."""
    env: dict[str, Any] = {}
    url = target["base_url"]
    if target["harness"] == "claude":
        settings = settings_path or Path.home() / ".claude" / "settings.json"
        try:
            env = json.loads(settings.read_text(encoding="utf-8")).get("env") or {}
        except (OSError, ValueError, AttributeError):
            env = {}
        if not isinstance(env, dict):
            env = {}
        url = url or env.get("ANTHROPIC_BASE_URL") or ""
    described = dict(target)
    host = urlsplit(url).netloc
    if host:
        described["endpoint_host"] = host
    # Only the settings file says which alias maps to which model there.
    mapped = env.get(f"ANTHROPIC_DEFAULT_{target['model'].upper()}_MODEL")
    if target["harness"] == "claude" and not target["base_url"] and mapped:
        described.update(model=mapped, requested_model=target["model"])
    return described


def cost_bucket(target: dict[str, Any]) -> str:
    """'api' when the run bills Anthropic's API in dollars. Behind another endpoint, or on another
    harness, the harness's total_cost_usd is a nominal figure: the vendor bills its own quota."""
    host = str(target.get("endpoint_host") or "").lower()
    if target.get("harness") != "claude" or (host and not host.endswith("anthropic.com")):
        return "virtual"
    return "api"


def resume_session(cfg: dict[str, Any], task_id: str, cwd: Path) -> str:
    path = task_path(cfg, task_id)
    meta = read_meta(path)
    if meta.get("cwd") != str(cwd):
        raise Refused("resume_task ran in a different directory; start a new task instead.")
    if meta.get("status") not in RESUMABLE_STATUSES:
        raise Refused(
            "resume_task must name a task that finished with status done, timeout or failed "
            f"(this one is {meta.get('status')})."
        )
    session_id = meta.get("session_id")
    if not (isinstance(session_id, str) and SESSION_ID_RE.match(session_id)):
        session_id = parse_output(path)[1].get("session_id")  # a run that started before ids were allocated up front
    if not session_id:
        raise Refused("the earlier task left no session to continue; start a new task instead.")
    return session_id


def delegate_command(
    cfg: dict[str, Any],
    role: str,
    cwd: Path,
    path: Path,
    timeout: int,
    session_id: str | None,
    resumed: bool = False,
    no_skills: bool = False,
    strict_mcp: bool = False,
) -> list[str]:
    command = [
        "/bin/bash",
        str(cfg["run_delegate"]),
        "--role",
        role,
        "--dir",
        str(cwd),
        "--brief",
        str(path / "brief.md"),
        "--out",
        str(path / "out.json"),
    ]
    if cfg["test_cmd"]:
        command += ["--test-cmd", cfg["test_cmd"]]
    if not cfg["allow_fallback"]:
        command += ["--fallback", "none"]
    command += ["--timeout", f"{timeout}s"]
    if session_id:
        # --session-id also keeps the session on disk, which is what makes a timed-out run resumable.
        command += ["--resume" if resumed else "--session-id", session_id]
    if no_skills:
        command += ["--no-skills"]
    if strict_mcp:
        command += ["--strict-mcp"]
    return command


def launch_command(cfg: dict[str, Any], path: Path) -> list[str]:
    inner = [sys.executable, str(BASE_DIR / "server.py"), "--run", str(path)]
    if not cfg["login_shell"]:
        return inner
    return [cfg["shell"], "-l", "-c", "exec " + shlex.join(inner)]


def start_task(
    role: str,
    title: str,
    brief: str,
    cwd: str,
    timeout_seconds: int | None = None,
    resume_task: str | None = None,
    no_skills: bool = False,
    strict_mcp: bool = False,
    worktree: bool = False,
) -> dict[str, Any]:
    cfg = load_config()
    if role not in cfg["allowed_roles"]:
        raise Refused(
            f"Role '{role}' is not open to Gemini. Open roles: {cfg['allowed_roles']} "
            "(add more in allowed_roles in config.json)."
        )
    if worktree and resume_task:
        raise Refused("Cannot combine worktree=True with resume_task; pass the existing worktree path as cwd instead.")
    path = resolve_cwd(cfg, cwd)
    brief = (brief or "").strip()
    if not brief or len(brief) > cfg["max_brief_chars"]:
        raise Refused(f"The brief must be 1 to {cfg['max_brief_chars']} characters long (got {len(brief)}).")
    timeout = min(max(timeout_seconds or cfg["default_timeout_seconds"], cfg["min_timeout_seconds"]), cfg["max_timeout_seconds"])
    target = effective_target(resolve_role(cfg, role, path))
    if resume_task:
        session_id = resume_session(cfg, resume_task, path)
    elif cfg["keep_session"]:
        # Allocated here rather than read back from the result: a run that times out writes no
        # result, and this is what lets delegate_start with resume_task pick it up again.
        session_id = str(uuid.uuid4())
    else:
        session_id = None

    with _spawned_lock:
        running = running_tasks(cfg)
        if len(running) >= cfg["max_concurrent"]:
            raise Refused(
                f"{len(running)} task(s) are already running (limit {cfg['max_concurrent']}); "
                "wait for one to finish."
            )
        task_id = f"{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}-{uuid.uuid4().hex[:8]}"
        wt_info: dict[str, str] | None = None
        if worktree:
            wt_info = create_worktree(path, task_id, cfg["allowed_dirs"])
            run_cwd = Path(wt_info["path"])
            lock_key = str(run_cwd)
            git_root = workspace_git_root(run_cwd, cfg["allowed_dirs"])
        else:
            run_cwd = path
            git_root = workspace_git_root(path, cfg["allowed_dirs"])
            lock_key = str(git_root) if git_root is not None else str(path.resolve())
            for task in running:
                task_key = task.get("lock_key") or (
                    workspace_lock_key(Path(task["cwd"]), cfg["allowed_dirs"]) if task.get("cwd") else ""
                )
                if task_key == lock_key:
                    raise Refused(
                        f"A task is already running in {lock_key} (cwd: {task.get('cwd')}); "
                        "wait for it to finish (delegate_list shows it)."
                    )
        prune(cfg)

        task_dir = cfg["state_dir"] / task_id
        head_before = git_head(git_root) if git_root is not None else ""
        try:
            cfg["state_dir"].mkdir(mode=0o700, parents=True, exist_ok=True)
            task_dir.mkdir(mode=0o700)
            (task_dir / "brief.md").write_text(brief, encoding="utf-8")
            os.chmod(task_dir / "brief.md", 0o600)
            meta: dict[str, Any] = {
                "role": role,
                "title": title.strip(),
                "cwd": str(run_cwd),
                "lock_key": lock_key,
                "git_root": str(git_root) if git_root is not None else "",
                "git_head_before": head_before,
                "status": "running",
                "created_at": time.time(),
                "started_at": time.time(),
                "timeout_seconds": timeout,
                "resumes": resume_task or "",
                "session_id": session_id or "",
                "target": target,
                "command": delegate_command(
                    cfg, role, run_cwd, task_dir, timeout, session_id, bool(resume_task), no_skills, strict_mcp
                ),
            }
            if wt_info:
                meta["worktree"] = wt_info
            write_meta(task_dir, meta)
            with open(task_dir / "runner.log", "ab") as runner_log:
                proc = subprocess.Popen(
                    launch_command(cfg, task_dir),
                    stdin=subprocess.DEVNULL,
                    stdout=runner_log,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                    cwd=task_dir,
                    env={**os.environ, "GDM_CONFIG": str(config_path())},
                )
            _spawned.append(proc)
        except OSError as exc:
            shutil.rmtree(task_dir, ignore_errors=True)
            if wt_info:
                cleanup_worktree(wt_info)
            raise Refused(f"could not start the runner: {exc}.{SANDBOX_HINT}") from None
        update_meta(task_dir, pid=proc.pid)

    log(f"started {task_id} role={role} target={target['harness']}:{target['model']} cwd={run_cwd}")
    result: dict[str, Any] = {
        "task_id": task_id,
        "status": "running",
        "role": role,
        "target": target,
        "cwd": str(run_cwd),
        "timeout_seconds": timeout,
        "session_id": session_id,
        "brief_preview": brief[:500],
        "next": f"Call delegate_check with task_id='{task_id}' and wait_seconds={MAX_WAIT_SECONDS}.",
    }
    if wt_info:
        result["worktree"] = wt_info
    return result


def terminate_group(pid: int | None, exited: Callable[[], bool]) -> None:
    """Stop a process and everything in its process group (it leads that group): TERM first, KILL
    after the grace period. The group is signalled either way, so stragglers do not outlive it."""
    if not pid:
        return
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(pid, sig)
        except (ProcessLookupError, PermissionError):
            return
        deadline = time.time() + KILL_GRACE_SECONDS
        while time.time() < deadline and not exited():
            time.sleep(0.1)


def process_gone(pid: int | None) -> bool:
    """True once nothing alive has this pid. A runner this server started is reaped first:
    a zombie still answers kill(0)."""
    reap()
    return not pid_alive(pid)


def end_task(path: Path, status: str, **fields: Any) -> dict[str, Any] | None:
    """Move a running task to a terminal status; a task that ended already is left as it is.
    -> the final meta when this call ended the task, else None"""
    meta = read_meta(path)
    if meta.get("status") != "running":
        return None
    updated = update_meta(path, only_if_status="running", status=status, finished_at=time.time(), **fields)
    return updated if updated.get("status") == status else None


def read_usage(state_dir: Path) -> list[dict[str, Any]]:
    usage = state_dir / USAGE_FILE
    try:
        lines = usage.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    records = []
    for line in lines:
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict):
            records.append(record)
    return records


def suggested_timeout(earlier: list[dict[str, Any]], limit: int) -> int | None:
    """Half again as long as the p90 of at least three earlier runs in the same directory, never
    below the limit just hit, rounded up to 30s. -> None when there is less to go on."""
    durations = sorted(float(record["elapsed_seconds"]) for record in earlier if isinstance(record.get("elapsed_seconds"), (int, float)))
    if len(durations) < 3:
        return None
    p90 = durations[max(0, math.ceil(0.9 * len(durations)) - 1)]
    return int(math.ceil(max(p90, limit) * 1.5 / 30) * 30)


def record_usage(path: Path, meta: dict[str, Any]) -> None:
    """Append one line to usage.jsonl: how long the task ran, what it cost and where. Best-effort."""
    try:
        status = meta.get("status")
        started, finished = meta.get("started_at") or 0, meta.get("finished_at") or time.time()
        info = parse_output(path)[1]
        record = {
            "ts": iso(finished),
            "task_id": path.name,
            "role": meta.get("role"),
            "cwd": meta.get("cwd"),
            "status": status,
            "outcome": info.get("outcome") or ("cancelled" if status == "cancelled" else None),
            "elapsed_seconds": int(finished - started) if started else None,
            "total_cost_usd": info.get("total_cost_usd"),
            "cost_bucket": cost_bucket(meta.get("target") or {}),
        }
        if status == "timeout":
            earlier = [
                row
                for row in read_usage(path.parent)
                if row.get("cwd") == record["cwd"] and row.get("task_id") != path.name
            ]
            hint = suggested_timeout(earlier, meta.get("timeout_seconds") or 0)
            if hint is not None:
                record["suggested_timeout_seconds"] = hint
        fd = os.open(path.parent / USAGE_FILE, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n")
    except OSError:
        pass


def record_end(path: Path, meta: dict[str, Any]) -> None:
    """Leave the .done marker and the usage line of a finished task behind."""
    mark_done(path.name, meta)
    record_usage(path, meta)


def finish(path: Path, status: str, **fields: Any) -> dict[str, Any] | None:
    """end_task followed by record_end: what every terminal path but cancel goes through."""
    meta = end_task(path, status, **fields)
    if meta:
        record_end(path, meta)
    return meta


def terminate_pid_group(pid: int | None) -> None:
    """Best-effort SIGTERM then SIGKILL for an external process group by pid."""
    if not pid or pid == os.getpid():
        return
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(pid, sig)
        except ProcessLookupError:
            return
        except PermissionError:
            try:
                os.kill(pid, sig)
            except OSError:
                return
        deadline = time.time() + KILL_GRACE_SECONDS
        while time.time() < deadline:
            if not pid_alive(pid):
                return
            time.sleep(0.1)


def cancel_task(task_id: str) -> dict[str, Any]:
    cfg = load_config()
    path = task_path(cfg, task_id)
    meta = refresh(path, read_meta(path))
    if meta.get("status") != "running":
        return {
            "task_id": task_id,
            "status": meta.get("status"),
            "cancelled": False,
            "outcome": "already_terminal",
        }
    # The status goes first: a runner only reports into a task still marked running,
    # so a result that lands a moment later cannot undo the cancellation.
    meta = end_task(path, "cancelled", error="cancelled by the user")
    if meta is None:
        return {
            "task_id": task_id,
            "status": read_meta(path).get("status"),
            "cancelled": False,
            "outcome": "already_terminal",
        }
    child_pid, runner_pid = meta.get("child_pid"), meta.get("pid")
    terminate_pid_group(child_pid)
    if runner_pid and runner_pid != child_pid:
        terminate_pid_group(runner_pid)
    # The runner may have launched its delegate between the meta read and its own death.
    late_child = read_meta(path).get("child_pid")
    if late_child != child_pid:
        terminate_pid_group(late_child)
    reap()
    changes = (
        capture_git_changes(Path(meta["git_root"]), meta.get("git_head_before")) if meta.get("git_root") else None
    )
    if changes is not None:
        meta = update_meta(path, changes=changes)
    record_end(path, meta)
    log(f"cancelled {task_id} cwd={meta.get('cwd')}")
    result: dict[str, Any] = {
        "task_id": task_id,
        "status": "cancelled",
        "cancelled": True,
        "outcome": "cancelled",
        "cwd": meta.get("cwd"),
    }
    if changes is not None:
        result["changes"] = changes
    return result


def run_task(path: Path) -> int:
    """Entry point of the detached runner: execute one task under its deadline."""
    meta = read_meta(path)
    with open(path / "runner.log", "ab") as runner_log:
        runner_log.write(f"[runner {iso(time.time())}] {' '.join(meta['command'])}\n".encode("utf-8"))
        runner_log.flush()
        try:
            child = subprocess.Popen(
                meta["command"],
                stdin=subprocess.DEVNULL,
                stdout=runner_log,
                stderr=runner_log,
                start_new_session=True,
                cwd=meta["cwd"],
            )
        except OSError as exc:
            finish(path, "failed", error=f"could not launch the delegate: {exc}")
            return 1
        meta = update_meta(path, pid=os.getpid(), child_pid=child.pid)
        try:
            code = child.wait(timeout=meta["timeout_seconds"])
        except subprocess.TimeoutExpired:
            terminate_group(child.pid, lambda: child.poll() is not None)
            changes = capture_git_changes(Path(meta["git_root"]), meta.get("git_head_before")) if meta.get("git_root") else None
            fields: dict[str, Any] = {
                "error": f"stopped after {meta['timeout_seconds']}s; its partial changes, if any, are still in the directory",
            }
            if changes is not None:
                fields["changes"] = changes
            finish(path, "timeout", **fields)
            return 124
        changes = capture_git_changes(Path(meta["git_root"]), meta.get("git_head_before")) if meta.get("git_root") else None
        fields = {"exit_code": code}
        if changes is not None:
            fields["changes"] = changes
        finish(path, "done" if code == 0 else "failed", **fields)
        return code


def attempt(fn: Callable[..., dict[str, Any]], *args: Any, **kwargs: Any) -> dict[str, Any]:
    """Run a tool body and turn anything it rejects into a result the model can act on."""
    try:
        return fn(*args, **kwargs)
    except Refused as exc:
        return {"status": "refused", "reason": str(exc)}
    except Exception as exc:  # a crash: keep the traceback for the server logs
        traceback.print_exc()
        return {
            "status": "refused",
            "reason": f"internal error ({exc!r}): tell the user and check the MCP server logs.",
        }


def wait_for_task(task_id: str, wait_seconds: int, offset: int, max_chars: int) -> dict[str, Any]:
    """Report a task, waiting up to wait_seconds for it to leave the running state."""
    cfg = load_config()
    deadline = time.time() + min(max(wait_seconds, 0), MAX_WAIT_SECONDS)
    while True:
        view = task_view(cfg, task_id, max(offset, 0), min(max(max_chars, 1), 20000))
        if view["status"] != "running" or time.time() >= deadline:
            return view
        time.sleep(1)


def list_tasks(limit: int) -> dict[str, Any]:
    cfg = load_config()
    prune(cfg)
    tasks = []
    for path, meta in task_dirs(cfg)[: min(max(limit, 1), 50)]:
        meta = refresh(path, meta)
        tasks.append(
            {
                "task_id": path.name,
                "title": meta.get("title", ""),
                "status": meta.get("status"),
                "role": meta.get("role"),
                "cwd": meta.get("cwd"),
                "started_at": iso(meta["started_at"]) if meta.get("started_at") else None,
            }
        )
    return {"tasks": tasks}


# --------------------------------------------------------------------------- tools

server = MCPServer(
    name="gemini-delegate",
    log_level="WARNING",
    instructions=(
        "These tools hand self-contained tasks to coding agents installed on the user's Mac "
        "(Claude Code, and others the user has configured) and run them in a chosen directory. "
        "Start a task, then check it; cancel it when the user changes their mind; "
        "never run two tasks in the same directory at once."
    ),
)


@server.tool(
    title="Start a delegated task",
    structured_output=True,
    annotations=ToolAnnotations(
        read_only_hint=False,
        destructive_hint=False,
        idempotent_hint=False,
        open_world_hint=True,
    ),
    description=(
        "Hand one self-contained task to a local coding agent and return at once with a task_id; "
        "the agent works in the background, so poll it with delegate_check and stop it with delegate_cancel. "
        "When the requirements or scope are ambiguous, or the task is high-risk (destructive operations, "
        "pushing, changing shared configuration), show the user the exact brief and get their agreement "
        "before calling; once goal, scope and acceptance are clear and low-risk, proceed directly without "
        "asking again. Write the brief as five short sections: "
        "'## Goal' (one sentence), '## Acceptance' (a command to run in cwd and the expected outcome), "
        "'## Scope' (files that may change and what is forbidden), '## Background' (known facts only), "
        "'## Report back' (at most 5 lines: what changed, why, the last line of the acceptance command, "
        "then a final line 'STATUS: done', 'STATUS: partial' or 'STATUS: blocked'). "
        "The agent may edit files in cwd and run the configured test command there. "
        "cwd must be one of the directories the user has opened for delegation."
    ),
)
def delegate_start(
    role: str = Field(description="Delegation role. Only roles the user opened are accepted (normally 'coder')."),
    title: str = Field(description="Short label shown to the user when they approve the task."),
    brief: str = Field(description="The complete task brief in Markdown, as described above."),
    cwd: str = Field(description="Absolute path of the directory the agent works in."),
    timeout_seconds: int | None = Field(
        default=None,
        description="Wall-clock limit for the whole task. Defaults to the configured limit.",
    ),
    resume_task: str | None = Field(
        default=None,
        description="Task id of an earlier task (status done, timeout or failed) whose agent session "
        "should be continued (same directory only). Omit to start a fresh session.",
    ),
    no_skills: bool = Field(
        default=False,
        description="Start the agent with no skills or slash commands loaded. Off by default.",
    ),
    strict_mcp: bool = Field(
        default=False,
        description="Start the agent with only the MCP servers of the delegation config connected. Off by default.",
    ),
    worktree: bool = Field(
        default=False,
        description="When true and cwd is a git repo, create an isolated git worktree under "
        "<repo>/.trees/gdm-<task_id> on branch gdm/<task_id> so the main working tree is untouched.",
    ),
) -> dict[str, Any]:
    return attempt(start_task, role, title, brief, cwd, timeout_seconds, resume_task, no_skills, strict_mcp, worktree)


@server.tool(
    title="Check a delegated task",
    structured_output=True,
    annotations=ToolAnnotations(
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=False,
    ),
    description=(
        "Get the status and output of a delegated task. It waits up to wait_seconds when the task is "
        "still running, so call it with wait_seconds=15 (at most 20) instead of polling in a tight loop. "
        "While it runs, progress lists the agent's recent tool calls (and any permission denials); "
        "when finished in a git repo, includes a structured 'changes' summary. "
        "Output is paged: while output.truncated is true, call again with "
        "offset = output.offset + output.returned_chars. When status is 'failed', read "
        "failed.attempts and failed.next and tell the user; do not retry in a loop. "
        "When status is 'done', outcome is the agent's own verdict ('done', 'partial' or 'blocked') "
        "when it ended with a STATUS line; inspect permission_denials and changes to verify. "
        "After 'timeout' or 'failed', delegate_start with resume_task continues the same session."
    ),
)
def delegate_check(
    task_id: str = Field(description="The task_id returned by delegate_start."),
    wait_seconds: int = Field(default=DEFAULT_WAIT_SECONDS, description="How long to wait for a running task, at most 20."),
    offset: int = Field(default=0, description="Character offset to continue reading a long output."),
    max_chars: int = Field(default=6000, description="Maximum characters of output to return."),
) -> dict[str, Any]:
    return attempt(wait_for_task, task_id, wait_seconds, offset, max_chars)


@server.tool(
    title="List delegated tasks",
    structured_output=True,
    annotations=ToolAnnotations(
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=False,
    ),
    description=(
        "List recent delegated tasks on this Mac, newest first: id, status, role, directory, "
        "start time. Use it to recover a task id, or to see whether a directory already has a "
        "task running."
    ),
)
def delegate_list(limit: int = Field(default=10, description="How many tasks to return, at most 50.")) -> dict[str, Any]:
    return attempt(list_tasks, limit)


@server.tool(
    title="Cancel a running delegated task",
    structured_output=True,
    annotations=ToolAnnotations(
        read_only_hint=False,
        destructive_hint=True,
        idempotent_hint=True,
        open_world_hint=False,
    ),
    description=(
        "Stop a running task: the agent and everything it spawned are terminated and the task ends "
        "with status 'cancelled'; the work it had not reported is lost. A task that already finished "
        "is left alone and comes back with outcome 'already_terminal'. Cancelling also frees the "
        "directory lock and reports any partial git changes left in cwd. Do it when the user asks or "
        "when the task was started by mistake, and tell the user either way."
    ),
)
def delegate_cancel(task_id: str = Field(description="The task_id returned by delegate_start.")) -> dict[str, Any]:
    return attempt(cancel_task, task_id)


# --------------------------------------------------------------------------- entry points


def delegate_help(cfg: dict[str, Any]) -> tuple[int, str]:
    """Run `run_delegate.sh --help` once; check_config uses it to verify CLI compatibility."""
    try:
        proc = subprocess.run(
            ["/bin/bash", str(cfg["run_delegate"]), "--help"],
            capture_output=True,
            text=True,
            timeout=15,
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return -1, str(exc)
    return proc.returncode, f"{proc.stdout}\n{proc.stderr}"


def check_config() -> int:
    try:
        cfg = load_config()
    except Refused as exc:
        print(f"config problem: {exc}", file=sys.stderr)
        return 2
    code, help_text = delegate_help(cfg)
    missing = [flag for flag in DELEGATE_FLAGS if flag not in help_text]
    if code != 0 or missing:
        detail = f"--help exited with {code}" if code != 0 else f"missing flags: {missing}"
        print(
            f"config problem: {cfg['run_delegate']} is not compatible with this server ({detail}).",
            file=sys.stderr,
        )
        print(DELEGATE_KIT_GUIDE, file=sys.stderr)
        return 2
    # Resolve every open role once, with a real directory, so a stale kit config surfaces here.
    probe_dir = next((path for path in cfg["allowed_dirs"] if path.is_dir()), BASE_DIR)
    resolved: dict[str, Any] = {}
    for role in cfg["allowed_roles"]:
        try:
            resolved[role] = effective_target(resolve_role(cfg, role, probe_dir))
        except Refused as exc:
            print(f"config problem: role '{role}': {exc}", file=sys.stderr)
            print(DELEGATE_KIT_GUIDE, file=sys.stderr)
            return 2
    shown = {key: (str(value) if isinstance(value, Path) else value) for key, value in cfg.items()}
    shown["allowed_dirs"] = [str(path) for path in cfg["allowed_dirs"]]
    shown["resolved_roles"] = resolved
    print(json.dumps(shown, indent=2, ensure_ascii=False))
    python = BASE_DIR / ".venv" / "bin" / "python"
    print("\nGemini app -> Settings -> Connectors -> add a custom local MCP server:")
    print("  Name:       gemini-delegate")
    print("  Command:   ", python if python.is_file() else sys.executable)
    print("  Arguments: ", BASE_DIR / "server.py")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--run", type=Path, metavar="TASK_DIR", help="internal: run one task and exit")
    parser.add_argument("--check-config", action="store_true", help="print the effective config and exit")
    args = parser.parse_args()
    if args.run:
        return run_task(args.run)
    if args.check_config:
        return check_config()
    server.run(transport="stdio")
    return 0


if __name__ == "__main__":
    sys.exit(main())
