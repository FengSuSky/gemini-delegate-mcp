"""Guardrail and lifecycle tests for server.py, driven through a stub delegate.

Run:  .venv/bin/python -m unittest discover -s tests -v
"""

import asyncio
import faulthandler
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from pathlib import Path

# A deadlock must fail with a stack dump, not block the run forever.
faulthandler.dump_traceback_later(300, exit=True)

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

import server  # noqa: E402

TMP_ROOT = HERE / ".tmp"  # under $HOME: delegation outside it is refused by design
LONG_BRIEF = "line\n" * 400
ORPHAN = "20260101T000000Z-00000000"
ENV_KEYS = (
    "GDM_CONFIG",
    "GDM_STATUS_DIR",
    "GEMINI_DELEGATE_STATUS_DIR",
    "STUB_SLEEP",
    "STUB_OUTCOME",
    "STUB_EVENTS",
    "STUB_OMIT_FLAGS",
)
# What the stub's event stream adds up to: two whole tool calls, a text block before each, and a
# third line that is still being written.
EXPECTED_PROGRESS = [
    {"type": "text", "text": "Reading the code before changing anything."},
    {"type": "tool_use", "name": "Read", "target": "server.py"},
    {"type": "text", "text": "Now the change itself."},
    {"type": "tool_use", "name": "Edit", "target": "server.py"},
]


