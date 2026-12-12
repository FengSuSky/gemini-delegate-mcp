#!/usr/bin/env python3
"""Expose quick local commands and direct Claude Code CLI delegations to the
Gemini desktop app as five MCP tools: ``local_exec`` for a short synchronous
command, and ``delegate_start`` / ``delegate_check`` / ``delegate_list`` /
``delegate_cancel`` for work that must outlive a single tool call.

Delegations run the local ``claude`` CLI directly (``claude -p``); there is no
dependency on multi-agent-delegation-kit or run_delegate.sh.

The Gemini client cuts a single tool call off at roughly 30 seconds, so a
delegation is split the way any long job is: ``delegate_start`` hands the work to
a detached runner and returns at once, ``delegate_check`` polls for it, and
``delegate_cancel`` stops it. State lives on disk only, so a check still works
when the client has restarted the server process in between.

    MCP server (stdio):  python server.py
    Run one task:        python server.py --run <task_dir>
    Validate config:     python server.py --check-config
"""

from __future__ import annotations

import argparse
from contextlib import contextmanager
import fcntl
import json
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
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated, Any, Callable
from urllib.parse import urlsplit

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations
from pydantic import Field

BASE_DIR = Path(__file__).resolve().parent
TASK_ID_RE = re.compile(r"^\d{8}T\d{6}Z-[0-9a-f]{8}$")
SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_.\-]{1,200}$")
# worktree_name becomes a path component; keep it to one safe one.
WORKTREE_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")
# The verdict the delegation protocol asks the agent to end with; models add bold, a bullet or a full stop.
STATUS_LINE_RE = re.compile(
    r"^\s*(?:[-*>]\s*)?\**\s*STATUS\s*\**\s*[:：]\s*\**\s*(done|partial|blocked|needs_input)\b", re.I
)
RESUMABLE_STATUSES = ("done", "timeout", "failed")
KILL_GRACE_SECONDS = 5
STARTUP_GRACE_SECONDS = 5
# A runner kills its own task at the deadline, so a task still marked running this
# long after it means the runner itself died.
LOST_AFTER_SECONDS = 120
# The Gemini client drops a tool call at about 25s, so a wait near that mark only loses the call.
MAX_WAIT_SECONDS = 20
DEFAULT_WAIT_SECONDS = 15
RECENT_PROGRESS = 5
SANDBOX_HINT = " (in the Gemini app, turn on 'Allow full file access' for this MCP server)"
# Keys from older config.json files; tolerated (warned about) so an upgrade does not crash.
DEPRECATED_KEYS = ("run_delegate", "allow_fallback")

DISPATCH_PROMPT = """You are a delegated coding agent working on one self-contained task.

You already run in the user's login shell with full PATH; run direct commands (e.g. node, pytest, git) rather than export PATH wrappers or shell loops.

Take the safest reasonable assumption and keep going when a minor ambiguity can be resolved without risk.

If you hit a genuine blocker, or need a decision or information that only the orchestrator or the user can provide, stop cleanly instead of guessing. Then report:
1. The concrete question(s) you need answered.
2. Your recommended default answer for each.
3. What you would do next once answered.
End with a final line `STATUS: needs_input`.

End every run with exactly one final status line:
- `STATUS: done` when the acceptance criteria are met.
- `STATUS: partial` when some of the work is done but something remains.
- `STATUS: blocked` when you cannot make progress for a reason that is not a question.
- `STATUS: needs_input` when you need an answer or decision before continuing.

Keep the final report within 5 lines: what changed, why, the last line of the acceptance command, then the status line."""

DEFAULTS: dict[str, Any] = {
    "allowed_dirs": [],
    "allowed_roles": ["coder"],
    "max_concurrent": 2,
    "min_timeout_seconds": 30,
    "default_timeout_seconds": 900,
    "max_timeout_seconds": 3600,
    "max_brief_chars": 20000,
    # Command prefixes the delegated Claude Code may run unattended; each becomes a
    # Bash(<prefix>:*) rule appended to the coder role's allowed tools.
    "test_cmd": "",
    "keep_session": True,
    "retention_days": 14,
    "shell": "/bin/zsh",
    # A login shell supplies the PATH, proxy and endpoint variables the CLIs need;
    # the Gemini app spawns MCP servers with a bare GUI environment.
    "login_shell": True,
    # Claude Code CLI run directly; a bare name is resolved through the login shell.
    "claude_bin": "claude",
    "model": "sonnet",
    "effort": "high",
    "no_skills": False,
    "strict_mcp": False,
    # Empty / "none" / "0" disables --max-budget-usd.
    "max_budget_usd": "",
    # Optional per-role overrides: model, effort, permission_mode, allowed_tools,
    # base_url, api_key_env.
    "role_overrides": {},
    # Optional fallback environment variables injected into local_exec and delegated
    # tasks via setdefault (e.g. GIT_AUTHOR_NAME / GIT_AUTHOR_EMAIL).
    "default_env": {},
    # Delegated work must stay under $HOME, so keep task state there too.
    "state_dir": "~/work/gemini-delegate-mcp/tasks",
}

