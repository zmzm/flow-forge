"""Tests for pipeline_runner internals: parsing, step selection, persistence, timeouts."""

import json
import os
import unittest
from datetime import datetime
from unittest import mock

from tests import _bootstrap as _bootstrap

# isort: split

import pipeline_runner as pr
from tests.support.filesystem import temporary_directory

FAKE_OK = r"""#!/usr/bin/env python3
import json
import sys
import re
from pathlib import Path

args = sys.argv[1:]
files = [Path(args[i + 1]) for i, a in enumerate(args) if a == "--file"]
src = files[0]
for name in ("concept-plan.md", "grounded-plan.md", "execution.md"):
    content = "# " + name + "\n"
    attempt = re.search(r"Current attempt_id: (\S+)", sys.argv[-1])
    if name == "execution.md" and attempt:
        content = '<!-- flowforge-completion: ' + json.dumps({"schema_version": 1, "attempt_id": attempt[1], "outcome": "success"}) + ' -->\n' + content
    (src.parent / name).write_text(content, encoding="utf-8")
print(json.dumps({"type": "event", "sessionID": "ses-fake"}))
"""

FAKE_FAIL = r"""#!/usr/bin/env python3
import json
import sys

print(json.dumps({"type": "error", "error": {"name": "ProviderError", "data": {"message": "rate limited"}}}))
sys.exit(1)
"""

FAKE_HANG = r"""#!/usr/bin/env python3
import json
import time

print(json.dumps({"type": "event", "sessionID": "ses-hang"}), flush=True)
time.sleep(60)
"""

FAKE_ARGS = r"""#!/usr/bin/env python3
import json
import sys
import re
from pathlib import Path

args_file = Path(__file__).with_suffix(".args")
calls = args_file.read_text(encoding="utf-8").splitlines() if args_file.exists() else []
calls.append(json.dumps(sys.argv[1:]))
args_file.write_text("\n".join(calls) + "\n", encoding="utf-8")
files = [Path(sys.argv[i + 1]) for i, a in enumerate(sys.argv) if a == "--file"]
src = files[0]
for name in ("concept-plan.md", "grounded-plan.md", "execution.md"):
    content = "# " + name + "\n"
    attempt = re.search(r"Current attempt_id: (\S+)", sys.argv[-1])
    if name == "execution.md" and attempt:
        content = '<!-- flowforge-completion: ' + json.dumps({"schema_version": 1, "attempt_id": attempt[1], "outcome": "success"}) + ' -->\n' + content
    (src.parent / name).write_text(content, encoding="utf-8")
print(json.dumps({"type": "event", "sessionID": "ses-%d" % len(calls)}))
"""


class ParseTests(unittest.TestCase):
    def test_parse_session_id_variants(self):
        self.assertEqual(pr.parse_session_id_from_json_events('{"sessionID": "s1"}'), "s1")
        self.assertEqual(
            pr.parse_session_id_from_json_events('{"part": {"sessionId": "s2"}}'), "s2"
        )
        self.assertEqual(pr.parse_session_id_from_json_events('{"metadata": {"id": "s3"}}'), "s3")
        self.assertIsNone(pr.parse_session_id_from_json_events('{"type": "text"}\nnot json'))

    def test_parse_opencode_error(self):
        out = '{"type":"error","error":{"name":"ProviderError","data":{"message":"rate limited","ref":"r1"}}}'
        self.assertEqual(
            pr.parse_opencode_error_from_json_events(out),
            "ProviderError: rate limited (ref: r1)",
        )
        self.assertIsNone(pr.parse_opencode_error_from_json_events('{"type":"text"}'))
        self.assertEqual(
            pr.parse_opencode_error_from_json_events('{"type":"error","error":"boom"}'),
            "boom",
        )