class Base(unittest.TestCase):
    def setUp(self):
        TMP_ROOT.mkdir(exist_ok=True)
        self.root = Path(tempfile.mkdtemp(prefix="case-", dir=TMP_ROOT))
        self.work = self.root / "work"
        self.work.mkdir()
        self.outside = self.root / "outside"
        self.outside.mkdir()
        self.state = self.root / "state"
        self.status = self.root / "status"  # the .done markers land here instead of /tmp
        self.status_dir = self.status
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
        self.saved_env = {key: os.environ.get(key) for key in ENV_KEYS}
        os.environ["GDM_CONFIG"] = str(self.cfg_path)
        os.environ["GDM_STATUS_DIR"] = str(self.status)
        for key in ENV_KEYS[2:]:
            os.environ.pop(key, None)

    def tearDown(self):
        # This test's own store only: load_config() may be broken by the test, or point at the real tasks.
        for path, meta in server.task_dirs({"state_dir": self.state}):
            if meta.get("status") == "running":  # a failed test must not leave a delegate sleeping on
                for key in ("child_pid", "pid"):
                    server.terminate_group(meta.get(key), lambda pid=meta.get(key): server.process_gone(pid))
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

    def wait_finished(self, task_id, timeout=30, marker=True):
        """The final view, taken once the runner has also left its marker and usage line behind
        (both follow the status change by a heartbeat)."""
        cfg = server.load_config()
        deadline = time.time() + timeout
        while time.time() < deadline:
            view = server.task_view(cfg, task_id)
            if view["status"] != "running" and self.usage_for(task_id) and (not marker or self.marker(task_id).is_file()):
                return view
            time.sleep(0.1)
        self.fail(f"{task_id} did not finish cleanly")

    def running_view(self, task_id, timeout=10):
        """A view taken once the delegate has been launched, while the task is still running."""
        cfg = server.load_config()
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.meta(task_id).get("child_pid"):
                view = server.task_view(cfg, task_id)
                self.assertEqual(view["status"], "running", view)
                return view
            time.sleep(0.05)
        self.fail("the delegate was never launched")

    def eventually(self, condition, timeout=10, message="condition was not met in time"):
        deadline = time.time() + timeout
        while time.time() < deadline:
            found = condition()
            if found:
                return found
            time.sleep(0.1)
        self.fail(message)

    def stub_args(self, task_id):
        """The command line the stub was given, as a dict."""
        text = (self.state / task_id / "stub-args.txt").read_text(encoding="utf-8")
        return dict(line.split("=", 1) for line in text.splitlines())

    def meta(self, task_id):
        return json.loads((self.state / task_id / "meta.json").read_text(encoding="utf-8"))

    def marker(self, task_id):
        return self.status / f"{task_id}.done"

    def marker_status(self, task_id):
        return json.loads(self.marker(task_id).read_text(encoding="utf-8"))["status"]

    def usage_for(self, task_id):
        return [row for row in server.read_usage(self.state) if row.get("task_id") == task_id]

    def grandchild(self, task_id):
        """The pid of the background sleep the hang role spawns, once the stub has written it.
        (ps and pgrep are unavailable in a sandboxed session; kill(pid, 0) is not.)"""
        try:
            return int((self.state / task_id / "out.json.grandchild.pid").read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            return None


class StartAndCheck(Base):
    def test_start_returns_at_once_and_check_reports_the_result(self):
        started_at = time.time()
        started = self.start()
        self.assertLess(time.time() - started_at, 3)
        self.assertEqual(started["status"], "running")
        self.assertEqual(started["target"]["harness"], "stub")
        self.assertTrue(server.TASK_ID_RE.match(started["task_id"]))
        self.assertEqual(started["session_id"], self.meta(started["task_id"])["session_id"])

        view = self.wait_finished(started["task_id"])
        self.assertEqual(view["status"], "done")
        self.assertEqual(view["exit_code"], 0)
        self.assertEqual(view["session_id"], started["session_id"])
        self.assertEqual(view["output"]["text"], "## Goal\ndo the thing")
        self.assertFalse(view["output"]["truncated"])
        self.assertNotIn("outcome", view)  # the agent ended without a STATUS line
        self.assertNotIn("progress", view)
        self.assertEqual(self.marker_status(started["task_id"]), "done")

    def test_brief_reaches_the_delegate_verbatim_without_fallback(self):
        brief = "## Goal\nit's \"quoted\" $(not expanded) `no command`\n\n尾行"
        task_id = self.start(brief=brief)["task_id"]
        view = self.wait_finished(task_id)
        self.assertEqual(view["output"]["text"], brief)
        args = self.stub_args(task_id)
        self.assertEqual(args["fallback"], "none")
        self.assertEqual(args["keep"], "1")
        self.assertEqual(args["resume"], "")
        self.assertEqual(args["session_id"], self.meta(task_id)["session_id"])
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

    def test_startup_trim_options_are_forwarded_only_when_asked(self):
        plain = self.start()["task_id"]
        self.wait_finished(plain)
        trimmed = self.start(no_skills=True, strict_mcp=True)["task_id"]
        self.wait_finished(trimmed)
        self.assertEqual((self.stub_args(plain)["no_skills"], self.stub_args(plain)["strict_mcp"]), ("0", "0"))
        args = self.stub_args(trimmed)
        self.assertEqual((args["no_skills"], args["strict_mcp"]), ("1", "1"))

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
        self.assertEqual(self.marker_status(task_id), "failed")

    def test_a_task_past_its_deadline_is_stopped_with_its_children(self):
        task_id = self.start(role="hang", timeout_seconds=1)["task_id"]
        view = self.wait_finished(task_id, timeout=15)
        self.assertEqual(view["status"], "timeout")
        self.assertIsNotNone(self.grandchild(task_id), "the delegate never spawned its grandchild")
        self.assertFalse(server.pid_alive(self.grandchild(task_id)), "the delegate's grandchild outlived the deadline")
        self.assertEqual(self.marker_status(task_id), "timeout")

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


class Progress(Base):
    def test_a_running_task_shows_what_the_agent_is_doing(self):
        os.environ["STUB_SLEEP"] = "4"
        cfg = server.load_config()
        task_id = self.start()["task_id"]
        deadline, view = time.time() + 5, None
        while time.time() < deadline and view is None:
            current = server.task_view(cfg, task_id)
            self.assertEqual(current["status"], "running", "the task finished before its event stream showed up")
            if "progress" in current:
                view = current
            time.sleep(0.1)
        self.assertIsNotNone(view, "the running task never reported progress")
        self.assertEqual(view["progress"]["tool_calls"], 2)
        self.assertEqual(view["progress"]["recent"], EXPECTED_PROGRESS)
        self.assertEqual(view["progress"]["permission_denials"], 0)
        self.assertIn("Read: server.py", view["progress"]["recent_tools"])
        self.assertIn("2 tool call", view["next"])
        self.assertEqual(self.wait_finished(task_id)["status"], "done")

    def test_progress_counts_every_tool_call_and_keeps_the_last_ten(self):
        task_id = self.start()["task_id"]
        self.wait_finished(task_id)
        events = self.state / task_id / "out.json.events.jsonl"
        with open(events, "w", encoding="utf-8") as handle:
            handle.write('{"type":"system","subtype":"init"}\n')
            for n in range(12):
                handle.write(
                    json.dumps(
                        {
                            "type": "assistant",
                            "message": {
                                "content": [
                                    {"type": "text", "text": f"  step {n}  \n done "},
                                    {"type": "tool_use", "id": f"t{n}", "name": "Bash", "input": {"command": f"echo {n}"}},
                                ]
                            },
                        }
                    )
                    + "\n"
                )
            handle.write('{"type":"assistant","message":{"content":[{"type":"tool_use","name":"Edit"')  # still being written
        progress = server.progress_tail(self.state / task_id)
        self.assertEqual(progress["tool_calls"], 12)
        self.assertEqual(len(progress["recent"]), 10)
        self.assertEqual(
            progress["recent"][-2:],
            [
                {"type": "text", "text": "step 11 done"},
                {"type": "tool_use", "name": "Bash", "target": "echo 11"},
            ],
        )
        events.unlink()
        self.assertIsNone(server.progress_tail(self.state / task_id))

    def test_without_an_event_stream_there_is_no_progress(self):
        os.environ.update(STUB_EVENTS="0", STUB_SLEEP="2")
        task_id = self.start()["task_id"]
        self.assertNotIn("progress", self.running_view(task_id))
        self.assertEqual(self.wait_finished(task_id)["status"], "done")


class Outcome(Base):
    def test_the_trailing_status_line_becomes_the_outcome(self):
        os.environ["STUB_OUTCOME"] = "Partial"
        task_id = self.start()["task_id"]
        view = self.wait_finished(task_id)
        self.assertEqual(view["status"], "done")
        self.assertEqual(view["outcome"], "partial")
        self.assertIn("partial", view["next"])
        self.assertTrue(view["output"]["text"].endswith("STATUS: Partial"))
        self.assertEqual(self.usage_for(task_id)[0]["outcome"], "partial")

    def test_a_blocked_verdict_is_passed_on_as_is(self):
        os.environ["STUB_OUTCOME"] = "**blocked**"
        view = self.wait_finished(self.start()["task_id"])
        self.assertEqual(view["outcome"], "blocked")
        self.assertIn("blocked", view["next"])


class Resume(Base):
    def test_a_fresh_task_is_given_its_session_id_up_front(self):
        started = self.start()
        session_id = started["session_id"]
        self.assertEqual(str(uuid.UUID(session_id)), session_id)
        self.assertEqual(self.meta(started["task_id"])["session_id"], session_id)
        self.wait_finished(started["task_id"])
        self.assertEqual(self.stub_args(started["task_id"])["session_id"], session_id)

    def test_a_finished_task_can_be_continued_in_the_same_directory(self):
        first = self.start()["task_id"]
        self.wait_finished(first)
        second = self.start(brief="## Goal\nand now refine it", resume_task=first)
        self.assertEqual(second["status"], "running")
        self.assertEqual(second["session_id"], self.meta(first)["session_id"])
        self.wait_finished(second["task_id"])
        args = self.stub_args(second["task_id"])
        self.assertEqual(args["resume"], self.meta(first)["session_id"])
        self.assertEqual(args["session_id"], "")  # a resumed session carries its own id
        self.assertEqual(self.meta(second["task_id"])["resumes"], first)

    def test_a_timed_out_task_can_be_continued_from_its_allocated_session(self):
        first = self.start(role="hang", timeout_seconds=1)["task_id"]
        timed_out = self.wait_finished(first, timeout=15)
        self.assertEqual(timed_out["status"], "timeout")
        self.assertEqual(timed_out["session_id"], self.meta(first)["session_id"])  # meta.json alone has it: there is no result
        self.assertIn("resume_task", timed_out["next"])
        second = self.start(resume_task=first)
        self.wait_finished(second["task_id"])
        self.assertEqual(self.stub_args(second["task_id"])["resume"], timed_out["session_id"])

    def test_a_failed_task_can_be_continued(self):
        first = self.start(role="fail")["task_id"]
        self.wait_finished(first)
        second = self.start(resume_task=first)
        self.wait_finished(second["task_id"])
        self.assertEqual(self.stub_args(second["task_id"])["resume"], self.meta(first)["session_id"])

    def test_resume_falls_back_to_the_session_the_harness_reported(self):
        self.state.mkdir(parents=True)
        path = self.state / ORPHAN
        path.mkdir()
        server.write_meta(path, {"role": "coder", "title": "old", "cwd": str(self.work), "status": "done", "started_at": time.time()})
        (path / "out.json").write_text(json.dumps({"result": "ok", "session_id": "reported-1"}), encoding="utf-8")
        self.assertEqual(server.resume_session(server.load_config(), ORPHAN, self.work), "reported-1")
        (path / "out.json").write_text(json.dumps({"result": "ok"}), encoding="utf-8")
        with self.assertRaisesRegex(server.Refused, "left no session"):
            server.resume_session(server.load_config(), ORPHAN, self.work)

    def test_resume_is_refused_for_another_directory_an_unfinished_or_an_unknown_task(self):
        first = self.start()["task_id"]
        with self.assertRaisesRegex(server.Refused, "status done, timeout or failed"):
            self.start(resume_task=first)
        self.wait_finished(first)
        other = self.root / "other"
        other.mkdir()
        self.save_config(allowed_dirs=[str(self.work), str(other)])
        with self.assertRaisesRegex(server.Refused, "different directory"):
            self.start(cwd=str(other), resume_task=first)
        with self.assertRaisesRegex(server.Refused, "unknown task"):
            self.start(resume_task=ORPHAN)

    def test_without_keep_session_no_session_is_allocated(self):
        self.save_config(keep_session=False)
        started = self.start()
        self.assertIsNone(started["session_id"])
        self.wait_finished(started["task_id"])
        args = self.stub_args(started["task_id"])
        self.assertEqual((args["session_id"], args["keep"]), ("", "0"))
        self.assertEqual(self.meta(started["task_id"])["session_id"], "")


class Cancel(Base):
    def test_a_running_task_is_cancelled_with_its_children(self):
        task_id = self.start(role="hang")["task_id"]
        grandchild = self.eventually(lambda: self.grandchild(task_id), message="the delegate never spawned its grandchild")
        result = server.cancel_task(task_id)
        self.assertEqual(
            (result["task_id"], result["status"], result["outcome"], result["cancelled"]),
            (task_id, "cancelled", "cancelled", True),
        )
        self.assertEqual(self.meta(task_id)["status"], "cancelled")
        self.eventually(lambda: not server.pid_alive(grandchild), message="the delegate's grandchild outlived the cancellation")
        self.assertEqual(self.marker_status(task_id), "cancelled")
        usage = self.usage_for(task_id)
        self.assertEqual((usage[0]["status"], usage[0]["outcome"]), ("cancelled", "cancelled"))
        view = server.task_view(server.load_config(), task_id)
        self.assertEqual((view["status"], view["error"]), ("cancelled", "cancelled by the user"))
        time.sleep(0.3)  # a runner that survived would have reported by now
        self.assertEqual(self.meta(task_id)["status"], "cancelled")
        self.assertEqual(len(self.usage_for(task_id)), 1)

    def test_cancelling_a_finished_task_leaves_it_alone(self):
        task_id = self.start()["task_id"]
        self.wait_finished(task_id)
        marker = self.marker(task_id).read_text(encoding="utf-8")
        result = server.cancel_task(task_id)
        self.assertEqual((result["task_id"], result["status"], result["outcome"], result["cancelled"]), (task_id, "done", "already_terminal", False))
        self.assertEqual(self.marker(task_id).read_text(encoding="utf-8"), marker)
        self.assertEqual(len(self.usage_for(task_id)), 1)

    def test_cancelling_twice_reports_the_first_cancellation(self):
        task_id = self.start(role="hang")["task_id"]
        self.running_view(task_id)
        self.assertEqual(server.cancel_task(task_id)["outcome"], "cancelled")
        again = server.cancel_task(task_id)
        self.assertEqual((again["task_id"], again["status"], again["outcome"], again["cancelled"]), (task_id, "cancelled", "already_terminal", False))
        self.assertEqual(len(self.usage_for(task_id)), 1)

    def test_a_cancelled_task_cannot_be_resumed(self):
        task_id = self.start(role="hang")["task_id"]
        self.running_view(task_id)
        server.cancel_task(task_id)
        with self.assertRaisesRegex(server.Refused, "status done, timeout or failed"):
            self.start(resume_task=task_id)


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
            server.task_view(server.load_config(), ORPHAN)


class Recovery(Base):
    def test_a_dead_runner_is_reported_as_lost(self):
        dead = subprocess.Popen(["/usr/bin/true"])
        dead.wait()
        self.write_task(pid=dead.pid)
        self.assertEqual(server.task_view(server.load_config(), ORPHAN)["status"], "lost")
        self.assertEqual(self.marker_status(ORPHAN), "lost")
        self.assertEqual(self.usage_for(ORPHAN)[0]["status"], "lost")

    def test_a_runner_past_its_deadline_is_reported_as_lost_even_if_alive(self):
        self.write_task(pid=os.getpid(), started_days_ago=1)
        view = server.task_view(server.load_config(), ORPHAN)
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
                "started_at": time.time() - started_days_ago * 86400,
                "timeout_seconds": 60,
                "pid": pid,
            },
        )

    def test_list_is_newest_first_and_prunes_old_finished_tasks(self):
        old = self.state / "20250101T000000Z-00000000"
        old.mkdir(parents=True)
        server.write_meta(old, {"status": "done", "created_at": time.time() - 3 * 86400, "started_at": time.time() - 3 * 86400})
        server.mark_done(old.name, {"status": "done"})
        first = self.start()["task_id"]
        self.wait_finished(first)
        second = self.start()["task_id"]
        self.wait_finished(second)
        self.save_config(retention_days=1)
        tasks = server.delegate_list(limit=5)["tasks"]
        self.assertEqual([task["task_id"] for task in tasks], [second, first])
        self.assertFalse(old.exists())
        self.assertFalse(self.marker(old.name).exists())


