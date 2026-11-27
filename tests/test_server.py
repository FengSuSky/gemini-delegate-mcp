"""Guardrail and lifecycle tests for server.py, driven through a stub delegate.

Run:  .venv/bin/python -m unittest discover -s tests -v
"""

import faulthandler
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

# A deadlock must fail with a stack dump, not block the run forever.
faulthandler.dump_traceback_later(150, exit=True)

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

import server  # noqa: E402

TMP_ROOT = HERE / ".tmp"  # under $HOME: delegation outside it is refused by design
LONG_BRIEF = "line\n" * 400


class Base(unittest.TestCase):
    def setUp(self):
        TMP_ROOT.mkdir(exist_ok=True)
        self.root = Path(tempfile.mkdtemp(prefix="case-", dir=TMP_ROOT))
        self.work = self.root / "work"
        self.work.mkdir()
        self.outside = self.root / "outside"
        self.outside.mkdir()
        self.state = self.root / "state"
        self.status_dir = self.root / "status"
        self.cfg_path = self.root / "config.json"
        self.cfg = {
            "allowed_dirs": [str(self.work)],
            # "fail" and "hang" are stub-only roles; the real script rejects them.
            "allowed_roles": ["coder", "fail", "hang"],
            "max_concurrent": 2,
            "min_timeout_seconds": 1,
            "default_timeout_seconds": 60,
            "max_timeout_seconds": 120,
            "max_brief_chars": 20000,
            "allow_fallback": False,
            "keep_session": True,
            "retention_days": 14,
            "login_shell": False,
            "run_delegate": str(HERE / "stub_delegate.sh"),
            "state_dir": str(self.state),
        }
        self.save_config()
        self.saved_env = {
            key: os.environ.get(key) for key in ("GDM_CONFIG", "STUB_SLEEP", "GEMINI_DELEGATE_STATUS_DIR")
        }
        self.started = []
        os.environ["GDM_CONFIG"] = str(self.cfg_path)
        os.environ["GEMINI_DELEGATE_STATUS_DIR"] = str(self.status_dir)

    def tearDown(self):
        try:
            # Wait with this test's own config: restore the env only afterwards, or
            # load_config() would point at the real state dir and every test would
            # idle for the full deadline.
            deadline = time.time() + 20
            while time.time() < deadline:
                try:
                    cfg = server.load_config()
                except Exception:  # a test may deliberately corrupt its config
                    break
                running = [
                    meta
                    for path, meta in server.task_dirs(cfg)
                    if path.name in self.started and server.refresh(path, meta).get("status") == "running"
                ]
                if not running:
                    break
                time.sleep(0.2)
        finally:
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
        started = server.start_task(**request)
        self.started.append(started["task_id"])
        return started

    def wait_finished(self, task_id, timeout=30):
        cfg = server.load_config()
        deadline = time.time() + timeout
        while time.time() < deadline:
            view = server.task_view(cfg, task_id)
            if view["status"] != "running":
                return view
            time.sleep(0.2)
        self.fail(f"{task_id} is still running")

    def stub_args(self, task_id):
        """The command line the stub was given, as a dict."""
        text = (self.state / task_id / "stub-args.txt").read_text(encoding="utf-8")
        return dict(line.split("=", 1) for line in text.splitlines())