class MonthNumberTests(unittest.TestCase):
    def test_task_month_number(self):
        self.assertEqual(pr.task_month_number("f9-d2"), 9)
        self.assertEqual(pr.task_month_number("f13-d1"), 13)
        self.assertEqual(pr.task_month_number("task-a"), None)
        self.assertEqual(pr.task_month_number(None), None)
        self.assertEqual(pr.task_month_number(""), None)

    def test_current_month_number(self):
        self.assertEqual(pr.current_month_number(datetime(2026, 9, 22)), 9)
        self.assertEqual(pr.current_month_number(datetime(2026, 12, 31)), 12)
        self.assertEqual(pr.current_month_number(datetime(2027, 1, 1)), 13)
        self.assertEqual(pr.current_month_number(datetime(2027, 6, 15)), 18)


class FindNextTodoTests(unittest.TestCase):
    @staticmethod
    def task(task_id, status="todo"):
        return {"id": task_id, "status": status, "task_file": f"/tmp/{task_id}.md"}

    def test_ungated_by_default(self):
        tasks = [self.task("f10-d1", "done"), self.task("f11-d1")]
        self.assertEqual(pr.find_next_todo(tasks), 1)

    def test_gate_skips_future_months(self):
        tasks = [self.task("f10-d1", "done"), self.task("f11-d1"), self.task("f12-d1")]
        self.assertEqual(pr.find_next_todo(tasks, max_month=10), None)

    def test_gate_allows_current_and_past_months(self):
        tasks = [
            self.task("f9-d1"),
            self.task("f10-d1", "done"),
            self.task("f11-d1"),
        ]
        self.assertEqual(pr.find_next_todo(tasks, max_month=10), 0)

    def test_gate_ignores_unprefixed_ids(self):
        tasks = [self.task("f11-d1"), self.task("manual-task")]
        self.assertEqual(pr.find_next_todo(tasks, max_month=10), 1)


class StepSelectionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = temporary_directory(self, "flowforge-steps-")
        self.out_dir = self.tmp / "outputs"
        self.out_dir.mkdir()

    def steps_fixture(self):
        return [
            {
                "id": step_id,
                "label": step_id.title(),
                "agent": "agent-" + step_id,
                "output_file": self.out_dir / f"{step_id}.md",
            }
            for step_id in ("concept", "grounded", "execution")
        ]

    def touch_outputs(self, *step_ids):
        for step_id in step_ids:
            (self.out_dir / f"{step_id}.md").write_text("x", encoding="utf-8")

    def test_full_run_for_todo(self):
        steps, mode = pr.select_steps_for_task({"status": "todo"}, self.steps_fixture())
        self.assertEqual([s["id"] for s in steps], ["concept", "grounded", "execution"])
        self.assertEqual(mode, "full")

    def test_explicit_run_steps(self):
        steps, mode = pr.select_steps_for_task({"run_steps": ["execution"]}, self.steps_fixture())
        self.assertEqual([s["id"] for s in steps], ["execution"])
        self.assertEqual(mode, "explicit")

    def test_unknown_run_steps_raise(self):
        with self.assertRaises(ValueError):
            pr.select_steps_for_task({"run_steps": ["nope"]}, self.steps_fixture())

    def test_failed_does_not_trust_unverified_output(self):
        self.touch_outputs("concept")
        steps, mode = pr.select_steps_for_task({"status": "failed"}, self.steps_fixture())
        self.assertEqual([s["id"] for s in steps], ["concept", "grounded", "execution"])
        self.assertEqual(mode, "resume")

    def test_failed_all_outputs_still_require_checkpoints(self):
        self.touch_outputs("concept", "grounded", "execution")
        steps, mode = pr.select_steps_for_task({"status": "failed"}, self.steps_fixture())
        self.assertEqual([s["id"] for s in steps], ["concept", "grounded", "execution"])
        self.assertEqual(mode, "resume")


class PersistenceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = temporary_directory(self, "flowforge-persist-")
        self.tasks_file = self.tmp / "tasks.jsonl"

    def write_rows(self, rows):
        self.tasks_file.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

    def rows(self):
        return pr.read_tasks_jsonl(self.tasks_file)

    def test_atomic_write_leaves_no_temp_files(self):
        pr.write_tasks_jsonl(self.tasks_file, [{"id": "a", "status": "todo"}])
        pr.write_tasks_jsonl(self.tasks_file, [{"id": "a", "status": "done"}])
        self.assertEqual(self.rows()[0]["status"], "done")
        self.assertEqual(list(self.tmp.glob("*.tmp")), [])

    def test_persist_update_merges_by_id_after_reorder(self):
        self.write_rows([{"id": "a", "status": "todo"}, {"id": "b", "status": "todo"}])
        self.write_rows([{"id": "b", "status": "todo"}, {"id": "a", "status": "todo"}])
        pr._persist_task_update(self.tasks_file, "a", {"status": "done"})
        rows = self.rows()
        self.assertEqual([r["id"] for r in rows], ["b", "a"])
        self.assertEqual(rows[1]["status"], "done")
        self.assertEqual(rows[0]["status"], "todo")

    def test_persist_update_appends_missing_task(self):
        self.write_rows([{"id": "a", "status": "todo"}])
        pr._persist_task_update(self.tasks_file, "zz", {"status": "done"})
        rows = self.rows()
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[1], {"id": "zz", "status": "done"})

    def test_recover_stale_running_tasks(self):
        self.write_rows(
            [
                {"id": "x", "status": "running", "task_file": "/tmp/x.md"},
                {"id": "y", "status": "todo", "task_file": "/tmp/y.md"},
                {"id": "z", "status": "done", "task_file": "/tmp/z.md"},
            ]
        )
        recovered = pr.recover_stale_running_tasks(self.tasks_file)
        self.assertEqual(recovered, ["x"])
        rows = {r["id"]: r["status"] for r in self.rows()}
        self.assertEqual(rows, {"x": "failed", "y": "todo", "z": "done"})

    def test_recover_nothing_to_do(self):
        self.write_rows([{"id": "y", "status": "todo"}])
        self.assertEqual(pr.recover_stale_running_tasks(self.tasks_file), [])

    def test_recover_missing_file(self):
        self.assertEqual(pr.recover_stale_running_tasks(self.tmp / "nope.jsonl"), [])


class PipelineIntegrationTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = temporary_directory(self, "flowforge-int-")
        self.project = self.tmp / "project"
        self.project.mkdir()
        self._orig = {
            name: getattr(pr, name)
            for name in ("TASKS_FILE", "STEPS_FILE", "PROJECT_DIR", "RUNS_DIR")
        }
        pr.TASKS_FILE = self.project / "tasks.jsonl"
        pr.STEPS_FILE = self.project / "steps.json"
        pr.PROJECT_DIR = self.project
        pr.RUNS_DIR = self.tmp / "runs"

    def tearDown(self):
        for name, value in self._orig.items():
            setattr(pr, name, value)

    def make_opencode(self, name, body):
        script = self.tmp / name
        script.write_text(body, encoding="utf-8")
        script.chmod(0o755)
        return script

    def add_task(self, status="todo"):
        (self.project / "task.md").write_text("# Sample task\n", encoding="utf-8")
        pr.write_tasks_jsonl(
            pr.TASKS_FILE, [{"id": "t1", "task_file": "task.md", "status": status}]
        )

    def task_row(self):
        return pr.read_tasks_jsonl(pr.TASKS_FILE)[0]


