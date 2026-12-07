"""Execution reports attest completion for one runtime attempt only."""

import json
from unittest import mock

from tests import _bootstrap as _bootstrap

# isort: split

import pipeline_runner as pr
from flowforge_opencode import RunControl
from tests.test_pipeline import PipelineIntegrationTestCase


def report(attempt_id, outcome="success", schema_version=1):
    return (
        "<!-- flowforge-completion: "
        + json.dumps(
            {"schema_version": schema_version, "attempt_id": attempt_id, "outcome": outcome}
        )
        + " -->\n# Execution\nHuman-readable evidence.\n"
    )


def escaped_report(attempt_id, layers=1, **kwargs):
    header, body = report(attempt_id, **kwargs).split(" -->", 1)
    prefix = "<!-- flowforge-completion: "
    metadata = header.removeprefix(prefix)
    for _ in range(layers):
        metadata = json.dumps(metadata)[1:-1]
    return prefix + metadata + " -->" + body


class ExecutionCompletionTests(PipelineIntegrationTestCase):
    def prepare(self):
        self.add_task()

        # Produce real earlier checkpoints without launching a process.
        def plans(**kwargs):
            src = kwargs["files"][0]
            name = "concept-plan.md" if src.name == "task.md" else "grounded-plan.md"
            (src.parent / name).write_text("# " + name)
            return 0, "", None, False

        pr._persist_task_update(pr.TASKS_FILE, "t1", {"run_steps": ["concept", "grounded"]})
        with mock.patch.object(pr, "run_opencode_step_stream", side_effect=plans):
            self.assertTrue(pr.run_selected_task("t1").ok)
        pr._persist_task_update(pr.TASKS_FILE, "t1", {"run_steps": None, "status": "failed"})
        self.earlier = self.task_row()["checkpoints"]
        return self.project / "execution.md"

    def execute(self, content=report, rc=0, timed_out=False, control=None, summary=""):
        events = []

        def stream(**kwargs):
            attempt = self.task_row()["attempt_id"]
            self.assertIn("Current attempt_id: " + attempt, kwargs["message"])
            self.assertIn(report(attempt).splitlines()[0], kwargs["message"])
            if content is not None:
                (self.project / "execution.md").write_text(content(attempt))
            if control:
                control.request_stop()
            return rc, summary, None, timed_out

        with mock.patch.object(pr, "run_opencode_step_stream", side_effect=stream) as process:
            result = pr.run_selected_task("t1", callback=events.append, control=control)
        self.assertEqual(process.call_count, 1)
        self.assertEqual(
            {k: v for k, v in self.task_row()["checkpoints"].items() if k != "execution"},
            self.earlier,
        )
        return result, [e["text"] for e in events if e["kind"] == "error"]

    def test_current_success_checkpoints_and_attempt_stability(self):
        output = self.prepare()
        before = pr.build_pipeline_steps(task=self.task_row(), task_file=self.project / "task.md")
        result, errors = self.execute()
        self.assertTrue(result.ok)
        self.assertEqual(errors, [])
        row = self.task_row()
        self.assertEqual(row["status"], "done")
        self.assertEqual(output.read_text(), report(row["attempt_id"]))
        self.assertEqual(row["checkpoints"]["execution"]["attempt_id"], row["attempt_id"])
        after = pr.build_pipeline_steps(task=row, task_file=self.project / "task.md")
        self.assertEqual(before, after)
        self.assertTrue(all(pr.checkpoint_valid(row["checkpoints"][s["id"]], s) for s in after))

    def test_escaped_success_report_completes_without_rewriting_artifact(self):
        for layers in (1, 2):
            with self.subTest(layers=layers):
                output = self.prepare()
                result, errors = self.execute(lambda a, layers=layers: escaped_report(a, layers))
                self.assertTrue(result.ok)
                self.assertEqual(errors, [])
                row = self.task_row()
                self.assertEqual(row["status"], "done")
                self.assertEqual(output.read_text(), escaped_report(row["attempt_id"], layers))
                self.assertEqual(
                    row["checkpoints"]["execution"]["output_hash"], pr.file_hash(output)
                )

    def test_invalid_reports_preserved_without_execution_checkpoint(self):
        cases = [
            (lambda a: report(a, "failed"), "explicitly declares outcome failed"),
            (None, "missing or unreadable"),
            (lambda a: "# Historical report", "missing or malformed"),
            (lambda a: "<!-- flowforge-completion: {bad json} -->\n", "malformed"),
            (lambda a: report(a, schema_version=2), "unsupported schema version"),
            (lambda a: report(a, "partial"), "unknown outcome"),
            (lambda a: report("previous-attempt"), "stale"),
            (lambda a: escaped_report("previous-attempt", 2), "stale"),
            (
                lambda a: escaped_report(a, 2, outcome="failed"),
                "explicitly declares outcome failed",
            ),
            (lambda a: escaped_report(a, 2, schema_version=2), "unsupported schema version"),
            (lambda a: escaped_report(a, 3), "malformed"),
            (lambda a: '<!-- flowforge-completion: {"outcome":"success"} -->', "malformed"),
        ]
        for content, reason in cases:
            with self.subTest(reason=reason):
                output = self.prepare()
                # Each subtest starts with no report; stale report is deliberately left untouched.
                if output.exists():
                    output.unlink()
                stale = report("previous-attempt")
                if reason == "stale":
                    output.write_text(stale)
                    content = None
                result, errors = self.execute(content)
                self.assertFalse(result.ok)
                self.assertEqual(self.task_row()["status"], "failed")
                self.assertIn(reason, errors[0])
                self.assertIn(errors[0], result.message)
                self.assertIn(errors[0], result.log_path.read_text())
                self.assertNotIn("execution", self.task_row()["checkpoints"])
                if reason == "stale":
                    self.assertEqual(output.read_text(), stale)
                elif content:
                    self.assertEqual(output.read_text(), content(self.task_row()["attempt_id"]))
                else:
                    self.assertFalse(output.exists())

    def test_terminal_failures_override_success_report_and_keep_context(self):
        for kind in ("exit", "timeout", "cancel", "provider"):
            with self.subTest(kind=kind):
                output = self.prepare()
                control = RunControl() if kind == "cancel" else None
                summary = json.dumps(
                    {"type": "tool_failure", "tool": "bash", "category": "permission_denied"}
                )
                if kind == "provider":
                    summary += "\n" + json.dumps(
                        {"type": "error", "error": "terminal provider failure"}
                    )
                result, errors = self.execute(
                    rc=7 if kind == "exit" else 0,
                    timed_out=kind == "timeout",
                    control=control,
                    summary=summary,
                )
                self.assertFalse(result.ok)
                self.assertNotIn("execution", self.task_row()["checkpoints"])
                self.assertIn(
                    {
                        "exit": "code 7",
                        "timeout": "timed out",
                        "cancel": "stopped",
                        "provider": "terminal provider failure",
                    }[kind],
                    errors[0],
                )
                self.assertIn("permission_denied", errors[0])
                self.assertEqual(output.read_text(), report(self.task_row()["attempt_id"]))

    def test_permission_rejection_then_recovery_succeeds(self):
        self.prepare()
        summary = json.dumps(
            {"type": "tool_failure", "tool": "bash", "category": "permission_denied"}
        )
        result, errors = self.execute(summary=summary)
        self.assertTrue(result.ok)
        self.assertEqual(errors, [])

    def test_terminal_failure_without_report_preserves_workspace_and_log(self):
        output = self.prepare()
        workspace_change = self.project / "partial-implementation.txt"
        workspace_change.write_text("Preserve this work")
        result, errors = self.execute(content=None, rc=9)
        self.assertFalse(result.ok)
        self.assertIn("code 9", errors[0])
        self.assertFalse(output.exists())
        self.assertEqual(workspace_change.read_text(), "Preserve this work")
        self.assertTrue(result.log_path.is_file())
        self.assertNotIn("execution", self.task_row()["checkpoints"])

    def test_strict_bounded_metadata_validation(self):
        output = self.prepare()
        for header in (
            '{"schema_version":1,"schema_version":1,"attempt_id":"a","outcome":"success"}',
            '{"schema_version":true,"attempt_id":"a","outcome":"success"}',
            '{"schema_version":1,"attempt_id":null,"outcome":"success"}',
            '{"schema_version":1,"attempt_id":"a","outcome":"success","extra":1}',
            "{" + " " * 4096 + "}",
            '{"nested":' + "[" * 1500 + "0" + "]" * 1500 + "}",
        ):
            with self.subTest(header=header[:80]):
                for _ in range(3):
                    text = "<!-- flowforge-completion: " + header + " -->\n"
                    output.write_text(text)
                    self.assertIsNotNone(pr.execution_completion_error(output, "a"))
                    self.assertEqual(output.read_text(), text)
                    header = json.dumps(header)[1:-1]

    def test_historical_checkpoints_and_done_rows_remain_compatible(self):
        output = self.prepare()
        steps = pr.build_pipeline_steps(task=self.task_row(), task_file=self.project / "task.md")
        output.write_text("# Historical Execution report without metadata\n")
        checkpoints = dict(self.earlier)
        step = steps[-1]
        checkpoints["execution"] = {
            "fingerprint": step["fingerprint"],
            "input_hash": pr.file_hash(step["input_file"]),
            "output_hash": pr.file_hash(output),
            "attempt_id": "historical-attempt",
        }
        pr._persist_task_update(pr.TASKS_FILE, "t1", {"checkpoints": checkpoints, "status": "done"})
        self.assertIsNone(pr.find_next_todo(pr.read_tasks_jsonl(pr.TASKS_FILE)))
        with mock.patch.object(pr, "run_opencode_step_stream", side_effect=AssertionError("rerun")):
            pr._persist_task_update(pr.TASKS_FILE, "t1", {"status": "failed"})
            self.assertTrue(pr.run_selected_task("t1").ok)
        self.assertEqual(self.task_row()["checkpoints"], checkpoints)
        self.assertEqual(output.read_text(), "# Historical Execution report without metadata\n")
