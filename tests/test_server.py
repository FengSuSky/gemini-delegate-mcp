"""Guardrail, local_exec, and lifecycle tests for server.py, driven through a stub Claude CLI.

Run:  .venv/bin/python -m unittest discover -s tests -v
"""

import asyncio
import contextlib
import faulthandler
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid
from pathlib import Path

faulthandler.dump_traceback_later(300, exit=True)

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

import server  # noqa: E402

TMP_ROOT = HERE / ".tmp"  # under $HOME: delegation outside it is refused by design
LONG_BRIEF = "line\n" * 400
ORPHAN = "20260101T000000Z-00000000"
ENV_KEYS = ("GDM_CONFIG", "STUB_SLEEP", "STUB_OUTCOME", "STUB_EVENTS", "STUB_RECORD_DIR")


class Base(unittest.TestCase):
    def setUp(self):
        TMP_ROOT.mkdir(exist_ok=True)
        self.root = Path(tempfile.mkdtemp(prefix="case-", dir=TMP_ROOT))
        self.work = self.root / "work"
        self.work.mkdir()
        self.outside = self.root / "outside"
        self.outside.mkdir()
        self.state = self.root / "state"
        self.cfg_path = self.root / "config.json"
        self.cfg = {
            "allowed_dirs": [str(self.work)],
            "allowed_roles": ["coder", "fail", "hang", "denied"],
            "max_concurrent": 2,
            "min_timeout_seconds": 1,
            "default_timeout_seconds": 60,
            "max_timeout_seconds": 120,
            "max_brief_chars": 20000,
            "keep_session": True,
            "retention_days": 14,
            "login_shell": False,
            "claude_bin": str(HERE / "stub_claude.sh"),
            "model": "stub",
            "effort": "high",
            "no_skills": False,
            "strict_mcp": False,
            "max_budget_usd": "",
            "role_overrides": {
                "fail": {"model": "stub-fail"},
                "hang": {"model": "stub-hang"},
                "denied": {"model": "stub-denied"},
            },
            "state_dir": str(self.state),
        }
        self.save_config()
        self.saved_env = {key: os.environ.get(key) for key in ENV_KEYS}
        os.environ["GDM_CONFIG"] = str(self.cfg_path)
        os.environ["STUB_RECORD_DIR"] = str(self.state)
        for key in ("STUB_SLEEP", "STUB_OUTCOME", "STUB_EVENTS"):
            os.environ.pop(key, None)

    def tearDown(self):
        wt_root = Path(os.environ.get("TMPDIR") or "/tmp") / "delegate-worktrees"
        for path, meta in server.task_dirs({"state_dir": self.state}):
            worktree_path = meta.get("worktree_path")
            if worktree_path and server.is_under(Path(worktree_path), wt_root):
                shutil.rmtree(worktree_path, ignore_errors=True)
            if meta.get("status") == "running":
                for key in ("child_pid", "pid"):
                    server.terminate_group(meta.get(key))
        server.reap()
        for key, value in self.saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        shutil.rmtree(self.root, ignore_errors=True)

    def save_config(self, **overrides):
        self.cfg.update(overrides)
        self.cfg_path.write_text(json.dumps(self.cfg), encoding="utf-8")

    def start(self, **kwargs):
        request = {"role": "coder", "title": "stub task", "brief": "## Goal\ndo the thing", "cwd": str(self.work)}
        request.update(kwargs)
        return server.start_task(**request)

    def wait_finished(self, task_id, timeout=30):
        cfg = server.load_config()
        deadline = time.time() + timeout
        while time.time() < deadline:
            view = server.task_view(cfg, task_id)
            if view["status"] != "running":
                return view
            time.sleep(0.1)
        self.fail(f"{task_id} did not finish cleanly")

    def running_view(self, task_id, timeout=10):
        cfg = server.load_config()
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.meta(task_id).get("child_pid"):
                view = server.task_view(cfg, task_id)
                self.assertEqual(view["status"], "running", view)
                return view
            time.sleep(0.05)
        self.fail("claude was never launched")

    def eventually(self, condition, timeout=10, message="condition was not met in time"):
        deadline = time.time() + timeout
        while time.time() < deadline:
            found = condition()
            if found:
                return found
            time.sleep(0.1)
        self.fail(message)

    def stub_args(self, task_id):
        session = self.meta(task_id)["session_id"]
        text = (self.state / f"{session}.args").read_text(encoding="utf-8")
        return dict(line.split("=", 1) for line in text.splitlines())

    def meta(self, task_id):
        return json.loads((self.state / task_id / "meta.json").read_text(encoding="utf-8"))

    def grandchild(self, task_id):
        session = self.meta(task_id)["session_id"]
        try:
            return int((self.state / f"{session}.grandchild.pid").read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            return None

    def _init_git_repo(self, name="repo"):
        repo = self.work / name
        repo.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
        (repo / "README.md").write_text("hello\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)
        return repo


class LocalExec(Base):
    def test_runs_fast_command_and_captures_stdout_stderr_and_exit_code(self):
        ok = server.local_exec(command="echo hello && echo warn >&2", cwd=str(self.work))
        self.assertEqual(ok["status"], "ok")
        self.assertEqual(ok["exit_code"], 0)
        self.assertEqual(ok["stdout"].strip(), "hello")
        self.assertEqual(ok["stderr"].strip(), "warn")
        self.assertFalse(ok["truncated"])

        err = server.local_exec(command="echo boom >&2; exit 7", cwd=str(self.work))
        self.assertEqual(err["status"], "error")
        self.assertEqual(err["exit_code"], 7)
        self.assertIn("boom", err["stderr"])

    def test_refuses_outside_allowlist_and_empty_command(self):
        outside = server.local_exec(command="pwd", cwd=str(self.outside))
        self.assertEqual(outside["status"], "refused")
        self.assertIn("outside the directories open", outside["reason"])

        empty = server.local_exec(command="   ", cwd=str(self.work))
        self.assertEqual(empty["status"], "refused")
        self.assertIn("must not be empty", empty["reason"])

    def test_truncates_output_preserving_tail(self):
        res = server.local_exec(command="python3 -c 'print(\"A\"*300 + \"TAIL_END\")'", cwd=str(self.work), max_chars=100)
        self.assertEqual(res["status"], "ok")
        self.assertTrue(res["truncated"])
        self.assertEqual(len(res["stdout"]), 100)
        self.assertTrue(res["stdout"].strip().endswith("TAIL_END"))

    def test_timeout_kills_child_process_group(self):
        pid_file = self.work / "child.pid"
        cmd = f"sleep 60 & echo $! > {pid_file}; sleep 60"
        res = server.local_exec(command=cmd, cwd=str(self.work), timeout_seconds=1)
        self.assertEqual(res["status"], "timeout")
        self.assertIsNone(res["exit_code"])
        self.assertIn("delegate_start", res["next"])
        if pid_file.is_file():
            child_pid = int(pid_file.read_text(encoding="utf-8").strip())
            self.eventually(lambda: not server.pid_alive(child_pid), message="local_exec child survived timeout")


class StartAndCheck(Base):
    def test_start_returns_at_once_and_check_reports_the_result(self):
        started_at = time.time()
        started = self.start()
        self.assertLess(time.time() - started_at, 3)
        self.assertEqual(started["status"], "running")
        self.assertEqual(started["target"]["harness"], "claude")
        self.assertEqual(started["target"]["model"], "stub")
        self.assertEqual(started["action_required"], "keep_polling")
        self.assertTrue(server.TASK_ID_RE.match(started["task_id"]))
        self.assertEqual(started["session_id"], self.meta(started["task_id"])["session_id"])

        view = self.wait_finished(started["task_id"])
        self.assertEqual(view["status"], "done")
        self.assertEqual(view["exit_code"], 0)
        self.assertEqual(view["session_id"], started["session_id"])
        self.assertEqual(view["output"]["text"], "## Goal\ndo the thing")
        self.assertFalse(view["output"]["truncated"])
        self.assertNotIn("outcome", view)
        self.assertNotIn("progress", view)
        self.assertEqual(view["action_required"], "verify_and_report")

    def test_brief_reaches_claude_verbatim_on_stdin(self):
        brief = "## Goal\nit's \"quoted\" $(not expanded) `no command`\n\n尾行"
        task_id = self.start(brief=brief)["task_id"]
        view = self.wait_finished(task_id)
        self.assertEqual(view["output"]["text"], brief)
        args = self.stub_args(task_id)
        self.assertEqual(args["resume"], "")
        self.assertEqual(args["session_id"], self.meta(task_id)["session_id"])
        self.assertEqual(args["model"], "stub")
        self.assertEqual(args["effort"], "high")
        self.assertEqual(args["permission_mode"], "acceptEdits")
        self.assertIn("Read", args["allowed_tools"])
        self.assertEqual(args["max_budget_usd"], "<unset>")
        self.assertEqual(args["system_prompt_has_needs_input"], "1")

    def test_command_prefixes_become_bash_rules(self):
        prefixes = "pytest,node --test,git status"
        self.save_config(test_cmd=prefixes)
        task_id = self.start()["task_id"]
        self.wait_finished(task_id)
        allowed = self.stub_args(task_id)["allowed_tools"]
        for rule in ("Bash(pytest:*)", "Bash(node --test:*)", "Bash(git status:*)"):
            self.assertIn(rule, allowed)
        self.assertNotIn("Bash(:*)", allowed)
        with self.assertRaises(TypeError):
            self.start(test_cmd="rm,git push")
        self.cfg_path.write_text(json.dumps({**self.cfg, "test_cmd": ["ls"]}), encoding="utf-8")
        refused = server.delegate_start(role="coder", title="x", brief="b", cwd=str(self.work))
        self.assertEqual(refused["status"], "refused")
        self.assertIn("test_cmd must be a single line", refused["reason"])

    def test_deprecated_kit_keys_are_tolerated(self):
        self.save_config(run_delegate="/nowhere/run_delegate.sh", allow_fallback=False)
        cfg = server.load_config()  # must not raise on the unknown-to-new-schema keys
        self.assertEqual(cfg["claude_bin"], str(HERE / "stub_claude.sh"))
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(server.check_config(), 0)
        shown, _ = json.JSONDecoder().raw_decode(out.getvalue())
        self.assertNotIn("run_delegate", shown)

    def test_optional_claude_flags_follow_config(self):
        self.save_config(no_skills=True, strict_mcp=True, max_budget_usd="1.5")
        task_id = self.start()["task_id"]
        self.wait_finished(task_id)
        args = self.stub_args(task_id)
        self.assertEqual((args["no_skills"], args["strict_mcp"], args["max_budget_usd"]), ("1", "1", "1.5"))
        self.save_config(max_budget_usd="none")
        second = self.start()["task_id"]
        self.wait_finished(second)
        self.assertEqual(self.stub_args(second)["max_budget_usd"], "<unset>")

    def test_timeout_is_clamped_to_the_configured_range(self):
        high = self.start(timeout_seconds=99999)
        self.wait_finished(high["task_id"])
        self.assertEqual(high["timeout_seconds"], 120)
        self.save_config(min_timeout_seconds=30)
        low = self.start(timeout_seconds=1)
        self.wait_finished(low["task_id"])
        self.assertEqual(low["timeout_seconds"], 30)
        default = self.start()
        self.wait_finished(default["task_id"])
        self.assertEqual(default["timeout_seconds"], 60)

    def test_failure_report_surfaces_the_claude_error(self):
        task_id = self.start(role="fail")["task_id"]
        view = self.wait_finished(task_id)
        self.assertEqual(view["status"], "failed")
        self.assertEqual(view["exit_code"], 1)
        self.assertIs(view["is_error"], True)
        self.assertIn("429", view["output"]["text"])
        self.assertEqual(view["action_required"], "report_to_user")

    def test_a_task_past_its_deadline_is_stopped_with_its_children(self):
        task_id = self.start(role="hang", timeout_seconds=1)["task_id"]
        view = self.wait_finished(task_id, timeout=15)
        self.assertEqual(view["status"], "timeout")
        self.assertEqual(view["action_required"], "resume_or_report")
        self.assertIsNotNone(self.grandchild(task_id), "claude never spawned its grandchild")
        self.assertFalse(server.pid_alive(self.grandchild(task_id)), "claude's grandchild outlived the deadline")

    def test_output_is_paged(self):
        task_id = self.start(brief=LONG_BRIEF)["task_id"]
        self.wait_finished(task_id)
        cfg = server.load_config()
        trimmed = LONG_BRIEF.strip()
        first = server.task_view(cfg, task_id, max_chars=50)
        self.assertEqual(len(first["output"]["text"]), 50)
        self.assertTrue(first["output"]["truncated"])
        self.assertEqual(first["output"]["total_chars"], len(trimmed))
        rest = server.task_view(cfg, task_id, offset=50, max_chars=50)
        self.assertEqual(rest["output"]["text"], trimmed[50:100])
        self.assertEqual(rest["output"]["offset"], 50)


class ProgressAndOutcome(Base):
    def test_running_task_shows_compact_progress(self):
        os.environ["STUB_SLEEP"] = "4"
        cfg = server.load_config()
        task_id = self.start()["task_id"]
        deadline, view = time.time() + 5, None
        while time.time() < deadline and view is None:
            current = server.task_view(cfg, task_id)
            self.assertEqual(current["status"], "running")
            self.assertEqual(current["action_required"], "keep_polling")
            if "progress" in current:
                view = current
            time.sleep(0.1)
        self.assertIsNotNone(view)
        self.assertEqual(view["progress"]["tool_calls"], 2)
        self.assertEqual(view["progress"]["permission_denials"], 0)
        self.assertEqual(view["progress"]["recent"], ["Read: server.py", "Edit: server.py"])
        self.assertNotIn("recent_tools", view["progress"])
        self.assertIn("2 tool calls", view["next"])
        self.assertEqual(self.wait_finished(task_id)["status"], "done")

    def test_without_event_stream_there_is_no_progress(self):
        os.environ.update(STUB_EVENTS="0", STUB_SLEEP="2")
        task_id = self.start()["task_id"]
        self.assertNotIn("progress", self.running_view(task_id))
        self.assertEqual(self.wait_finished(task_id)["status"], "done")

    def test_status_lines_choose_the_outcome_and_action(self):
        os.environ["STUB_OUTCOME"] = "Partial"
        view = self.wait_finished(self.start()["task_id"])
        self.assertEqual(view["status"], "done")
        self.assertEqual(view["outcome"], "partial")
        self.assertEqual(view["action_required"], "respond_or_escalate")
        self.assertIn("resume_task", view["next"])

        os.environ["STUB_OUTCOME"] = "**blocked**"
        blocked = self.wait_finished(self.start()["task_id"])
        self.assertEqual(blocked["outcome"], "blocked")
        self.assertEqual(blocked["action_required"], "respond_or_escalate")

        os.environ["STUB_OUTCOME"] = "needs_input"
        asked = self.wait_finished(self.start()["task_id"])
        self.assertEqual(asked["outcome"], "needs_input")
        self.assertEqual(asked["action_required"], "respond_or_escalate")

    def test_permission_denials_require_a_response(self):
        view = self.wait_finished(self.start(role="denied")["task_id"])
        self.assertEqual(view["status"], "done")
        self.assertEqual(view["permission_denials"]["count"], 1)
        self.assertEqual(view["action_required"], "respond_or_escalate")


class Worktree(Base):
    def test_creates_a_real_detached_worktree_and_runs_there(self):
        repo = self._init_git_repo("repo")
        started = self.start(cwd=str(repo), worktree=True, worktree_name="fix-auth")
        self.assertEqual(started["status"], "running")
        self.assertEqual(started["worktree"], True)
        self.assertEqual(started["worktree_name"], "fix-auth")
        worktree_path = Path(started["worktree_path"])
        self.assertIn("fix-auth", str(worktree_path))
        self.assertTrue((worktree_path / ".git").is_file())
        self.assertEqual(self.meta(started["task_id"])["run_cwd"], str(worktree_path))
        self.assertEqual(self.meta(started["task_id"])["cwd"], str(repo))
        view = self.wait_finished(started["task_id"])
        self.assertEqual(view["status"], "done")
        self.assertEqual(view["worktree"], True)
        self.assertEqual(view["worktree_path"], str(worktree_path))
        self.assertEqual(Path(self.stub_args(started["task_id"])["cwd"]).resolve(), worktree_path.resolve())
        self.assertTrue(worktree_path.is_dir(), "worktrees must not be auto-deleted")

    def test_status_reports_worktree_path_while_running(self):
        repo = self._init_git_repo("repo")
        os.environ["STUB_SLEEP"] = "2"
        started = self.start(cwd=str(repo), worktree=True)
        self.assertIn("lane-", started["worktree_path"])
        view = self.running_view(started["task_id"])
        self.assertEqual(view["worktree_path"], started["worktree_path"])
        self.assertEqual(self.wait_finished(started["task_id"])["status"], "done")

    def test_parallel_worktrees_do_not_block_each_other(self):
        repo = self._init_git_repo("repo")
        os.environ["STUB_SLEEP"] = "2"
        first = self.start(cwd=str(repo), worktree=True, worktree_name="one")
        second = self.start(cwd=str(repo), worktree=True, worktree_name="two")
        self.assertNotEqual(first["worktree_path"], second["worktree_path"])
        self.assertEqual(self.wait_finished(first["task_id"])["status"], "done")
        self.assertEqual(self.wait_finished(second["task_id"])["status"], "done")

    def test_omitting_worktree_keeps_the_old_shape(self):
        task_id = self.start()["task_id"]
        self.assertNotIn("worktree", self.meta(task_id))
        self.wait_finished(task_id)
        view = server.task_view(server.load_config(), task_id)
        for key in ("worktree", "worktree_name", "worktree_path"):
            self.assertNotIn(key, view)

    def test_worktree_name_is_validated(self):
        for bad in ("../escape", "a/b", "wt name"):
            with self.assertRaisesRegex(server.Refused, "letters, digits"):
                self.start(worktree=True, worktree_name=bad)
        with self.assertRaisesRegex(server.Refused, "worktree_name requires worktree"):
            self.start(worktree_name="solo")

    def test_worktree_requires_a_git_repo(self):
        # TMP_ROOT sits inside this project's checkout; use a sibling under $HOME instead.
        nogit = Path(tempfile.mkdtemp(prefix="gdm-nogit-", dir=Path.home()))
        try:
            self.save_config(allowed_dirs=[str(self.work), str(nogit)])
            with self.assertRaisesRegex(server.Refused, "inside a git repository"):
                self.start(cwd=str(nogit), worktree=True)
        finally:
            shutil.rmtree(nogit, ignore_errors=True)


class ResumeAndCancel(Base):
    def test_resume_after_done_timeout_and_failed(self):
        first = self.start()["task_id"]
        self.wait_finished(first)
        second = self.start(brief="## Goal\nrefine it", resume_task=first)
        self.assertEqual(second["session_id"], self.meta(first)["session_id"])
        self.wait_finished(second["task_id"])
        self.assertEqual(self.stub_args(second["task_id"])["resume"], self.meta(first)["session_id"])

        timed = self.start(role="hang", timeout_seconds=1)["task_id"]
        self.assertEqual(self.wait_finished(timed, timeout=15)["status"], "timeout")
        resumed = self.start(resume_task=timed)
        self.wait_finished(resumed["task_id"])
        self.assertEqual(self.stub_args(resumed["task_id"])["resume"], self.meta(timed)["session_id"])

    def test_cancel_stops_children_and_frees_lock(self):
        task_id = self.start(role="hang")["task_id"]
        grandchild = self.eventually(lambda: self.grandchild(task_id), message="grandchild not spawned")
        res = server.delegate_cancel(task_id=task_id)
        self.assertEqual((res["status"], res["outcome"], res["cancelled"]), ("cancelled", "cancelled", True))
        self.eventually(lambda: not server.pid_alive(grandchild), message="grandchild survived cancel")
        again = server.delegate_cancel(task_id=task_id)
        self.assertEqual((again["status"], again["outcome"], again["cancelled"]), ("cancelled", "already_terminal", False))
        # Directory lock is released immediately.
        followup = self.start()
        self.assertEqual(self.wait_finished(followup["task_id"])["status"], "done")


class GuardrailsAndGit(Base):
    def test_roles_and_allowlist_and_symlinks_enforced(self):
        with self.assertRaisesRegex(server.Refused, "not open to Gemini"):
            self.start(role="scout")
        with self.assertRaisesRegex(server.Refused, "outside the directories open"):
            self.start(cwd=str(self.outside))
        os.symlink(self.outside, self.work / "escape")
        with self.assertRaisesRegex(server.Refused, "outside the directories open"):
            self.start(cwd=str(self.work / "escape"))

    def test_repo_lock_blocks_subdir_but_allows_separate_worktree(self):
        os.environ["STUB_SLEEP"] = "3"
        repo = self._init_git_repo("repo")
        sub = repo / "sub"
        sub.mkdir()
        wt = repo / ".trees" / "wt1"
        subprocess.run(["git", "-C", str(repo), "worktree", "add", "-b", "wt1", str(wt)], check=True, capture_output=True)

        first = self.start(cwd=str(repo))
        with self.assertRaisesRegex(server.Refused, "already running in"):
            self.start(cwd=str(sub))
        second = self.start(cwd=str(wt))
        self.assertEqual(self.wait_finished(first["task_id"])["status"], "done")
        self.assertEqual(self.wait_finished(second["task_id"])["status"], "done")

    def test_git_changes_captured_on_completion(self):
        repo = self._init_git_repo("changes-repo")
        (repo / "README.md").write_text("hello\nworld\n", encoding="utf-8")
        view = self.wait_finished(self.start(cwd=str(repo))["task_id"])
        self.assertEqual(view["status"], "done")
        self.assertIn("changes", view)
        self.assertGreaterEqual(view["changes"]["dirty_count"], 1)
        self.assertIn("README.md", view["changes"]["diff_stat"])

    def test_concurrent_update_meta_and_recovery(self):
        path = self.state / ORPHAN
        path.mkdir(parents=True)
        server.write_meta(
            path,
            {
                "role": "coder",
                "title": "orphan",
                "cwd": str(self.work),
                "status": "running",
                "created_at": time.time(),
                "started_at": time.time(),
                "timeout_seconds": 60,
                "pid": os.getpid(),
            },
        )
        errors = []

        def worker(idx):
            try:
                for j in range(10):
                    server.update_meta(path, **{f"k_{idx}_{j}": j})
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])

        dead = subprocess.Popen(["/usr/bin/true"])
        dead.wait()
        server.update_meta(path, pid=dead.pid)
        self.assertEqual(server.task_view(server.load_config(), ORPHAN)["status"], "lost")