# Built-in role presets. scout is read-only on purpose; overrides may adjust the
# details, but a role that is not listed inherits the coder preset.
ROLE_PRESETS: dict[str, dict[str, Any]] = {
    "coder": {"permission_mode": "acceptEdits", "allowed_tools": "Read,Edit,Write,Glob,Grep"},
    "scout": {"permission_mode": "plan", "allowed_tools": "Read,Glob,Grep"},
}


class Refused(Exception):
    """A request the guardrails reject; the message is meant for the caller."""


def log(message: str) -> None:
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    sys.stderr.write(f"[gemini-delegate {stamp}] {message}\n")
    sys.stderr.flush()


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
        unknown = sorted(set(raw) - set(DEFAULTS) - set(DEPRECATED_KEYS))
        if unknown:
            raise Refused(f"{path}: unknown settings {unknown}")
        for key in DEPRECATED_KEYS:
            if key in raw:
                log(f"{path}: '{key}' is deprecated and ignored; delegations run claude directly")
        cfg.update({key: value for key, value in raw.items() if key not in DEPRECATED_KEYS})
    for key in ("allowed_dirs", "allowed_roles"):
        if not isinstance(cfg[key], list) or not all(isinstance(item, str) for item in cfg[key]):
            raise Refused(f"{path}: {key} must be a list of strings")
    if not isinstance(cfg["test_cmd"], str) or "\n" in cfg["test_cmd"]:
        raise Refused(f"{path}: test_cmd must be a single line of comma-separated command prefixes")
    if not isinstance(cfg["role_overrides"], dict):
        raise Refused(f"{path}: role_overrides must be an object keyed by role")
    for role, override in cfg["role_overrides"].items():
        if not isinstance(override, dict):
            raise Refused(f"{path}: role_overrides['{role}'] must be an object")
    if not isinstance(cfg["default_env"], dict) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in cfg["default_env"].items()
    ):
        raise Refused(f"{path}: default_env must be an object mapping string keys to string values")
    cfg["claude_bin"] = str(cfg["claude_bin"]).strip()
    if not cfg["claude_bin"]:
        raise Refused(f"{path}: claude_bin must not be empty")
    cfg["state_dir"] = Path(cfg["state_dir"]).expanduser()
    cfg["allowed_dirs"] = [Path(p).expanduser() for p in cfg["allowed_dirs"]]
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
    lost = end_task(path, "lost", error="the runner stopped without reporting; the task outcome is unknown")
    return lost or read_meta(path)


def running_tasks(cfg: dict[str, Any]) -> list[dict[str, Any]]:
    return [meta for path, meta in task_dirs(cfg) if refresh(path, meta).get("status") == "running"]


