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
        self.saved_env = {key: os.environ.get(key) for key in ("GDM_CONFIG", "STUB_SLEEP")}
        os.environ["GDM_CONFIG"] = str(self.cfg_path)

    def tearDown(self):
        # This test's own store only: load_config() may be broken by the test, or point at the real tasks.
        deadline = time.time() + 20
        while server.running_tasks({"state_dir": self.state}) and time.time() < deadline:
            time.sleep(0.2)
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


class ParseOutput(unittest.TestCase):
    """The harness result JSON read directly: a diagnostic must not be dropped on the way out."""

    def parse(self, payload):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            (path / "out.json").write_text(json.dumps(payload), encoding="utf-8")
            return server.parse_output(path)

    def test_terminal_reason_and_errors_are_surfaced(self):
        # is_error can still be false: the reason lives only in these two keys.
        errors = ["[claude-code:unrecognized_model] glm-x is not in the built-in price table"]
        text, info = self.parse(
            {
                "type": "result",
                "subtype": "success",
                "is_error": False,
                "terminal_reason": "error",
                "errors": errors,
                "num_turns": 1,
                "session_id": "stub-session-123",
                "result": "## Goal\ndo the thing",
            }
        )
        self.assertEqual(text, "## Goal\ndo the thing")
        self.assertFalse(info["is_error"])
        self.assertEqual(info["terminal_reason"], "error")
        self.assertEqual(info["errors"], errors)

    def test_keys_the_harness_did_not_send_are_not_invented(self):
        _, info = self.parse({"type": "result", "subtype": "success", "is_error": False, "result": "ok"})
        self.assertEqual(info, {"subtype": "success", "is_error": False})


if __name__ == "__main__":
    unittest.main()