class CompletionMarkers(Base):
    """Each terminal state leaves one status word under the status dir for the main session."""

    def assert_marker(self, task_id, status):
        marker = self.status_dir / f"{task_id}.done"
        deadline = time.time() + 10
        while time.time() < deadline and not marker.is_file():
            time.sleep(0.05)
        self.assertTrue(marker.is_file(), f"no completion marker for {task_id}")
        self.assertEqual(json.loads(marker.read_text(encoding="utf-8"))["status"], status)
        self.assertEqual(marker.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.status_dir.stat().st_mode & 0o777, 0o700)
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
        os.environ.pop("GDM_STATUS_DIR", None)  # fall back to the legacy variable name
        os.environ["GEMINI_DELEGATE_STATUS_DIR"] = str(blocker / "status")
        server.write_done_marker("20260101T000000Z-00000000", "done")
        server.remove_done_marker("20260101T000000Z-00000000")
        task_id = self.start()["task_id"]
        self.assertEqual(self.wait_finished(task_id, marker=False)["status"], "done")
        self.assertEqual(len(self.usage_for(task_id)), 1)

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
        for task_id, reason in ((ORPHAN, "unknown task"), ("../../etc", "is not a task id")):
            for call in (server.delegate_check, server.delegate_cancel):
                refused = call(task_id=task_id, **({"wait_seconds": 0, "offset": 0, "max_chars": 100} if call is server.delegate_check else {}))
                self.assertEqual(refused["status"], "refused")
                self.assertIn(reason, refused["reason"])
        self.cfg_path.write_text("{not json", encoding="utf-8")
        broken = server.delegate_list()
        self.assertEqual(broken["status"], "refused")
        self.assertIn("not valid JSON", broken["reason"])

    def test_the_tools_are_registered_in_lifecycle_order(self):
        tools = asyncio.run(server.server.list_tools())
        self.assertEqual([tool.name for tool in tools], ["delegate_start", "delegate_check", "delegate_list", "delegate_cancel"])
        wire = [tool.annotations.model_dump(by_alias=True, exclude_none=True) for tool in tools]
        self.assertEqual(
            wire[0],
            {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": True},
        )
        self.assertEqual(
            wire[3],
            {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": True, "openWorldHint": False},
        )
        start = tools[0].input_schema
        self.assertEqual(start["required"], ["role", "title", "brief", "cwd"])
        self.assertEqual((start["properties"]["no_skills"]["default"], start["properties"]["strict_mcp"]["default"]), (False, False))
        self.assertEqual(tools[1].input_schema["properties"]["wait_seconds"]["default"], 15)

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

    def test_check_config_resolves_the_target_of_every_allowed_role(self):
        import contextlib
        import io

        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(server.check_config(), 0)
        shown, _ = json.JSONDecoder().raw_decode(out.getvalue())
        self.assertEqual(set(shown["resolved_roles"]), {"coder", "fail", "hang"})
        self.assertEqual(shown["resolved_roles"]["coder"]["harness"], "stub")
        self.assertEqual(shown["resolved_roles"]["coder"]["model"], "stub-model")

    def test_check_config_refuses_a_run_delegate_missing_required_flags(self):
        import contextlib
        import io

        os.environ["STUB_OMIT_FLAGS"] = "--resume --no-skills"
        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            self.assertEqual(server.check_config(), 2)
        message = err.getvalue()
        self.assertIn("--resume", message)
        self.assertIn("--no-skills", message)
        self.assertNotIn("--fallback", message)
        self.assertIn("multi-agent-delegation-kit", message)
        self.assertIn("install.sh", message)

    def test_a_missing_run_delegate_names_the_upstream_kit(self):
        self.save_config(run_delegate=str(self.root / "no-such-run_delegate.sh"))
        with self.assertRaises(server.Refused) as caught:
            server.load_config()
        message = str(caught.exception)
        self.assertIn("multi-agent-delegation-kit", message)
        self.assertIn("install.sh", message)
        refused = server.delegate_start(role="coder", title="x", brief="b", cwd=str(self.work))
        self.assertEqual(refused["status"], "refused")
        self.assertIn("multi-agent-delegation-kit", refused["reason"])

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

    def test_a_check_never_waits_longer_than_the_client_allows(self):
        self.assertEqual(server.MAX_WAIT_SECONDS, 20)  # the default wait itself is asserted on the tool schema above
        os.environ["STUB_SLEEP"] = "3"
        original, server.MAX_WAIT_SECONDS = server.MAX_WAIT_SECONDS, 1
        try:
            task_id = self.start()["task_id"]
            began = time.time()
            view = server.wait_for_task(task_id, wait_seconds=25, offset=0, max_chars=100)
            waited = time.time() - began
        finally:
            server.MAX_WAIT_SECONDS = original
        self.assertEqual(view["status"], "running")
        self.assertGreaterEqual(waited, 1.0)
        self.assertLess(waited, 2.5)
        self.assertEqual(self.wait_finished(task_id)["status"], "done")


class Markers(Base):
    def test_the_marker_appears_only_once_the_task_ends(self):
        os.environ["STUB_SLEEP"] = "2"
        task_id = self.start()["task_id"]
        self.running_view(task_id)
        self.assertFalse(self.marker(task_id).exists())
        self.wait_finished(task_id)
        marker = self.marker(task_id)
        self.assertEqual(oct(os.stat(marker).st_mode & 0o777), "0o600")
        self.assertEqual(oct(os.stat(self.status).st_mode & 0o777), "0o700")
        body = json.loads(marker.read_text(encoding="utf-8"))
        self.assertEqual((body["task_id"], body["status"]), (task_id, "done"))
        self.assertTrue(body["finished_at"].endswith("Z"))

    def test_an_unwritable_marker_dir_does_not_break_the_task(self):
        blocker = self.root / "blocker"
        blocker.write_text("a file, so no directory can be made under it", encoding="utf-8")
        os.environ["GDM_STATUS_DIR"] = str(blocker / "status")
        task_id = self.start()["task_id"]
        self.assertEqual(self.wait_finished(task_id, marker=False)["status"], "done")
        self.assertEqual(len(self.usage_for(task_id)), 1)


class Usage(Base):
    def test_each_finished_task_leaves_one_line_with_time_cost_and_bucket(self):
        task_id = self.start()["task_id"]
        self.wait_finished(task_id)
        rows = self.usage_for(task_id)
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["status"], "done")
        self.assertIsNone(row["outcome"])
        self.assertEqual(
            (row["role"], row["cwd"], row["total_cost_usd"], row["cost_bucket"]),
            ("coder", str(self.work), 0, "virtual"),
        )
        self.assertGreaterEqual(row["elapsed_seconds"], 1)
        self.assertLess(row["elapsed_seconds"], 60)
        self.assertTrue(row["ts"].endswith("Z"))
        self.assertEqual(oct(os.stat(self.state / "usage.jsonl").st_mode & 0o777), "0o600")

    def test_a_timeout_suggests_a_limit_from_earlier_runs_in_the_same_directory(self):
        self.state.mkdir(parents=True)
        other = self.root / "other"
        other.mkdir()
        with open(self.state / "usage.jsonl", "w", encoding="utf-8") as handle:
            for n, seconds in enumerate((100, 200, 300)):
                handle.write(json.dumps({"task_id": f"old{n}", "cwd": str(self.work), "status": "done", "elapsed_seconds": seconds}) + "\n")
                handle.write(json.dumps({"task_id": f"elsewhere{n}", "cwd": str(other), "status": "done", "elapsed_seconds": 5000}) + "\n")
        task_id = self.start(role="hang", timeout_seconds=1)["task_id"]
        self.assertEqual(self.wait_finished(task_id, timeout=15)["status"], "timeout")
        row = self.usage_for(task_id)[0]
        self.assertEqual(row["status"], "timeout")
        self.assertEqual(row["suggested_timeout_seconds"], 450)  # the p90 of 100/200/300s, and half again

    def test_no_suggestion_until_three_earlier_runs_exist(self):
        self.state.mkdir(parents=True)
        with open(self.state / "usage.jsonl", "w", encoding="utf-8") as handle:
            for n, seconds in enumerate((100, 200)):
                handle.write(json.dumps({"task_id": f"old{n}", "cwd": str(self.work), "status": "done", "elapsed_seconds": seconds}) + "\n")
        task_id = self.start(role="hang", timeout_seconds=1)["task_id"]
        self.wait_finished(task_id, timeout=15)
        self.assertNotIn("suggested_timeout_seconds", self.usage_for(task_id)[0])

    def test_the_suggestion_is_the_p90_of_earlier_runs_and_never_below_the_limit_hit(self):
        earlier = [{"elapsed_seconds": seconds} for seconds in (100, 200, 300)]
        self.assertEqual(server.suggested_timeout(earlier, 1), 450)
        self.assertEqual(server.suggested_timeout(earlier, 900), 1350)
        self.assertEqual(server.suggested_timeout(earlier[:2], 1), None)  # fewer than three runs: nothing to go on
        self.assertEqual(server.suggested_timeout([{"elapsed_seconds": None}] * 5, 60), None)
        self.assertEqual(server.suggested_timeout([], 60), None)

    def test_cost_bucket_separates_api_spend_from_nominal_cost(self):
        api = {"harness": "claude", "model": "sonnet", "base_url": ""}
        self.assertEqual(server.cost_bucket(api), "api")
        self.assertEqual(server.cost_bucket({**api, "endpoint_host": "api.anthropic.com"}), "api")
        self.assertEqual(server.cost_bucket({**api, "endpoint_host": "open.bigmodel.cn"}), "virtual")
        self.assertEqual(server.cost_bucket({"harness": "agy", "model": "gemini-4-hydrogen-low", "base_url": ""}), "virtual")
        self.assertEqual(server.cost_bucket({}), "virtual")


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

    def test_the_trailing_status_line_is_the_outcome(self):
        for text, outcome in (
            ("All tests pass.\n\nSTATUS: done", "done"),
            ("status: PARTIAL", "partial"),
            ("**STATUS: blocked**", "blocked"),
            ("**status**: DONE", "done"),
            ("- STATUS: done.", "done"),
            ("STATUS：done", "done"),
            ("STATUS: partial — the Node tests remain", "partial"),
            ("STATUS: done\n\n", "done"),
        ):
            _, info = self.parse({"result": text})
            self.assertEqual(info.get("outcome"), outcome, text)

    def test_a_status_line_that_is_not_at_the_end_does_not_count(self):
        _, info = self.parse({"result": "STATUS: done\n\nOh, one more thing:\nit is not done after all.\nReally not."})
        self.assertNotIn("outcome", info)
        _, info = self.parse({"result": "The STATUS: done line is what the protocol asks for."})
        self.assertNotIn("outcome", info)

    def test_plain_text_output_is_searched_too(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            (path / "out.json").write_text("not json\nSTATUS: blocked", encoding="utf-8")
            text, info = server.parse_output(path)
        self.assertEqual(text, "not json\nSTATUS: blocked")
        self.assertEqual(info, {"outcome": "blocked"})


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