class ToolsAndConfig(Base):
    def test_five_tools_registered_with_expected_annotations(self):
        tools = asyncio.run(server.server.list_tools())
        self.assertEqual(
            [tool.name for tool in tools],
            ["local_exec", "delegate_start", "delegate_check", "delegate_list", "delegate_cancel"],
        )
        wire = [tool.annotations.model_dump(by_alias=True, exclude_none=True) for tool in tools]
        self.assertEqual(wire[0]["destructiveHint"], False)
        self.assertEqual(wire[1]["destructiveHint"], False)
        self.assertEqual(wire[2]["readOnlyHint"], True)
        self.assertEqual(wire[3]["readOnlyHint"], True)
        self.assertEqual(wire[4]["destructiveHint"], True)
        start_props = tools[1].input_schema["properties"]
        self.assertEqual(
            set(start_props.keys()),
            {"role", "title", "brief", "cwd", "timeout_seconds", "resume_task", "worktree", "worktree_name"},
        )

    def test_check_config_validates_the_claude_cli_and_roles(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(server.check_config(), 0)
        shown, _ = json.JSONDecoder().raw_decode(out.getvalue())
        self.assertEqual(set(shown["resolved_roles"]), {"coder", "fail", "hang", "denied"})
        self.assertEqual(shown["claude_bin"], str(HERE / "stub_claude.sh"))
        self.assertIn("stub-claude", shown["claude_version"])
        self.assertEqual(shown["resolved_roles"]["coder"]["permission_mode"], "acceptEdits")
        self.assertEqual(shown["resolved_roles"]["hang"]["model"], "stub-hang")

        self.save_config(claude_bin="/nonexistent/claude")
        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            self.assertEqual(server.check_config(), 2)
        self.assertIn("not found", err.getvalue())

    def test_scout_defaults_to_read_only(self):
        self.save_config(allowed_roles=["coder", "scout"])
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(server.check_config(), 0)
        shown, _ = json.JSONDecoder().raw_decode(out.getvalue())
        self.assertEqual(shown["resolved_roles"]["scout"]["permission_mode"], "plan")
        self.assertNotIn("Edit", shown["resolved_roles"]["scout"]["allowed_tools"])

    def test_default_env_validation_and_propagation(self):
        self.save_config(default_env={"GDM_TEST_FALLBACK": "from_cfg"})
        os.environ.pop("GDM_TEST_FALLBACK", None)
        res = server.local_exec(command="echo $GDM_TEST_FALLBACK", cwd=str(self.work))
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["stdout"].strip(), "from_cfg")

        os.environ["GDM_TEST_FALLBACK"] = "from_os"
        try:
            res2 = server.local_exec(command="echo $GDM_TEST_FALLBACK", cwd=str(self.work))
            self.assertEqual(res2["stdout"].strip(), "from_os")
        finally:
            os.environ.pop("GDM_TEST_FALLBACK", None)

        task_id = self.start()["task_id"]
        self.assertEqual(self.meta(task_id)["default_env"], {"GDM_TEST_FALLBACK": "from_cfg"})
        self.assertEqual(self.wait_finished(task_id)["status"], "done")

        self.cfg_path.write_text(json.dumps({**self.cfg, "default_env": {"BAD": 123}}), encoding="utf-8")
        refused = server.delegate_start(role="coder", title="x", brief="b", cwd=str(self.work))
        self.assertEqual(refused["status"], "refused")
        self.assertIn("default_env", refused["reason"])


if __name__ == "__main__":
    unittest.main()
