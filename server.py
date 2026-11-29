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
# A runner kills its own task at the deadline, so a task still marked running this
# long after it means the runner itself died.
LOST_AFTER_SECONDS = 120
# The Gemini client drops a tool call at about 25s, so a wait near that mark only loses the call.
MAX_WAIT_SECONDS = 20
DEFAULT_WAIT_SECONDS = 15
RECENT_PROGRESS = 10
USAGE_FILE = "usage.jsonl"
SANDBOX_HINT = " (in the Gemini app, turn on 'Allow full file access' for this MCP server)"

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
        raise Refused(f"run_delegate not found: {cfg['run_delegate']} (edit config.json)")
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


def read_meta(path: Path) -> dict[str, Any]:
    return json.loads((path / "meta.json").read_text(encoding="utf-8"))


def write_meta(path: Path, meta: dict[str, Any]) -> None:
    tmp = path / f"meta.json.{os.getpid()}.tmp"
    tmp.write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path / "meta.json")


def update_meta(path: Path, only_if_status: str | None = None, **fields: Any) -> dict[str, Any]:
    """Change the given fields and leave the rest to whoever wrote them last."""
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


def status_dir() -> Path:
    return Path(os.environ.get("GDM_STATUS_DIR") or "/tmp/gemini-delegate-status").expanduser()