class RunSelectedTaskTests(PipelineIntegrationTestCase):
    def test_success_marks_done_and_persists_outputs(self):
        self.add_task()
        bin_path = self.make_opencode("fake-ok", FAKE_OK)
        with mock.patch.dict(os.environ, {"OPENCODE_BIN": str(bin_path)}):
            result = pr.run_selected_task(task_id="t1")
        self.assertTrue(result.ok)
        row = self.task_row()
        self.assertEqual(row["status"], "done")
        self.assertEqual(row["session_id"], "ses-fake")
        self.assertEqual(set(row["outputs"]), {"concept", "grounded", "execution"})
        self.assertIn("last_run_log", row)
        self.assertIsNone(result.stage)
        self.assertEqual(list(self.project.glob("*.tmp")), [])

    def test_provider_error_marks_failed_with_stage(self):
        self.add_task()
        bin_path = self.make_opencode("fake-fail", FAKE_FAIL)
        events = []
        with mock.patch.dict(os.environ, {"OPENCODE_BIN": str(bin_path)}):
            result = pr.run_selected_task(task_id="t1", callback=events.append)
        self.assertFalse(result.ok)
        self.assertEqual(result.stage, "Business plan")
        self.assertEqual(self.task_row()["status"], "failed")
        errors = [e["text"] for e in events if e.get("kind") == "error"]
        self.assertTrue(any("ProviderError: rate limited" in t for t in errors))

    def test_step_timeout_terminates_and_fails(self):
        self.add_task()
        bin_path = self.make_opencode("fake-hang", FAKE_HANG)
        events = []
        with (
            mock.patch.dict(os.environ, {"OPENCODE_BIN": str(bin_path)}),
            mock.patch.object(pr, "STEP_TIMEOUT_SEC", 1),
        ):
            result = pr.run_selected_task(task_id="t1", callback=events.append)
        self.assertFalse(result.ok)
        self.assertEqual(self.task_row()["status"], "failed")
        errors = [e["text"] for e in events if e.get("kind") == "error"]
        self.assertTrue(any("timed out after 1s" in t for t in errors))

    def test_missing_binary_persists_failed_and_raises(self):
        self.add_task()
        with mock.patch.dict(os.environ, {"OPENCODE_BIN": "/nonexistent/opencode-bin"}):
            with self.assertRaises(FileNotFoundError):
                pr.run_selected_task(task_id="t1")
        self.assertEqual(self.task_row()["status"], "failed")

    def test_already_complete_failed_task_marks_done(self):
        self.add_task()
        binary = self.make_opencode("fake-complete", FAKE_OK)
        with mock.patch.dict(os.environ, {"OPENCODE_BIN": str(binary)}):
            self.assertTrue(pr.run_selected_task("t1").ok)
        pr._persist_task_update(pr.TASKS_FILE, "t1", {"status": "failed"})
        with mock.patch.object(
            pr, "run_opencode_step_stream", side_effect=AssertionError("unexpected execution")
        ):
            result = pr.run_selected_task(task_id="t1")
        self.assertTrue(result.ok)
        self.assertEqual(self.task_row()["status"], "done")

    def test_failed_task_resumes_from_missing_output(self):
        self.add_task()
        bin_path = self.make_opencode("fake-ok2", FAKE_OK)
        events = []
        with mock.patch.dict(os.environ, {"OPENCODE_BIN": str(bin_path)}):

            def interrupt(event):
                if event["kind"] == "step_start" and event["index"] == 1:
                    raise RuntimeError("interrupted")

            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                pr.run_selected_task("t1", callback=interrupt)
            result = pr.run_selected_task(task_id="t1", callback=events.append)
        self.assertTrue(result.ok)
        starts = [e.get("label") for e in events if e.get("kind") == "step_start"]
        self.assertEqual(starts, ["Technical plan", "Execution"])
        self.assertEqual(self.task_row()["status"], "done")

    def captured_calls(self, name):
        lines = (self.tmp / (name + ".args")).read_text(encoding="utf-8").splitlines()
        return [json.loads(line) for line in lines]

    def test_fresh_run_starts_session_per_step(self):
        self.add_task()
        bin_path = self.make_opencode("fake-perstep", FAKE_ARGS)
        with mock.patch.dict(os.environ, {"OPENCODE_BIN": str(bin_path)}):
            result = pr.run_selected_task(task_id="t1")
        self.assertTrue(result.ok)
        calls = self.captured_calls("fake-perstep")
        self.assertEqual(len(calls), 3)
        for args in calls:
            self.assertNotIn("--session", args)
            self.assertIn("t1: task.md", args)
        self.assertEqual(self.task_row()["session_id"], "ses-3")

    def test_failed_resume_continues_recorded_session_for_first_step_only(self):
        self.add_task()
        bin_path = self.make_opencode("fake-resume", FAKE_ARGS)
        with mock.patch.dict(os.environ, {"OPENCODE_BIN": str(bin_path)}):

            def interrupt(event):
                if event["kind"] == "step_start" and event["index"] == 1:
                    raise RuntimeError("interrupted")

            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                pr.run_selected_task("t1", callback=interrupt)
            pr._persist_task_update(pr.TASKS_FILE, "t1", {"session_id": "ses-old"})
            (self.tmp / "fake-resume.args").unlink()
            result = pr.run_selected_task(task_id="t1")
        self.assertTrue(result.ok)
        calls = self.captured_calls("fake-resume")
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0][calls[0].index("--session") + 1], "ses-old")
        self.assertNotIn("--session", calls[1])
        self.assertEqual(self.task_row()["session_id"], "ses-2")