def prune(cfg: dict[str, Any]) -> None:
    cutoff = time.time() - cfg["retention_days"] * 86400
    for path, meta in task_dirs(cfg):
        if meta.get("status") != "running" and (meta.get("created_at") or 0) < cutoff:
            shutil.rmtree(path, ignore_errors=True)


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
    recent: list[str] = []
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
                        recent.append(_tool_summary(str(item.get("name") or "?"), item.get("input")))
                    elif item.get("type") == "text" and isinstance(item.get("text"), str) and item["text"].strip():
                        last_message = " ".join(item["text"].split())[:200]
    if not (tool_calls or denials or last_message):
        return None
    progress: dict[str, Any] = {
        "tool_calls": tool_calls,
        "permission_denials": denials,
        "recent": recent[-RECENT_PROGRESS:],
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
    worktree_path = data.get("worktree_path")
    if isinstance(worktree_path, str) and worktree_path.strip():
        info["worktree_path"] = worktree_path
    text = data.get("result") or data.get("response") or ""
    if not isinstance(text, str):
        text = json.dumps(text, ensure_ascii=False)
    outcome = reported_outcome(text)
    if outcome:
        info["outcome"] = outcome
    return text, info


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
        view["worktree"] = True
        if meta.get("worktree_name"):
            view["worktree_name"] = meta["worktree_name"]
    if meta.get("changes"):
        view["changes"] = meta["changes"]
    text, info = parse_output(path)
    view.update(info)
    if "session_id" not in view and SESSION_ID_RE.match(meta.get("session_id") or ""):
        view["session_id"] = meta["session_id"]  # allocated up front, so a timed-out run can still be continued
    if meta.get("worktree") and "worktree_path" not in view and meta.get("worktree_path"):
        view["worktree_path"] = meta["worktree_path"]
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
    outcome = view.get("outcome")
    denials = bool(view.get("permission_denials"))
    if status == "running":
        progress = view.get("progress")
        view["action_required"] = "keep_polling"
        view["next"] = (
            f"Task is still running. Poll delegate_check(task_id='{task_id}', "
            f"wait_seconds={DEFAULT_WAIT_SECONDS}) until status is no longer 'running'."
        )
        if progress:
            view["next"] = (
                f"Task is still running ({progress['tool_calls']} tool calls so far). "
                f"Poll delegate_check(task_id='{task_id}', wait_seconds={DEFAULT_WAIT_SECONDS}) "
                "until status is no longer 'running'."
            )
    elif status == "done" and (outcome in ("needs_input", "blocked", "partial") or denials):
        view["action_required"] = "respond_or_escalate"
        if outcome == "needs_input":
            reason = "The agent stopped and asked for an answer or decision (outcome 'needs_input')."
        elif outcome == "blocked":
            reason = "The agent reports it was blocked."
        elif outcome == "partial":
            reason = "The agent reports partial success."
        else:
            reason = "The agent finished with permission denial(s); required commands may not have run."
        view["next"] = (
            f"{reason} Continue with delegate_start(role='{view.get('role')}', title='...', "
            f"brief='<answer or guidance>', cwd='{view.get('cwd')}', resume_task='{task_id}') "
            "if sufficient context is available, or ask the user when a high-risk or user-only "
            "decision is required."
        )
    elif status == "timeout":
        view["action_required"] = "resume_or_report"
        view["next"] = (
            "It ran out of time; its partial changes, if any, are still in the directory. "
            "Resume with delegate_start(resume_task='<task_id>', brief='<guidance>', timeout_seconds=<longer>) "
            "if continuing is appropriate; otherwise report the timeout to the user."
        )
    elif status == "done":
        view["action_required"] = "verify_and_report"
        view["next"] = "The agent reports success. Verify the changes yourself before telling the user."
    elif status == "cancelled":
        view["action_required"] = "report_to_user"
        view["next"] = "The task was cancelled. Tell the user; start again only when they want it."
    else:
        view["action_required"] = "report_to_user"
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


def workspace_git_root(cwd: Path, allowed_dirs: list[Path]) -> Path | None:
    """The working-tree root for cwd, but only when that root is itself open for delegation.

    A directory that merely lives inside some enclosing checkout (for example a
    scratch dir under a project) is not a shared workspace: treating its outer repo
    as the root would block unrelated directories and over-extend the lock.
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


def resolve_role(cfg: dict[str, Any], role: str) -> dict[str, Any]:
    """Map a role to the Claude Code CLI settings this server will pass."""
    preset = ROLE_PRESETS.get(role, ROLE_PRESETS["coder"])
    target: dict[str, Any] = {
        "harness": "claude",
        "role": role,
        "model": cfg["model"],
        "effort": cfg["effort"],
        "permission_mode": preset["permission_mode"],
        "allowed_tools": preset["allowed_tools"],
        "base_url": "",
        "api_key_env": "",
    }
    override = (cfg.get("role_overrides") or {}).get(role) or {}
    # A missing or empty override leaves the preset value in place.
    for key in ("model", "effort", "permission_mode", "allowed_tools", "base_url", "api_key_env"):
        if override.get(key):
            target[key] = str(override[key])
    if role != "scout" and cfg["test_cmd"]:
        rules = [f"Bash({prefix.strip()}:*)" for prefix in cfg["test_cmd"].split(",") if prefix.strip()]
        target["allowed_tools"] = ",".join([target["allowed_tools"], *rules])
    return target


def effective_target(target: dict[str, Any], settings_path: Path | None = None) -> dict[str, Any]:
    """Name what really runs. Behind an Anthropic-compatible endpoint the requested
    alias ('sonnet') can map to another vendor's model, so the endpoint decides
    whose quota the task spends."""
    settings = settings_path or Path.home() / ".claude" / "settings.json"
    try:
        env = json.loads(settings.read_text(encoding="utf-8")).get("env") or {}
    except (OSError, ValueError, AttributeError):
        env = {}
    if not isinstance(env, dict):
        env = {}
    url = target.get("base_url") or env.get("ANTHROPIC_BASE_URL") or ""
    described = dict(target)
    host = urlsplit(url).netloc
    if host:
        described["endpoint_host"] = host
    # Only the settings file says which alias maps to which model there.
    mapped = env.get(f"ANTHROPIC_DEFAULT_{str(target.get('model', '')).upper()}_MODEL")
    if not target.get("base_url") and mapped:
        described.update(model=mapped, requested_model=target["model"])
    return described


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


def claude_command(cfg: dict[str, Any], target: dict[str, Any], session_id: str | None, resumed: bool) -> list[str]:
    """Build the direct `claude` CLI invocation; the brief goes over stdin."""
    command = [
        cfg["claude_bin"],
        "-p",
        "--model",
        target["model"],
        "--effort",
        target["effort"],
        "--exclude-dynamic-system-prompt-sections",
        "--permission-mode",
        target["permission_mode"],
        "--permission-prompts",
        "none",
        "--output-format",
        "stream-json",
        "--verbose",
        "--append-system-prompt",
        DISPATCH_PROMPT,
    ]
    if session_id:
        # --session-id keeps the session on disk, which is what makes a timed-out run resumable.
        command += ["--resume" if resumed else "--session-id", session_id]
    if cfg["no_skills"]:
        command.append("--disable-slash-commands")
    if cfg["strict_mcp"]:
        command.append("--strict-mcp-config")
    budget = str(cfg.get("max_budget_usd") or "").strip()
    if budget and budget.lower() != "none":
        try:
            disabled = float(budget) == 0
        except ValueError:
            disabled = False
        if not disabled:
            command += ["--max-budget-usd", budget]
    # Variadic: keep it last, the brief is on stdin so it cannot swallow the prompt.
    command += ["--allowedTools", target["allowed_tools"]]
    return command


def resolve_claude_bin(cfg: dict[str, Any]) -> Path | None:
    """Locate the Claude Code CLI, checking inside the login shell when one is used."""
    name = str(cfg["claude_bin"])
    if "/" in name:
        path = Path(name).expanduser()
        return path if path.is_file() and os.access(path, os.X_OK) else None
    if cfg["login_shell"]:
        try:
            proc = subprocess.run(
                [cfg["shell"], "-l", "-c", f"command -v {shlex.quote(name)}"],
                capture_output=True,
                text=True,
                timeout=15,
                stdin=subprocess.DEVNULL,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        found = proc.stdout.strip().splitlines()
        if proc.returncode == 0 and found:
            path = Path(found[0]).expanduser()
            if path.is_file() and os.access(path, os.X_OK):
                return path
        return None
    found = shutil.which(name)
    return Path(found) if found else None


def create_worktree(repo_root: Path, worktree_path: Path) -> None:
    """Create a detached worktree at worktree_path; it is never removed automatically."""
    worktree_path.parent.mkdir(parents=True, exist_ok=True)
    proc = _git_run(repo_root, ["worktree", "add", "--detach", str(worktree_path), "HEAD"], timeout=120)
    if proc is None or proc.returncode != 0:
        detail = " ".join(((proc.stderr or proc.stdout) if proc else "git not found").split())[:400]
        raise Refused(f"could not create git worktree at {worktree_path}: {detail or 'git failed'}")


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
    worktree: bool = False,
    worktree_name: str | None = None,
) -> dict[str, Any]:
    cfg = load_config()
    if role not in cfg["allowed_roles"]:
        raise Refused(
            f"Role '{role}' is not open to Gemini. Open roles: {cfg['allowed_roles']} "
            "(add more in allowed_roles in config.json)."
        )
    if worktree_name:
        if not worktree:
            raise Refused("worktree_name requires worktree=true.")
        if not WORKTREE_NAME_RE.fullmatch(worktree_name):
            raise Refused(
                "worktree_name may only contain letters, digits, dot, underscore and hyphen "
                f"(got '{worktree_name}')."
            )
    claude_bin = resolve_claude_bin(cfg)
    if claude_bin is None:
        raise Refused(
            f"Claude Code CLI not found: claude_bin={cfg['claude_bin']!r}. Install Claude Code "
            "or point claude_bin at it in config.json."
        )
    cfg["claude_bin"] = str(claude_bin)
    path = resolve_cwd(cfg, cwd)
    brief = (brief or "").strip()
    if not brief or len(brief) > cfg["max_brief_chars"]:
        raise Refused(f"The brief must be 1 to {cfg['max_brief_chars']} characters long (got {len(brief)}).")
    timeout = min(max(timeout_seconds or cfg["default_timeout_seconds"], cfg["min_timeout_seconds"]), cfg["max_timeout_seconds"])
    role_target = resolve_role(cfg, role)
    target = effective_target(role_target)
    repo_root = git_toplevel(path) if worktree else None
    if worktree and repo_root is None:
        raise Refused(f"worktree=true needs cwd to be inside a git repository (got {path}).")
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
        worktree_path: Path | None = None
        if worktree:
            assert repo_root is not None
            name = worktree_name or f"lane-{task_id.split('-')[-1]}"
            worktree_path = Path(os.environ.get("TMPDIR") or "/tmp") / "delegate-worktrees" / repo_root.name / name
            if worktree_path.exists():
                raise Refused(f"worktree path already exists: {worktree_path}; pass a different worktree_name.")
            run_cwd = worktree_path
            git_root = worktree_path
            lock_key = str(worktree_path)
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
        try:
            cfg["state_dir"].mkdir(mode=0o700, parents=True, exist_ok=True)
            task_dir.mkdir(mode=0o700)
            (task_dir / "brief.md").write_text(brief, encoding="utf-8")
            os.chmod(task_dir / "brief.md", 0o600)
            if worktree_path is not None and repo_root is not None:
                create_worktree(repo_root, worktree_path)
            head_before = git_head(git_root) if git_root is not None else ""
            meta: dict[str, Any] = {
                "role": role,
                "title": title.strip(),
                "cwd": str(path),
                "run_cwd": str(run_cwd),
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
                "command": claude_command(cfg, role_target, session_id, bool(resume_task)),
            }
            if cfg["default_env"]:
                meta["default_env"] = dict(cfg["default_env"])
            if worktree:
                meta["worktree"] = True
                meta["worktree_name"] = worktree_name or ""
                meta["worktree_path"] = str(worktree_path)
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
            raise Refused(f"could not start the runner: {exc}.{SANDBOX_HINT}") from None
        except Refused:
            shutil.rmtree(task_dir, ignore_errors=True)
            raise
        update_meta(task_dir, pid=proc.pid)

    log(f"started {task_id} role={role} target={target['harness']}:{target['model']} cwd={run_cwd}")
    result: dict[str, Any] = {
        "task_id": task_id,
        "status": "running",
        "role": role,
        "target": target,
        "cwd": str(path),
        "timeout_seconds": timeout,
        "session_id": session_id,
        "brief_preview": brief[:500],
        "action_required": "keep_polling",
        "next": (
            f"Task started in the background. Poll delegate_check(task_id='{task_id}', "
            f"wait_seconds={DEFAULT_WAIT_SECONDS}) until status is no longer 'running'."
        ),
    }
    if worktree:
        result["worktree"] = True
        result["worktree_path"] = str(worktree_path)
        if worktree_name:
            result["worktree_name"] = worktree_name
    return result


def terminate_group(pid: int | None, exited: Callable[[], bool] | None = None) -> None:
    """Stop a process and everything in its process group (it leads that group): TERM first, KILL
    after the grace period. exited, when given, is polled during the grace period."""
    if not pid or pid == os.getpid():
        return
    is_exited = exited or (lambda: not pid_alive(pid))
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
        while time.time() < deadline and not is_exited():
            time.sleep(0.1)


def end_task(path: Path, status: str, **fields: Any) -> dict[str, Any] | None:
    """Move a running task to a terminal status; a task that ended already is left as it is.
    -> the final meta when this call ended the task, else None"""
    meta = read_meta(path)
    if meta.get("status") != "running":
        return None
    updated = update_meta(path, only_if_status="running", status=status, finished_at=time.time(), **fields)
    return updated if updated.get("status") == status else None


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
    terminate_group(child_pid)
    if runner_pid and runner_pid != child_pid:
        terminate_group(runner_pid)
    # The runner may have launched its delegate between the meta read and its own death.
    late_child = read_meta(path).get("child_pid")
    if late_child != child_pid:
        terminate_group(late_child)
    reap()
    changes = (
        capture_git_changes(Path(meta["git_root"]), meta.get("git_head_before")) if meta.get("git_root") else None
    )
    if changes is not None:
        meta = update_meta(path, changes=changes)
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


def extract_result_event(path: Path, max_bytes: int = 2_000_000) -> dict[str, Any] | None:
    """Return the last {"type": "result", ...} event from the stream-json output, if any."""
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
        lines = lines[1:]  # drop a potentially truncated first line
    for line in reversed(lines):
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and event.get("type") == "result":
            return event
    return None


def write_result_event(path: Path, meta: dict[str, Any]) -> None:
    """Copy the final result event into out.json, tagging the worktree the task ran in."""
    event = extract_result_event(path)
    if event is None:
        return  # leave out.json absent: task_view falls back to runner.log
    if meta.get("worktree_path"):
        event["worktree_path"] = meta["worktree_path"]
    out = path / "out.json"
    out.write_text(json.dumps(event, ensure_ascii=False) + "\n", encoding="utf-8")
    os.chmod(out, 0o600)


def run_task(path: Path) -> int:
    """Entry point of the detached runner: execute one task under its deadline."""
    meta = read_meta(path)
    run_cwd = Path(meta.get("run_cwd") or meta["cwd"])
    target = meta.get("target") or {}
    env = dict(os.environ)
    for key, value in (meta.get("default_env") or {}).items():
        env.setdefault(str(key), str(value))
    if target.get("base_url"):
        env["ANTHROPIC_BASE_URL"] = str(target["base_url"])
    key_env = target.get("api_key_env")
    if key_env and os.environ.get(key_env):
        env["ANTHROPIC_API_KEY"] = os.environ[str(key_env)]
    with open(path / "runner.log", "ab") as runner_log:
        runner_log.write(f"[runner {iso(time.time())}] {' '.join(meta['command'])}\n".encode("utf-8"))
        runner_log.flush()
        brief_in = open(path / "brief.md", "rb")
        events_out = open(path / "out.json.events.jsonl", "wb")
        try:
            try:
                child = subprocess.Popen(
                    meta["command"],
                    stdin=brief_in,
                    stdout=events_out,
                    stderr=runner_log,
                    start_new_session=True,
                    cwd=run_cwd,
                    env=env,
                )
            except OSError as exc:
                end_task(path, "failed", error=f"could not launch claude: {exc}")
                return 1
            meta = update_meta(path, pid=os.getpid(), child_pid=child.pid)
            timed_out = False
            try:
                code = child.wait(timeout=meta["timeout_seconds"])
            except subprocess.TimeoutExpired:
                timed_out = True
                terminate_group(child.pid, lambda: child.poll() is not None)
                child.wait()
                code = None
        finally:
            brief_in.close()
            events_out.close()
    changes = capture_git_changes(Path(meta["git_root"]), meta.get("git_head_before")) if meta.get("git_root") else None
    fields: dict[str, Any] = {}
    if timed_out:
        fields["error"] = (
            f"stopped after {meta['timeout_seconds']}s; its partial changes, if any, are still in the directory"
        )
    else:
        fields["exit_code"] = code
    if changes is not None:
        fields["changes"] = changes
    if not timed_out:
        write_result_event(path, meta)
    end_task(path, "timeout" if timed_out else ("done" if code == 0 else "failed"), **fields)
    return 124 if timed_out else int(code)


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
        "This MCP server runs in the user's unsandboxed login shell with full local toolchain, "
        "network, and git/SSH credential access inside allowed_dirs. "
        "local_exec runs one short command synchronously (<=15s); delegate_start hands self-contained "
        "tasks to the local Claude Code CLI. "
        "When built-in sandboxed tools fail due to sandbox/credential/network restrictions (for example, "
        "git_push failing to read ~/.git-credentials or SSH keys) and the user has already requested "
        "the operation, fall back to local_exec (for quick commands like git push) or delegate_start "
        "instead of giving up. "
        "After delegate_start, DO NOT end your turn while the task is running: keep calling "
        "delegate_check(wait_seconds=15) in a loop until status leaves 'running'. Read the returned "
        "action_required: when it is 'respond_or_escalate' (outcome needs_input, blocked or partial, or "
        "permission denials), answer Claude Code yourself with delegate_start(resume_task=..., brief=...) "
        "when the conversation or codebase already gives you enough context, and keep polling until "
        "STATUS: done; pause to ask the user only when the decision is high-risk, irreversible, or needs "
        "information only they know. Cancel with delegate_cancel if the user changes their mind; never "
        "run two tasks in the same directory at once."
    ),
)


def run_local_exec(command: str, cwd: str, timeout_seconds: int = DEFAULT_WAIT_SECONDS, max_chars: int = 12000) -> dict[str, Any]:
    """Run one short command to completion and return its tail-truncated output."""
    cfg = load_config()
    path = resolve_cwd(cfg, cwd)
    cmd_text = (command or "").strip()
    if not cmd_text:
        raise Refused("command must not be empty.")
    timeout = min(max(int(timeout_seconds), 1), MAX_WAIT_SECONDS)
    limit = min(max(int(max_chars), 100), 20000)
    argv = [cfg["shell"], "-l", "-c", cmd_text] if cfg["login_shell"] else ["/bin/sh", "-c", cmd_text]
    env = dict(os.environ)
    for key, value in (cfg.get("default_env") or {}).items():
        env.setdefault(str(key), str(value))
    started = time.monotonic()
    try:
        proc = subprocess.Popen(
            argv,
            cwd=str(path),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
            env=env,
        )
    except OSError as exc:
        raise Refused(f"could not run the command: {exc}.{SANDBOX_HINT}") from None
    timed_out = False
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        terminate_group(proc.pid, lambda: proc.poll() is not None)
        out, err = proc.communicate()
    elapsed_ms = int((time.monotonic() - started) * 1000)
    stdout = out.decode("utf-8", errors="replace")
    stderr = err.decode("utf-8", errors="replace")
    result: dict[str, Any] = {
        "status": "timeout" if timed_out else ("ok" if proc.returncode == 0 else "error"),
        "exit_code": None if timed_out else proc.returncode,
        "cwd": str(path),
        "elapsed_ms": elapsed_ms,
        "stdout": stdout[-limit:],
        "stderr": stderr[-limit:],
        "truncated": len(stdout) > limit or len(stderr) > limit,
    }
    if timed_out:
        result["next"] = (
            f"The command did not finish within {timeout}s and was killed. "
            "For longer work, call delegate_start with a brief."
        )
    return result


@server.tool(
    title="Run a quick local command",
    structured_output=True,
    annotations=ToolAnnotations(
        read_only_hint=False,
        destructive_hint=False,
        idempotent_hint=False,
        open_world_hint=True,
    ),
    description=(
        "Run one short shell command in cwd inside the user's unsandboxed login shell and return its "
        "exit code, stdout and stderr. Use this fast path for quick reads (ls, git status, cat), "
        "fast tests/linters, and as a fallback when built-in sandboxed tools fail due to credential, "
        "permission or network limits (e.g. git push when the user explicitly requested pushing). "
        "The timeout defaults to 15s and is clamped to 1-20 seconds. cwd must be one of the directories "
        "the user has opened for delegation. Long output keeps only its last max_chars characters. "
        "If it times out, use delegate_start for work that needs longer."
    ),
)
def local_exec(
    command: Annotated[str, Field(description="Shell command to run, short enough to finish within the timeout.")],
    cwd: Annotated[str, Field(description="Absolute path of the directory to run the command in.")],
    timeout_seconds: Annotated[int, Field(description="Wall-clock limit, default 15s, clamped to 1-20 seconds.")] = DEFAULT_WAIT_SECONDS,
    max_chars: Annotated[int, Field(description="Maximum characters of stdout/stderr to return (tail kept).")] = 12000,
) -> dict[str, Any]:
    return attempt(run_local_exec, command, cwd, timeout_seconds, max_chars)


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
        "Hand one self-contained task to a local coding agent (such as Claude Code) running in the "
        "user's unsandboxed login shell and return at once with a task_id; the agent works in the "
        "background, so keep polling with delegate_check(wait_seconds=15) until it reaches a terminal "
        "status, or stop it with delegate_cancel. Also use this as a fallback when built-in sandboxed "
        "tools are blocked by credential/permission/network limits (including git commit/push when "
        "explicitly requested by the user) and local_exec is insufficient. "
        "When the requirements or scope are ambiguous, or the task is high-risk (destructive operations, "
        "unrequested pushing, changing shared configuration), show the user the exact brief and get their "
        "agreement before calling; once goal, scope and acceptance are clear (or the user explicitly "
        "requested the action), proceed directly without asking again. Write the brief as five short sections: "
        "'## Goal' (one sentence), '## Acceptance' (a command to run in cwd and the expected outcome), "
        "'## Scope' (files that may change and what is forbidden), '## Background' (known facts only), "
        "'## Report back' (at most 5 lines: what changed, why, the last line of the acceptance command, "
        "then a final line 'STATUS: done', 'STATUS: partial', 'STATUS: blocked' or 'STATUS: needs_input'). "
        "The agent may edit files in cwd (or the worktree) and run the configured test command there. "
        "cwd must be one of the directories the user has opened for delegation. "
        "worktree=true runs the agent in a fresh detached git worktree created directly by this server "
        "instead of cwd itself (optional worktree_name, letters/digits/dot/underscore/hyphen only; "
        "default 'lane-<id>'); the path is returned at once as worktree_path and is never auto-deleted. "
        "If the agent ends with STATUS: needs_input, answer it with delegate_start(resume_task=...) when "
        "you can, then keep polling."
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
    worktree: bool = Field(
        default=False,
        description="Create a fresh detached git worktree for this task instead of working in cwd "
        "directly. cwd must be inside a git repo. The path is returned at once as worktree_path and "
        "is never auto-deleted.",
    ),
    worktree_name: str | None = Field(
        default=None,
        description="Name of that worktree (letters, digits, dot, underscore, hyphen). Requires worktree=true.",
    ),
) -> dict[str, Any]:
    return attempt(start_task, role, title, brief, cwd, timeout_seconds, resume_task, worktree, worktree_name)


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
        "Keep calling delegate_check(wait_seconds=15) while status is 'running' until the task reaches "
        "a terminal status ('done', 'failed', 'timeout', or 'cancelled') instead of stopping early after "
        "one check. While it runs, progress lists the agent's recent tool calls (and any permission denials); "
        "when finished in a git repo, includes a structured 'changes' summary; "
        "a task started with worktree=true reports the worktree it runs in as worktree_path. "
        "Output is paged: while output.truncated is true, call again with "
        "offset = output.offset + output.returned_chars. When status is 'failed', read "
        "error/log output and tell the user; do not retry in a loop. "
        "When status is 'done', outcome is the agent's own verdict ('done', 'partial', 'blocked' or "
        "'needs_input') when it ended with a STATUS line; inspect permission_denials and changes to verify. "
        "Always read action_required: 'keep_polling' means call delegate_check again immediately; "
        "'respond_or_escalate' means answer Claude Code with delegate_start(resume_task=...) yourself when "
        "you already have enough context (otherwise ask the user); 'resume_or_report' after a timeout; "
        "'verify_and_report' when it succeeded. After 'timeout' or 'failed', delegate_start with "
        "resume_task continues the same session."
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


def check_config() -> int:
    try:
        cfg = load_config()
    except Refused as exc:
        print(f"config problem: {exc}", file=sys.stderr)
        return 2
    claude_bin = resolve_claude_bin(cfg)
    if claude_bin is None:
        print(
            f"config problem: Claude Code CLI not found (claude_bin={cfg['claude_bin']!r}). "
            "Install Claude Code (https://docs.claude.com/en/docs/claude-code) or set claude_bin "
            "in config.json to its executable path.",
            file=sys.stderr,
        )
        return 2
    try:
        version = subprocess.run(
            [str(claude_bin), "--version"],
            capture_output=True,
            text=True,
            timeout=15,
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(f"config problem: could not run {claude_bin} --version: {exc}", file=sys.stderr)
        return 2
    if version.returncode != 0:
        detail = " ".join((version.stderr or version.stdout).split())[-400:]
        print(
            f"config problem: {claude_bin} --version exited with {version.returncode}: "
            f"{detail or 'no output'}",
            file=sys.stderr,
        )
        return 2
    resolved: dict[str, Any] = {}
    for role in cfg["allowed_roles"]:
        resolved[role] = effective_target(resolve_role(cfg, role))
    shown = {key: (str(value) if isinstance(value, Path) else value) for key, value in cfg.items()}
    shown["allowed_dirs"] = [str(path) for path in cfg["allowed_dirs"]]
    shown["claude_bin"] = str(claude_bin)
    shown["claude_version"] = version.stdout.strip()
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