class StartAndCheck(Base):
    def test_start_returns_at_once_and_check_reports_the_result(self):
        started_at = time.time()
        started = self.start()
        self.assertLess(time.time() - started_at, 3)
        self.assertEqual(started["status"], "running")
        self.assertEqual(started["target"]["harness"], "stub")
        self.assertTrue(server.TASK_ID_RE.match(started["task_id"]))

        view = self.wait_finished(started["task_id"])
        self.assertEqual(view["status"], "done")
        self.assertEqual(view["exit_code"], 0)
        self.assertEqual(view["session_id"], "stub-session-123")
        self.assertEqual(view["output"]["text"], "## Goal\ndo the thing")
        self.assertFalse(view["output"]["truncated"])

    def test_brief_reaches_the_delegate_verbatim_without_fallback(self):
        brief = "## Goal\nit's \"quoted\" $(not expanded) `no command`\n\n尾行"
        task_id = self.start(brief=brief)["task_id"]
        view = self.wait_finished(task_id)
        self.assertEqual(view["output"]["text"], brief)
        args = self.stub_args(task_id)
        self.assertEqual(args["fallback"], "none")
        self.assertEqual(args["keep"], "1")
        self.assertEqual(args["resume"], "")
        self.assertEqual(args["test_cmd"], "<unset>")
        self.assertEqual(json.loads((self.state / task_id / "meta.json").read_text())["status"], "done")

    def test_command_prefixes_come_from_the_config_and_nowhere_else(self):
        prefixes = "pytest,node --test,git status"
        self.save_config(test_cmd=prefixes)
        task_id = self.start()["task_id"]
        self.wait_finished(task_id)
        self.assertEqual(self.stub_args(task_id)["test_cmd"], prefixes)
        with self.assertRaises(TypeError):  # the model has no way to widen its own permissions
            self.start(test_cmd="rm,git push")
        self.cfg_path.write_text(json.dumps({**self.cfg, "test_cmd": ["ls"]}), encoding="utf-8")
        refused = server.delegate_start(role="coder", title="x", brief="b", cwd=str(self.work))
        self.assertEqual(refused["status"], "refused")
        self.assertIn("test_cmd must be a single line", refused["reason"])

    def test_fallback_flag_follows_the_config(self):
        self.save_config(allow_fallback=True)
        task_id = self.start()["task_id"]
        self.wait_finished(task_id)
        self.assertEqual(self.stub_args(task_id)["fallback"], "<unset>")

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

    def test_failure_report_surfaces_each_attempt(self):
        task_id = self.start(role="fail")["task_id"]
        view = self.wait_finished(task_id)
        self.assertEqual(view["status"], "failed")
        self.assertEqual(view["exit_code"], 1)
        self.assertEqual(view["failed"]["attempts"][0]["reason"], "quota or API error: 429")
        self.assertIn("Every channel failed", view["failed"]["next"])

    def test_a_task_past_its_deadline_is_stopped_with_its_children(self):
        task_id = self.start(role="hang", timeout_seconds=1)["task_id"]
        view = self.wait_finished(task_id, timeout=15)
        self.assertEqual(view["status"], "timeout")
        self.assertNotIn("sleep 3007", subprocess.run(["pgrep", "-fl", "sleep 3007"], capture_output=True, text=True).stdout)

    def test_output_is_paged(self):
        task_id = self.start(brief=LONG_BRIEF)["task_id"]
        self.wait_finished(task_id)
        cfg = server.load_config()
        trimmed = LONG_BRIEF.strip()  # the server drops surrounding whitespace
        first = server.task_view(cfg, task_id, max_chars=50)
        self.assertEqual(len(first["output"]["text"]), 50)
        self.assertTrue(first["output"]["truncated"])
        self.assertEqual(first["output"]["total_chars"], len(trimmed))
        rest = server.task_view(cfg, task_id, offset=50, max_chars=50)
        self.assertEqual(rest["output"]["text"], trimmed[50:100])
        self.assertEqual(rest["output"]["offset"], 50)


class Resume(Base):
    def test_a_finished_task_can_be_continued_in_the_same_directory(self):
        first = self.start()["task_id"]
        self.wait_finished(first)
        second = self.start(brief="## Goal\nand now refine it", resume_task=first)
        self.assertEqual(second["status"], "running")
        self.wait_finished(second["task_id"])
        self.assertEqual(self.stub_args(second["task_id"])["resume"], "stub-session-123")

    def test_resume_is_refused_for_another_directory_an_unfinished_or_an_unknown_task(self):
        first = self.start()["task_id"]
        with self.assertRaisesRegex(server.Refused, "status done"):
            self.start(resume_task=first)
        self.wait_finished(first)
        other = self.root / "other"
        other.mkdir()
        self.save_config(allowed_dirs=[str(self.work), str(other)])
        with self.assertRaisesRegex(server.Refused, "different directory"):
            self.start(cwd=str(other), resume_task=first)
        with self.assertRaisesRegex(server.Refused, "unknown task"):
            self.start(resume_task="20260101T000000Z-00000000")


