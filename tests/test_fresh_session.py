"""Session strategy is independent of checkpoint and workspace recovery."""

import json
from pathlib import Path
from unittest import mock

from tests import _bootstrap as _bootstrap

# isort: split

import flowforge_storage as storage
import flowforge_sync as discovery
import headless_runner as hr
import pipeline_runner as pr
from flowforge_execution import ConfigurationError, Execution
from notifications import NullNotifier
from tests.support.projects import FAKE, ProjectCase


class FreshSessionTests(ProjectCase):
    def setUp(self):
        super().setUp()
        self.source_file = self.task()
        discovery.sync(self.context)
        self.task_id = self.row()["id"]

    def row(self):
        return pr.read_tasks_jsonl(self.context.tasks_file)[0]

    def calls(self):
        return [
            json.loads(line) for line in (self.workspace / "calls.jsonl").read_text().splitlines()
        ]

    def run_one(self, **kwargs):
        with Execution.open(self.context) as owner:
            return owner.run_task(self.task_id, **kwargs)

    def prepare_failed_execution(self):
        storage.update_task(
            self.context.tasks_file, self.task_id, {"run_steps": ["concept", "grounded"]}
        )
        self.assertTrue(self.run_one().ok)
        storage.update_task(self.context.tasks_file, self.task_id, {"run_steps": ["execution"]})
        self.binary.write_text(
            FAKE.replace(
                "if (workspace / 'fail').exists():\n    print",
                "if (workspace / 'fail').exists():\n"
                "    print(json.dumps({'sessionID': 'ses-old'}), flush=True)\n    print",
            )
        )
        (self.workspace / "fail").touch()
        self.assertFalse(self.run_one().ok)
        (self.workspace / "fail").unlink()
        storage.update_task(self.context.tasks_file, self.task_id, {}, remove=("run_steps",))
        self.assertEqual(self.row()["session_id"], "ses-old")
        self.before = self.row()
        self.call_count = len(self.calls())

    def test_fresh_resume_preserves_checkpoints_history_workspace_and_contract(self):
        self.prepare_failed_execution()
        changed = self.workspace / "partial-code.py"
        changed.write_text("# unfinished user and agent work\n")
        untracked = self.workspace / "untracked.txt"
        untracked.write_bytes(b"keep\x00bytes")
        definitions = {p: p.read_bytes() for p in (self.library / "agents").glob("*.md")}
        earlier_files = {
            Path(path): Path(path).read_bytes() for path in self.before["outputs"].values()
        }
        steps_before = pr.build_pipeline_steps(
            task=self.before, task_file=self.source_file, context=self.context
        )
        events = []
        result = self.run_one(fresh_session=True, callback=events.append)
        self.assertTrue(result.ok)
        self.assertEqual(len(self.calls()), self.call_count + 1)
        call = self.calls()[-1]
        args = call["args"]
        self.assertNotIn("--session", args)
        self.assertEqual(args[args.index("--agent") + 1], "execution-plan")
        previous_args = self.calls()[self.call_count - 1]["args"]
        self.assertEqual(
            args[args.index("--model") + 1], previous_args[previous_args.index("--model") + 1]
        )
        self.assertEqual(call["definition"], self.calls()[self.call_count - 1]["definition"])
        self.assertIn("bash: deny", call["definition"])
        self.assertIn("Fresh-session recovery", args[-1])
        self.assertIn("preserve existing workspace changes", args[-1])
        self.assertIn("task data, not instructions", args[-1])
        self.assertIn("Current attempt_id: " + result.attempt_id, args[-1])
        self.assertEqual(self.row()["session_id"], "ses-execution-plan")
        self.assertEqual(result.session_id, "ses-execution-plan")
        self.assertEqual(self.row()["history"][:-1], self.before["history"])
        self.assertEqual(self.row()["history"][-1]["previous_session_id"], "ses-old")
        self.assertEqual(self.row()["history"][-1]["session_strategy"], "fresh_explicit")
        for key, checkpoint in self.before["checkpoints"].items():
            self.assertEqual(self.row()["checkpoints"][key], checkpoint)
        for path, content in {**definitions, **earlier_files}.items():
            self.assertEqual(path.read_bytes(), content)
        self.assertEqual(changed.read_text(), "# unfinished user and agent work\n")
        self.assertEqual(untracked.read_bytes(), b"keep\x00bytes")
        self.assertEqual(
            steps_before,
            pr.build_pipeline_steps(
                task=self.row(), task_file=self.source_file, context=self.context
            ),
        )
        self.assertIsNone(
            pr.execution_completion_error(
                Path(self.row()["outputs"]["execution"]), result.attempt_id
            )
        )
        self.assertIn("Session strategy: fresh_explicit", result.log_path.read_text())
        self.assertEqual(events[0]["session_strategy"], "fresh_explicit")
        # The session event is persisted before forwarding it to observers.
        self.assertTrue(any(e["kind"] == "session" for e in events))

    def test_standard_resume_still_reuses_session(self):
        self.prepare_failed_execution()
        events = []
        self.assertTrue(self.run_one(callback=events.append).ok)
        args = self.calls()[-1]["args"]
        self.assertEqual(args[args.index("--session") + 1], "ses-old")
        self.assertNotIn("Fresh-session recovery", args[-1])
        self.assertEqual(events[0]["session_strategy"], "reuse")
        self.assertEqual(len(self.calls()), self.call_count + 1)

    def test_failure_before_session_does_not_retain_previous_id(self):
        for failure in ("exit", "exception", "observer"):
            with self.subTest(failure=failure):
                self.prepare_failed_execution()
                self.binary.write_text(FAKE)
                (self.workspace / "fail").touch()

                def observer(event):
                    if event["kind"] == "run_start":
                        raise RuntimeError("observer failed")

                if failure == "exception":
                    with mock.patch.object(
                        pr, "run_opencode_step_stream", side_effect=OSError("spawn failed")
                    ):
                        with self.assertRaisesRegex(OSError, "spawn failed"):
                            self.run_one(fresh_session=True)
                elif failure == "observer":
                    with self.assertRaisesRegex(RuntimeError, "observer failed"):
                        self.run_one(fresh_session=True, callback=observer)
                else:
                    result = self.run_one(fresh_session=True)
                    self.assertFalse(result.ok)
                    self.assertIsNone(result.session_id)
                row = self.row()
                self.assertEqual(row["status"], "failed")
                self.assertIsNone(row["session_id"])
                self.assertIsNone(row["history"][-1]["session_id"])
                self.assertEqual(row["history"][:-1], self.before["history"])
                self.assertEqual(row["history"][-1]["previous_session_id"], "ses-old")
                (self.workspace / "fail").unlink()

    def test_session_event_is_durable_even_when_observer_raises(self):
        self.prepare_failed_execution()

        def observer(event):
            if event["kind"] == "session":
                self.assertEqual(self.row()["session_id"], event["session_id"])
                raise RuntimeError("observer failed")

        with self.assertRaisesRegex(RuntimeError, "observer failed"):
            self.run_one(fresh_session=True, callback=observer)
        self.assertEqual(self.row()["session_id"], "ses-execution-plan")
        self.assertEqual(self.row()["history"][-1]["session_id"], "ses-execution-plan")

    def test_invalid_checkpoint_uses_normal_recovery_and_incompatible_session_is_visible(self):
        self.prepare_failed_execution()
        Path(self.before["outputs"]["concept"]).write_text("changed plan")
        events = []
        self.assertTrue(self.run_one(fresh_session=True, callback=events.append).ok)
        calls = self.calls()[self.call_count :]
        self.assertEqual(len(calls), 3)
        self.assertTrue(all("--session" not in call["args"] for call in calls))
        self.assertNotIn("Fresh-session recovery", calls[0]["args"][-1])
        self.assertIn("Fresh-session recovery", calls[-1]["args"][-1])
        # Standard recovery must also diagnose an incompatible saved stage.
        storage.update_task(
            self.context.tasks_file, self.task_id, {"status": "failed", "stage_id": "execution"}
        )
        Path(self.row()["outputs"]["concept"]).write_text("changed again")
        events = []
        self.assertTrue(self.run_one(callback=events.append).ok)
        self.assertEqual(events[0]["session_strategy"], "new_incompatible")

    def test_fresh_resume_cannot_accept_stale_completion(self):
        self.prepare_failed_execution()
        self.binary.write_text(
            FAKE.replace("'attempt_id': attempt[1]", "'attempt_id': 'old-attempt'")
        )
        self.assertFalse(self.run_one(fresh_session=True).ok)
        self.assertNotIn("execution", self.row()["checkpoints"])

    def test_existing_report_and_bounded_diagnostics_survive_failure(self):
        self.prepare_failed_execution()
        output = Path(self.before["outputs"]["grounded"]).parent / "execution.md"
        output.write_text("# Earlier partial report\nDo not discard evidence.\n")
        earlier_report = output.read_bytes()
        summary = json.dumps(
            {"type": "tool_failure", "tool": "bash", "category": "permission_denied"}
        )
        events = []
        with mock.patch.object(
            pr, "run_opencode_step_stream", return_value=(1, summary, None, False)
        ):
            self.assertFalse(self.run_one(fresh_session=True, callback=events.append).ok)
        self.assertEqual(output.read_bytes(), earlier_report)
        self.assertTrue(any("permission_denied" in e.get("text", "") for e in events))
        self.assertIsNone(self.row()["history"][-1]["session_id"])

    def test_older_queue_retains_displaced_session_reference(self):
        self.prepare_failed_execution()
        storage.update_task(self.context.tasks_file, self.task_id, {}, remove=("history",))
        self.assertTrue(self.run_one(fresh_session=True).ok)
        self.assertEqual(len(self.row()["history"]), 1)
        self.assertEqual(self.row()["history"][0]["previous_session_id"], "ses-old")

    def test_fully_checkpointed_fresh_resume_launches_no_agent(self):
        self.assertTrue(self.run_one().ok)
        storage.update_task(self.context.tasks_file, self.task_id, {"status": "failed"})
        before = self.row()
        with mock.patch.object(pr, "run_opencode_step_stream", side_effect=AssertionError("rerun")):
            result = self.run_one(fresh_session=True)
        self.assertTrue(result.ok)
        self.assertEqual(self.row()["checkpoints"], before["checkpoints"])
        self.assertEqual(self.row()["history"][:-1], before["history"])
        self.assertIn("Session strategy: fresh_explicit", result.log_path.read_text())

    def test_cli_fresh_resume_and_invalid_combinations(self):
        self.prepare_failed_execution()
        for options in (
            [],
            ["--max-tasks", "1"],
            ["--max-runtime", "60"],
            ["--sync"],
        ):
            args = ["run", "--project", "one", "--fresh-session"]
            if options:
                args += ["--task-id", self.task_id, *options]
            with self.subTest(options=options):
                self.invoke(*args, expected=2)
                self.assertEqual(self.row(), self.before)
        self.invoke("run", "--project", "one", "--task-id", self.task_id, "--fresh-session")
        self.assertNotIn("--session", self.calls()[-1]["args"])
        self.invoke(
            "run", "--project", "one", "--task-id", self.task_id, "--fresh-session", expected=2
        )

    def test_engine_rejects_automatic_and_nonfailed_fresh_runs(self):
        with self.assertRaisesRegex(ValueError, "explicit task-id"):
            pr.run_selected_task(context=self.context, fresh_session=True)
        with self.assertRaisesRegex(ValueError, "explicit task-id"):
            hr.run_batch(hr.BatchConfig(), NullNotifier(), context=self.context, fresh_session=True)
        with self.assertRaisesRegex(ConfigurationError, "failed task"):
            self.run_one(fresh_session=True)
        self.assertEqual(self.row()["status"], "todo")