def mark_done(task_id: str, meta: dict[str, Any]) -> None:
    """Leave <task_id>.done for anything that polls a file rather than calling a tool.
    Best-effort by design: a bookkeeping failure must never keep a task from finishing."""
    try:
        directory = status_dir()
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        tmp = directory / f".{task_id}.{os.getpid()}.tmp"
        tmp.write_text(
            json.dumps(
                {
                    "task_id": task_id,
                    "status": meta.get("status"),
                    "finished_at": iso(meta.get("finished_at") or time.time()),
                },
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )
        os.chmod(tmp, 0o600)
        os.replace(tmp, directory / f"{task_id}.done")
    except OSError:
        pass


def forget_done(task_id: str) -> None:
    try:
        (status_dir() / f"{task_id}.done").unlink(missing_ok=True)
    except OSError:
        pass


def refresh(path: Path, meta: dict[str, Any]) -> dict[str, Any]:
    """Reconcile a task still marked running with what its runner is doing."""
    if meta.get("status") != "running":
        return meta
    reap()
    deadline = (meta.get("started_at") or 0) + meta.get("timeout_seconds", 0) + LOST_AFTER_SECONDS
    if time.time() < deadline and pid_alive(meta.get("pid")):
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
            forget_done(path.name)


# --------------------------------------------------------------------------- results


def log_tail(path: Path, limit: int = 2000) -> str:
    log_path = path / "runner.log"
    if not log_path.is_file():
        return ""
    with open(log_path, "rb") as handle:
        handle.seek(0, os.SEEK_END)
        handle.seek(max(0, handle.tell() - limit * 4))
        return handle.read().decode("utf-8", errors="replace")[-limit:]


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
        info["permission_denials"] = {
            "count": len(denials),
            "tools": [d.get("tool_name", "?") for d in denials[:10]],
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
    text, info = parse_output(path)
    view.update(info)
    if "session_id" not in view and SESSION_ID_RE.match(meta.get("session_id") or ""):
        view["session_id"] = meta["session_id"]  # allocated up front, so a timed-out run can still be continued
    if meta.get("error"):
        view["error"] = meta["error"]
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
        progress = progress_tail(path)
        view["next"] = f"Still running. Call delegate_check again with wait_seconds={MAX_WAIT_SECONDS}."
        if progress:
            view["progress"] = progress
            view["next"] = (
                f"Still running, {progress['tool_calls']} tool call(s) so far (see progress). "
                f"Call delegate_check again with wait_seconds={MAX_WAIT_SECONDS}."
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
) -> dict[str, Any]:
    cfg = load_config()
    if role not in cfg["allowed_roles"]:
        raise Refused(
            f"Role '{role}' is not open to Gemini. Open roles: {cfg['allowed_roles']} "
            "(add more in allowed_roles in config.json)."
        )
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
        if any(task.get("cwd") == str(path) for task in running):
            raise Refused(f"A task is already running in {path}; wait for it to finish (delegate_list shows it).")
        if len(running) >= cfg["max_concurrent"]:
            raise Refused(
                f"{len(running)} task(s) are already running (limit {cfg['max_concurrent']}); "
                "wait for one to finish."
            )
        prune(cfg)

        task_id = f"{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}-{uuid.uuid4().hex[:8]}"
        task_dir = cfg["state_dir"] / task_id
        try:
            cfg["state_dir"].mkdir(mode=0o700, parents=True, exist_ok=True)
            task_dir.mkdir(mode=0o700)
            (task_dir / "brief.md").write_text(brief, encoding="utf-8")
            os.chmod(task_dir / "brief.md", 0o600)
            meta: dict[str, Any] = {
                "role": role,
                "title": title.strip(),
                "cwd": str(path),
                "status": "running",
                "created_at": time.time(),
                "started_at": time.time(),
                "timeout_seconds": timeout,
                "resumes": resume_task or "",
                "session_id": session_id or "",
                "target": target,
                "command": delegate_command(
                    cfg, role, path, task_dir, timeout, session_id, bool(resume_task), no_skills, strict_mcp
                ),
            }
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
        update_meta(task_dir, pid=proc.pid)

    log(f"started {task_id} role={role} target={target['harness']}:{target['model']} cwd={path}")
    return {
        "task_id": task_id,
        "status": "running",
        "role": role,
        "target": target,
        "cwd": str(path),
        "timeout_seconds": timeout,
        "session_id": session_id,
        "brief_preview": brief[:500],
        "next": f"Call delegate_check with task_id='{task_id}' and wait_seconds={MAX_WAIT_SECONDS}.",
    }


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
    meta.update(status=status, finished_at=time.time(), **fields)
    write_meta(path, meta)
    return meta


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
        meta = update_meta(path, child_pid=child.pid)
        try:
            code = child.wait(timeout=meta["timeout_seconds"])
        except subprocess.TimeoutExpired:
            terminate_group(child.pid, lambda: child.poll() is not None)
            finish(
                path,
                "timeout",
                error=f"stopped after {meta['timeout_seconds']}s; its partial changes, if any, are still in the directory",
            )
            return 124
        finish(path, "done" if code == 0 else "failed", exit_code=code)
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


def cancel_task(task_id: str) -> dict[str, Any]:
    cfg = load_config()
    path = task_path(cfg, task_id)
    meta = refresh(path, read_meta(path))
    if meta.get("status") != "running":
        return {"task_id": task_id, "status": meta.get("status"), "outcome": "already_terminal"}
    # The status goes first: a runner only reports into a task still marked running, so a result
    # that lands a moment later cannot undo the cancellation.
    meta = end_task(path, "cancelled", error="cancelled by the user")
    if meta is None:
        return {"task_id": task_id, "status": read_meta(path).get("status"), "outcome": "already_terminal"}
    child_pid, runner_pid = meta.get("child_pid"), meta.get("pid")
    terminate_group(child_pid, lambda: process_gone(child_pid))
    terminate_group(runner_pid, lambda: process_gone(runner_pid))
    # The runner may have launched its delegate between the meta read and its own death.
    late_child = read_meta(path).get("child_pid")
    if late_child != child_pid:
        terminate_group(late_child, lambda: process_gone(late_child))
    record_end(path, meta)
    log(f"cancelled {task_id}")
    return {"task_id": task_id, "status": "cancelled", "outcome": "cancelled"}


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
) -> dict[str, Any]:
    return attempt(start_task, role, title, brief, cwd, timeout_seconds, resume_task, no_skills, strict_mcp)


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
        "still running, so call it with wait_seconds=20 instead of polling in a tight loop. "
        "While it runs, progress lists the agent's recent tool calls. "
        "Output is paged: while output.truncated is true, call again with "
        "offset = output.offset + output.returned_chars. When status is 'failed', read "
        "failed.attempts and failed.next and tell the user; do not retry in a loop. "
        "When status is 'done', outcome is the agent's own verdict ('done', 'partial' or 'blocked') "
        "when it ended with a STATUS line; it only claims success: verify the changes yourself. "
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
    title="Cancel a delegated task",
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
        "is left alone and comes back with outcome 'already_terminal'. Do it when the user asks or "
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
    shown = {key: (str(value) if isinstance(value, Path) else value) for key, value in cfg.items()}
    shown["allowed_dirs"] = [str(path) for path in cfg["allowed_dirs"]]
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