class Guardrails(Base):
    def test_roles_not_open_to_gemini_are_refused(self):
        with self.assertRaisesRegex(server.Refused, "not open to Gemini"):
            self.start(role="scout")

    def test_directories_outside_the_allowlist_are_refused(self):
        with self.assertRaisesRegex(server.Refused, "outside the directories open"):
            self.start(cwd=str(self.outside))
        with self.assertRaisesRegex(server.Refused, "not an existing directory"):
            self.start(cwd=str(self.root / "missing"))
        with self.assertRaisesRegex(server.Refused, "under your home directory"):
            self.start(cwd="/private/tmp")

    def test_a_symlink_cannot_lead_out_of_the_allowlist(self):
        os.symlink(self.outside, self.work / "escape")
        with self.assertRaisesRegex(server.Refused, "outside the directories open"):
            self.start(cwd=str(self.work / "escape"))
        os.symlink(self.work, self.outside / "backdoor")
        self.assertEqual(server.resolve_cwd(server.load_config(), str(self.outside / "backdoor")), self.work)

    def test_an_empty_allowlist_refuses_every_directory(self):
        self.save_config(allowed_dirs=[])
        with self.assertRaisesRegex(server.Refused, "No directory is open"):
            self.start()

    def test_brief_size_is_bounded(self):
        with self.assertRaisesRegex(server.Refused, "1 to 20000 characters"):
            self.start(brief="   ")
        with self.assertRaisesRegex(server.Refused, "1 to 20000 characters"):
            self.start(brief="x" * 20001)

    def test_only_one_task_per_directory_and_at_most_max_concurrent(self):
        os.environ["STUB_SLEEP"] = "4"
        second_dir, third_dir = self.root / "second", self.root / "third"
        second_dir.mkdir()
        third_dir.mkdir()
        self.save_config(allowed_dirs=[str(self.work), str(second_dir), str(third_dir)], max_concurrent=2)

        first = self.start()
        with self.assertRaisesRegex(server.Refused, "already running in"):
            self.start()
        second = self.start(cwd=str(second_dir))
        with self.assertRaisesRegex(server.Refused, "limit 2"):
            self.start(cwd=str(third_dir))

        self.save_config(max_concurrent=1)
        with self.assertRaisesRegex(server.Refused, "limit 1"):
            self.start(cwd=str(third_dir))

        self.assertEqual(self.wait_finished(first["task_id"])["status"], "done")
        self.assertEqual(self.wait_finished(second["task_id"])["status"], "done")
        self.assertEqual(self.wait_finished(self.start(cwd=str(third_dir))["task_id"])["status"], "done")

    def test_subdirectory_of_a_running_git_repo_is_refused_but_worktree_is_allowed(self):
        os.environ["STUB_SLEEP"] = "3"
        repo = self.work / "repo"
        sub = repo / "sub"
        sub.mkdir(parents=True)
        subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
        (sub / "a.txt").write_text("hi\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)

        wt = repo / ".trees" / "wt1"
        subprocess.run(
            ["git", "-C", str(repo), "worktree", "add", "-b", "wt1", str(wt)],
            check=True,
            capture_output=True,
        )

        first = self.start(cwd=str(repo))
        with self.assertRaisesRegex(server.Refused, "already running in"):
            self.start(cwd=str(sub))
        # A separate git worktree has its own toplevel, so it can run concurrently.
        second = self.start(cwd=str(wt))
        self.assertEqual(self.wait_finished(first["task_id"])["status"], "done")
        self.assertEqual(self.wait_finished(second["task_id"])["status"], "done")

    def test_malformed_or_unknown_task_ids_are_refused(self):
        for bad in ("../", "../../etc", "not-a-task", "20260101T000000Z-zzzzzzzz", ""):
            with self.assertRaises(server.Refused):
                server.task_view(server.load_config(), bad)
        with self.assertRaisesRegex(server.Refused, "unknown task"):
            server.task_view(server.load_config(), "20260101T000000Z-00000000")


class Recovery(Base):
    def test_a_dead_runner_is_reported_as_lost(self):
        dead = subprocess.Popen(["/usr/bin/true"])
        dead.wait()
        self.write_task(pid=dead.pid)
        self.assertEqual(server.task_view(server.load_config(), "20260101T000000Z-00000000")["status"], "lost")

    def test_a_runner_past_its_deadline_is_reported_as_lost_even_if_alive(self):
        self.write_task(pid=os.getpid(), started_days_ago=1)
        view = server.task_view(server.load_config(), "20260101T000000Z-00000000")
        self.assertEqual(view["status"], "lost")
        self.assertIn("outcome is unknown", view["error"])

    def test_startup_grace_period_avoids_marking_brand_new_task_without_pid_as_lost(self):
        self.write_task(pid=None, started_days_ago=0)
        view = server.task_view(server.load_config(), "20260101T000000Z-00000000")
        self.assertEqual(view["status"], "running")

    def test_concurrent_update_meta_calls_do_not_clobber_fields(self):
        import threading

        self.write_task(pid=os.getpid())
        path = self.state / "20260101T000000Z-00000000"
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
        meta = server.read_meta(path)
        for i in range(4):
            for j in range(10):
                self.assertEqual(meta.get(f"k_{i}_{j}"), j)

    def write_task(self, pid, started_days_ago=0):
        path = self.state / "20260101T000000Z-00000000"
        path.mkdir(parents=True)
        server.write_meta(
            path,
            {
                "role": "coder",
                "title": "orphan",
                "cwd": str(self.work),
                "status": "running",
                "created_at": time.time(),
                "started_at": time.time() - started_days_ago * 86400,
                "timeout_seconds": 60,
                "pid": pid,
            },
        )

    def test_list_is_newest_first_and_prunes_old_finished_tasks(self):
        old = self.state / "20250101T000000Z-00000000"
        old.mkdir(parents=True)
        server.write_meta(old, {"status": "done", "created_at": time.time() - 3 * 86400, "started_at": time.time() - 3 * 86400})
        first = self.start()["task_id"]
        self.wait_finished(first)
        second = self.start()["task_id"]
        self.wait_finished(second)
        self.save_config(retention_days=1)
        tasks = server.delegate_list(limit=5)["tasks"]
        self.assertEqual([task["task_id"] for task in tasks], [second, first])
        self.assertFalse(old.exists())


class CompletionMarkers(Base):
    """Each terminal state leaves one status word under the status dir for the main session."""

    def assert_marker(self, task_id, status):
        marker = self.status_dir / f"{task_id}.done"
        deadline = time.time() + 10
        while time.time() < deadline and not marker.is_file():
            time.sleep(0.05)
        self.assertTrue(marker.is_file(), f"no completion marker for {task_id}")
        self.assertEqual(marker.read_text(encoding="utf-8"), status)
        self.assertEqual(marker.stat().st_mode & 0o777, 0o644)
        leftovers = [path.name for path in self.status_dir.iterdir() if path.name.endswith(".tmp")]
        self.assertEqual(leftovers, [])

    def test_done_and_failed_tasks_write_a_marker(self):
        done = self.start()["task_id"]
        self.wait_finished(done)
        self.assert_marker(done, "done")
        failed = self.start(role="fail")["task_id"]
        self.wait_finished(failed)
        self.assert_marker(failed, "failed")

    def test_cancelling_a_running_task_writes_cancelled(self):
        task_id = self.start(role="hang", timeout_seconds=60)["task_id"]
        time.sleep(0.6)
        self.assertEqual(server.delegate_cancel(task_id=task_id)["status"], "cancelled")
        self.assert_marker(task_id, "cancelled")

    def test_a_lost_task_writes_lost(self):
        dead = subprocess.Popen(["/usr/bin/true"])
        dead.wait()
        task_id = self.write_running_task(pid=dead.pid)
        self.assertEqual(server.task_view(server.load_config(), task_id)["status"], "lost")
        self.assert_marker(task_id, "lost")

    def test_pruning_removes_the_marker(self):
        task_id = "20250101T000000Z-00000000"
        path = self.state / task_id
        path.mkdir(parents=True)
        old = time.time() - 3 * 86400
        server.write_meta(path, {"status": "done", "created_at": old, "started_at": old})
        server.write_done_marker(task_id, "done")
        self.save_config(retention_days=1)
        server.delegate_list(limit=50)
        self.assertFalse(path.exists())
        self.assertFalse((self.status_dir / f"{task_id}.done").exists())

    def test_marker_io_errors_do_not_break_the_task(self):
        blocker = self.root / "blocker"
        blocker.write_text("not a directory", encoding="utf-8")
        os.environ["GEMINI_DELEGATE_STATUS_DIR"] = str(blocker / "status")
        server.write_done_marker("20260101T000000Z-00000000", "done")
        server.remove_done_marker("20260101T000000Z-00000000")
        task_id = self.start()["task_id"]
        self.assertEqual(self.wait_finished(task_id)["status"], "done")

    def write_running_task(self, pid):
        task_id = "20260101T000000Z-00000000"
        path = self.state / task_id
        path.mkdir(parents=True)
        now = time.time()
        server.write_meta(
            path,
            {
                "role": "coder",
                "title": "orphan",
                "cwd": str(self.work),
                "status": "running",
                "created_at": now,
                "started_at": now,
                "timeout_seconds": 60,
                "pid": pid,
            },
        )
        return task_id


class Tools(Base):
    """The MCP entry points: a refusal must come back as a result, never as an error."""

    def test_refusals_are_returned_as_results(self):
        refused = server.delegate_start(role="scout", title="x", brief="b", cwd=str(self.work))
        self.assertEqual(refused["status"], "refused")
        self.assertIn("not open to Gemini", refused["reason"])
        for task_id, reason in (("20260101T000000Z-00000000", "unknown task"), ("../../etc", "is not a task id")):
            refused = server.delegate_check(task_id=task_id, wait_seconds=0, offset=0, max_chars=100)
            self.assertEqual(refused["status"], "refused")
            self.assertIn(reason, refused["reason"])
        self.cfg_path.write_text("{not json", encoding="utf-8")
        broken = server.delegate_list()
        self.assertEqual(broken["status"], "refused")
        self.assertIn("not valid JSON", broken["reason"])

    def test_the_target_names_the_model_and_endpoint_that_really_run(self):
        settings = self.root / "settings.json"
        settings.write_text(
            json.dumps(
                {
                    "env": {
                        "ANTHROPIC_BASE_URL": "https://open.bigmodel.cn/api/anthropic",
                        "ANTHROPIC_DEFAULT_SONNET_MODEL": "glm-5.3-flash[1m]",
                        "ANTHROPIC_AUTH_TOKEN": "secret-token",
                    }
                }
            )
        )
        alias = {"harness": "claude", "model": "sonnet", "mode": "default", "base_url": ""}
        mapped = server.effective_target(alias, settings)
        self.assertEqual(
            mapped,
            {
                **alias,
                "model": "glm-5.3-flash[1m]",
                "requested_model": "sonnet",
                "endpoint_host": "open.bigmodel.cn",
            },
        )
        self.assertNotIn("secret-token", json.dumps(mapped))

        own = server.effective_target({**alias, "model": "glm", "base_url": "https://api.deepseek.com/anthropic"}, settings)
        self.assertEqual((own["model"], own["endpoint_host"]), ("glm", "api.deepseek.com"))

        other = {"harness": "agy", "model": "gemini-4-hydrogen-low", "mode": "default", "base_url": ""}
        self.assertEqual(server.effective_target(other, settings), other)
        broken_file = self.root / "not-json.json"
        broken_file.write_text("{not json", encoding="utf-8")
        for unreadable in (self.root / "missing.json", broken_file):
            plain = server.effective_target(alias, unreadable)
            self.assertEqual((plain["model"], "endpoint_host" in plain), ("sonnet", False))

    def test_check_config_prints_the_allowlist_and_the_registration_command(self):
        import contextlib
        import io

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(server.check_config(), 0)
        self.assertIn(str(self.work), out.getvalue())
        self.assertIn(str(server.BASE_DIR / "server.py"), out.getvalue())

        self.cfg_path.write_text(json.dumps({**self.cfg, "allowed_roles": "coder"}), encoding="utf-8")
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(server.check_config(), 2)
        refused = server.delegate_start(role="coder", title="x", brief="b", cwd=str(self.work))
        self.assertEqual(refused["status"], "refused")
        self.assertIn("must be a list of strings", refused["reason"])

    def test_a_crash_is_reported_without_losing_the_call(self):
        original = server.load_config
        server.load_config = lambda: (_ for _ in ()).throw(RuntimeError("boom"))
        try:
            crashed = server.delegate_list()
        finally:
            server.load_config = original
        self.assertEqual(crashed["status"], "refused")
        self.assertIn("boom", crashed["reason"])

    def test_check_waits_for_a_running_task_only_as_long_as_asked(self):
        os.environ["STUB_SLEEP"] = "3"
        task_id = self.start()["task_id"]
        began = time.time()
        early = server.wait_for_task(task_id, wait_seconds=1, offset=0, max_chars=100)
        waited = time.time() - began
        self.assertEqual(early["status"], "running")
        self.assertGreaterEqual(waited, 1.0)
        self.assertLess(waited, 2.5)
        done = server.wait_for_task(task_id, wait_seconds=10, offset=0, max_chars=100)
        self.assertEqual(done["status"], "done")
        began = time.time()
        again = server.wait_for_task(task_id, wait_seconds=25, offset=0, max_chars=100)
        self.assertEqual(again["status"], "done")
        self.assertLess(time.time() - began, 1)


class HarnessUpgrades(Base):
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

    def test_cancel_stops_a_running_task_and_frees_the_directory_lock(self):
        task_id = self.start(role="hang", timeout_seconds=60)["task_id"]
        time.sleep(0.6)
        cancelled = server.delegate_cancel(task_id=task_id)
        self.assertEqual(cancelled["status"], "cancelled")
        self.assertTrue(cancelled["cancelled"])
        view = server.task_view(server.load_config(), task_id)
        self.assertEqual(view["status"], "cancelled")
        self.assertIn("cancelled", view["next"].lower())
        # Cancelling an already-finished task is idempotent and non-destructive.
        again = server.delegate_cancel(task_id=task_id)
        self.assertEqual(again["status"], "cancelled")
        self.assertFalse(again["cancelled"])
        # Directory lock is freed immediately.
        followup = self.start()
        self.assertEqual(self.wait_finished(followup["task_id"])["status"], "done")

    def test_git_changes_summary_is_captured_on_completion(self):
        repo = self._init_git_repo("changes-repo")
        (repo / "README.md").write_text("hello\nworld\n", encoding="utf-8")
        task_id = self.start(cwd=str(repo))["task_id"]
        view = self.wait_finished(task_id)
        self.assertEqual(view["status"], "done")
        self.assertIn("changes", view)
        self.assertEqual(view["changes"]["commits_made"], 0)
        self.assertGreaterEqual(view["changes"]["dirty_count"], 1)
        self.assertIn("README.md", view["changes"]["diff_stat"])

    def test_worktree_mode_creates_isolated_branch_and_allows_parallel_runs(self):
        os.environ["STUB_SLEEP"] = "2"
        repo = self._init_git_repo("wt-repo")
        first = self.start(cwd=str(repo), worktree=True)
        second = self.start(cwd=str(repo), worktree=True)
        self.assertIn("worktree", first)
        self.assertNotEqual(first["cwd"], str(repo))
        self.assertTrue(Path(first["cwd"]).is_dir())
        self.assertNotEqual(first["worktree"]["branch"], second["worktree"]["branch"])
        self.assertEqual(self.wait_finished(first["task_id"])["status"], "done")
        self.assertEqual(self.wait_finished(second["task_id"])["status"], "done")
        # Cannot combine worktree=True with resume_task.
        with self.assertRaisesRegex(server.Refused, "Cannot combine worktree"):
            self.start(cwd=str(repo), resume_task=first["task_id"], worktree=True)
        # Non-git directory refuses worktree=True.
        non_git = self.work / "plain"
        non_git.mkdir()
        with self.assertRaisesRegex(server.Refused, "requires cwd to be inside a git repository"):
            self.start(cwd=str(non_git), worktree=True)

    def test_live_event_progress_and_permission_denial_warning(self):
        task_id = "20260101T000000Z-abcdef01"
        path = self.state / task_id
        path.mkdir(parents=True)
        server.write_meta(
            path,
            {
                "role": "coder",
                "title": "live",
                "cwd": str(self.work),
                "status": "running",
                "created_at": time.time(),
                "started_at": time.time(),
                "timeout_seconds": 60,
                "pid": os.getpid(),
            },
        )
        (path / "out.json.events.jsonl").write_text(
            "\n".join(
                [
                    json.dumps(
                        {
                            "type": "assistant",
                            "message": {
                                "content": [
                                    {"type": "text", "text": "Running tests now."},
                                    {
                                        "type": "tool_use",
                                        "name": "Bash",
                                        "input": {"command": ".venv/bin/python -m unittest", "description": "Run tests"},
                                    },
                                ]
                            },
                        }
                    ),
                    json.dumps({"type": "system", "subtype": "permission_denied", "tool_name": "Bash"}),
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        view = server.task_view(server.load_config(), task_id)
        self.assertEqual(view["progress"]["tool_calls"], 1)
        self.assertEqual(view["progress"]["permission_denials"], 1)
        self.assertIn("Bash: Run tests", view["progress"]["recent_tools"])
        self.assertEqual(view["progress"]["last_message"], "Running tests now.")

        # When done with permission_denials, next warns and includes samples.
        server.update_meta(path, status="done", exit_code=0, finished_at=time.time())
        (path / "out.json").write_text(
            json.dumps(
                {
                    "result": "blocked",
                    "permission_denials": [
                        {"tool_name": "Bash", "tool_input": {"command": ".venv/bin/python -m unittest"}}
                    ],
                }
            ),
            encoding="utf-8",
        )
        done = server.task_view(server.load_config(), task_id)
        self.assertEqual(done["permission_denials"]["count"], 1)
        self.assertIn("Bash: .venv/bin/python -m unittest", done["permission_denials"]["samples"])
        self.assertIn("permission denial", done["next"])


if __name__ == "__main__":
    unittest.main()