class HeartbeatTests(PipelineIntegrationTestCase):
    def test_proc_stat_snapshot_self(self):
        snap = pr._proc_stat_snapshot(os.getpid())
        if snap is None:
            self.skipTest("/proc unavailable")
        cpu, rss = snap
        self.assertGreaterEqual(cpu, 0.0)
        self.assertGreater(rss, 0)

    def test_heartbeat_emitted_when_silent(self):
        self.add_task()
        bin_path = self.make_opencode("fake-quiet", FAKE_HANG)
        events = []
        log_path = pr.RUNS_DIR / "heartbeat.log"
        pr.RUNS_DIR.mkdir(parents=True, exist_ok=True)
        with (
            mock.patch.dict(os.environ, {"OPENCODE_BIN": str(bin_path)}),
            mock.patch.object(pr, "STEP_TIMEOUT_SEC", 4),
            mock.patch.object(pr, "HEARTBEAT_SEC", 1),
        ):
            rc, _out, sid, timed_out = pr.run_opencode_step_stream(
                agent="execution-plan",
                model=None,
                message="do it",
                files=[self.project / "task.md"],
                cwd=self.project,
                log_path=log_path,
                callback=events.append,
            )
        self.assertNotEqual(rc, 0)
        self.assertTrue(timed_out)
        beats = [
            e for e in events if e.get("kind") == "line" and "[heartbeat]" in e.get("text", "")
        ]
        self.assertTrue(beats)
        log_text = log_path.read_text(encoding="utf-8")
        self.assertIn("[heartbeat]", log_text)
        self.assertIn("agent 'execution-plan'", log_text)

    def test_no_heartbeat_when_streaming(self):
        script_body = r"""#!/usr/bin/env python3
import json, sys, time
print(json.dumps({"type": "event", "sessionID": "ses-chatty"}), flush=True)
for _ in range(6):
    time.sleep(0.6)
    print(json.dumps({"type": "event", "n": 1}), flush=True)
"""
        self.add_task()
        bin_path = self.make_opencode("fake-chatty", script_body)
        events = []
        log_path = pr.RUNS_DIR / "chatty.log"
        pr.RUNS_DIR.mkdir(parents=True, exist_ok=True)
        with (
            mock.patch.dict(os.environ, {"OPENCODE_BIN": str(bin_path)}),
            mock.patch.object(pr, "HEARTBEAT_SEC", 1),
        ):
            rc, _out, _sid, timed_out = pr.run_opencode_step_stream(
                agent="execution-plan",
                model=None,
                message="do it",
                files=[self.project / "task.md"],
                cwd=self.project,
                log_path=log_path,
                callback=events.append,
            )
        self.assertEqual(rc, 0)
        self.assertFalse(timed_out)
        beats = [
            e for e in events if e.get("kind") == "line" and "[heartbeat]" in e.get("text", "")
        ]
        self.assertEqual(beats, [])


if __name__ == "__main__":
    unittest.main()
