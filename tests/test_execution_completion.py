"""Execution reports attest completion for one runtime attempt only."""

import hashlib
import json
from dataclasses import replace
from pathlib import Path
from unittest import mock
from uuid import uuid4

from tests import _bootstrap as _bootstrap

# isort: split

import flowforge_attempts as attempts
import flowforge_storage as storage
import pipeline_runner as pr
from flowforge_config import resolve_context
from flowforge_execution import Execution, dispatch_runner_step, preflight
from flowforge_opencode import RunControl
from flowforge_pool_models import Dependency, DependencySelector, TaskRef
from flowforge_runners import (
    ArtifactRef,
    AttemptRef,
    Capability,
    RunnerEvent,
    RunnerReport,
    RunnerRequest,
    RunnerResult,
    SessionRef,
    StepSnapshot,
)
from flowforge_storage import acquire_execution, atomic_json
from flowforge_sync import sync
from tests.support.projects import ProjectCase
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


def offline_codex_report():
    return RunnerReport(
        True,
        (),
        {
            name: Capability("supported", "offline test fixture", None)
            for name in ("model", "instructions", "config", "codex_home")
        },
        None,
    )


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


class RunnerPreflightTests(ProjectCase):
    def setUp(self):
        super().setUp()
        home = mock.patch.object(Path, "home", return_value=self.base)
        home.start()
        self.addCleanup(home.stop)

    def test_registered_legacy_checkpoint_keeps_historical_fingerprint(self):
        from flowforge_agents import transformed, validate_agents

        source = self.task()
        sync(self.context)
        task = pr.read_tasks_jsonl(self.context.tasks_file)[0]
        step = pr.build_pipeline_steps(task=task, task_file=source, context=self.context)[0]
        historical_fields = (
            "id",
            "label",
            "agent",
            "model",
            "display_model",
            "model_source",
            "input_file",
            "output_file",
            "message",
        )
        signature = {key: str(step[key]) for key in historical_fields}
        definition = validate_agents(self.context, [step["agent"]])[step["agent"]]
        signature["definition"] = transformed(
            self.context, Path(definition["path"]).read_text(encoding="utf-8")
        )
        legacy = hashlib.sha256(
            (pr.file_hash(source) + json.dumps(signature, sort_keys=True)).encode()
        ).hexdigest()
        self.assertEqual(step["fingerprint"], legacy)

    def test_production_opencode_records_durable_dispatch(self):
        self.task()
        sync(self.context)
        task_id = pr.read_tasks_jsonl(self.context.tasks_file)[0]["id"]
        lease = Execution.open(self.context)
        assert lease is not None
        with lease:
            result = lease.run_task(task_id)
        self.assertTrue(result.ok, result.message)
        row = pr.read_tasks_jsonl(self.context.tasks_file)[0]
        self.assertEqual(len(row["history"]), 1)
        attempt = row["history"][0]
        self.assertEqual(attempt["phase"], "terminal")
        self.assertEqual(len(attempt["steps"]), 3)
        self.assertTrue(all(step["process"]["identity"] for step in attempt["steps"]))

    def test_codex_preflight_surfaces_native_verification_without_opencode(self):
        codex = self.base / "codex-fixture"
        codex.write_text("#!/bin/sh\nprintf 'codex-cli 0.174.0\\n'\n")
        codex.chmod(0o755)
        home = self.base / "codex-home"
        home.mkdir()
        self.register(
            "codex-only", self.workspace, self.inbox, codex_bin=str(codex), codex_home=home
        )
        context = replace(
            resolve_context("codex-only"), workflow="codex-only", opencode=str(self.base / "absent")
        )
        atomic_json(
            self.root / "workflows" / "codex-only.json",
            {
                "steps": [
                    {
                        "id": "execution",
                        "label": "Execution",
                        "runner": "codex",
                        "role": "implementer",
                        "native_binding": "runtime",
                    },
                ]
            },
        )
        self.task()
        sync(context)
        task_id = pr.read_tasks_jsonl(context.tasks_file)[0]["id"]
        report = preflight(context, task_id, comprehensive=False)
        self.assertFalse(report["ok"])
        self.assertNotIn("OpenCode executable not found", report["issues"])
        self.assertTrue(
            any("Codex native verification required" in issue for issue in report["issues"]),
            report["issues"],
        )

    def test_codex_only_pipeline_does_not_prepare_opencode(self):
        codex = self.base / "codex-fixture"
        codex.write_text("#!/bin/sh\nprintf 'codex-cli 0.174.0\\n'\n")
        codex.chmod(0o755)
        home = self.base / "codex-home"
        home.mkdir()
        self.register(
            "codex-only-run",
            self.workspace,
            self.inbox,
            codex_bin=str(codex),
            codex_home=home,
        )
        context = replace(
            resolve_context("codex-only-run"),
            workflow="codex-only-run",
            opencode=str(self.base / "absent"),
        )
        atomic_json(
            self.root / "workflows" / "codex-only-run.json",
            {
                "steps": [
                    {
                        "id": "execution",
                        "label": "Execution",
                        "runner": "codex",
                        "role": "implementer",
                        "native_binding": "runtime",
                    },
                ]
            },
        )
        self.task()
        sync(context)
        task_id = pr.read_tasks_jsonl(context.tasks_file)[0]["id"]

        def fake_runner(name, **kwargs):
            adapter = mock.Mock()
            adapter.probe.return_value = offline_codex_report()
            adapter.preflight.return_value = RunnerReport(True, (), {}, None)

            def start(request, sink):
                request.outputs[0].path.write_text(report(request.ref.attempt_id))
                sink(
                    RunnerEvent(
                        request.ref,
                        request.step_id,
                        1,
                        "2026-12-08T00:00:00+00:00",
                        "process",
                        {"pid": 123, "identity": "fixture:codex"},
                    )
                )
                attempt = mock.Mock()
                attempt.wait.return_value = RunnerResult("succeeded", None, 0, None, True, ())
                return attempt

            adapter.start.side_effect = start
            return adapter

        lease = Execution.open(context)
        self.assertIsNotNone(lease)
        with (
            lease,
            mock.patch.object(Path, "home", return_value=self.base),
            mock.patch("flowforge_execution.get_runner", side_effect=fake_runner),
            mock.patch("flowforge_runners.get_runner", side_effect=fake_runner),
            mock.patch("flowforge_agents.prepare_opencode", side_effect=AssertionError("opencode")),
        ):
            result = lease.run_task(task_id)
        self.assertTrue(result.ok, result.message)
        self.assertEqual(pr.read_tasks_jsonl(context.tasks_file)[0]["status"], "done")

    def test_opencode_only_needs_opencode(self):
        self.task()
        sync(self.context)
        task_id = pr.read_tasks_jsonl(self.context.tasks_file)[0]["id"]
        self.assertTrue(preflight(self.context, task_id, comprehensive=False)["ok"])
        unavailable = replace(self.context, opencode=str(self.base / "absent"))
        report = preflight(unavailable, task_id, comprehensive=False)
        self.assertFalse(report["ok"])
        self.assertIn("OpenCode executable not found", str(report["issues"]))

    def _dependency_row(self):
        self.task()
        sync(self.context)
        from flowforge_pool_migration import apply_import

        apply_import(self.context, actor="test")
        rows = pr.read_tasks_jsonl(self.context.tasks_file)
        row = rows[0]
        target = TaskRef(uuid4(), uuid4(), uuid4(), "upstream")
        policy = row["platform_policy"]["pool"]
        policy["dependencies"] = [
            Dependency(target, DependencySelector.exact(1, "0" * 64)).to_json()
        ]
        storage.write_tasks_jsonl(self.context.tasks_file, rows)
        return row

    def test_direct_dispatch_rechecks_dependency_row_before_adapter_preflight(self):
        row = self._dependency_row()
        request = RunnerRequest(
            AttemptRef(
                str(self.context.workspace),
                str(self.context.tasks_file),
                row["id"],
                "attempt-direct-guard",
                None,
            ),
            "s0",
            self.context.workspace,
            "run",
            (),
            (),
            StepSnapshot(
                "planner",
                "codex",
                "runtime",
                None,
                None,
                None,
                {},
                "snapshot-digest",
                frozenset(),
            ),
            (),
            30,
            None,
        )
        runner = mock.Mock()
        runner.preflight.side_effect = AssertionError("adapter preflight must not run")
        lease = acquire_execution(self.context)
        assert lease is not None
        self.addCleanup(lease.close)
        with self.assertRaisesRegex(ValueError, "unresolved platform dependencies"):
            dispatch_runner_step(self.context, lease, request, runner, lambda _: None)
        runner.preflight.assert_not_called()
        runner.start.assert_not_called()

    def test_recovery_preserves_stale_dependency_row_under_lease(self):
        row = self._dependency_row()
        storage.update_task(self.context.tasks_file, row["id"], {"status": "running"})
        lease = Execution.open(self.context)
        self.assertIsNotNone(lease)
        with lease:
            self.assertEqual(lease.recover(), [])
        self.assertEqual(
            pr.read_tasks_jsonl(self.context.tasks_file)[0]["status"],
            "running",
        )

    def test_explicit_run_steps_skip_unselected_runner_preflight(self):
        steps = self.workflow("mixed")
        steps.append(
            {
                "id": "future",
                "label": "Future",
                "runner": "codex",
                "role": "planner",
                "native_binding": "runtime",
            }
        )
        atomic_json(self.root / "workflows" / "mixed.json", {"steps": steps})
        context = replace(self.context, workflow="mixed")
        self.task()
        sync(context)
        task_id = pr.read_tasks_jsonl(context.tasks_file)[0]["id"]
        pr._persist_task_update(context.tasks_file, task_id, {"run_steps": ["s0"]})
        report = preflight(context, task_id, comprehensive=False)
        self.assertTrue(report["ok"], report["issues"])

    def test_dispatch_merges_request_preflight_capability_evidence(self):
        self.task()
        sync(self.context)
        task_id = pr.read_tasks_jsonl(self.context.tasks_file)[0]["id"]
        request = RunnerRequest(
            AttemptRef(
                str(self.context.workspace),
                str(self.context.tasks_file),
                task_id,
                "attempt-capability-evidence",
                None,
            ),
            "s0",
            self.context.workspace,
            "message",
            (),
            (),
            StepSnapshot(
                "planner",
                "codex",
                "runtime",
                None,
                None,
                None,
                {},
                "snapshot-digest",
                frozenset({"model"}),
            ),
            (),
            30,
            None,
        )
        runner = mock.Mock()
        runner.probe.return_value = RunnerReport(
            True,
            (),
            {"model": Capability("unverified", "static probe only", None)},
            None,
        )
        runner.preflight.return_value = RunnerReport(
            True,
            (),
            {"model": Capability("supported", "request preflight evidence", None)},
            None,
        )
        attempt = mock.Mock()
        attempt.wait.return_value = RunnerResult("succeeded", None, 0, None, True, ())

        def start(start_request, sink):
            sink(
                RunnerEvent(
                    start_request.ref,
                    start_request.step_id,
                    1,
                    "2026-12-08T00:00:00+00:00",
                    "process",
                    {"pid": 123, "identity": "fixture:codex"},
                )
            )
            return attempt

        runner.start.side_effect = start
        lease = acquire_execution(self.context)
        assert lease is not None
        self.addCleanup(lease.close)
        with mock.patch.object(Path, "home", return_value=self.base):
            result = dispatch_runner_step(self.context, lease, request, runner, lambda _: None)

        self.assertEqual(result.outcome, "succeeded")
        runner.probe.assert_called_once_with(self.context)
        runner.start.assert_called_once()

    def test_cli_reset_reuses_its_execution_lease(self):
        self.task()
        sync(self.context)
        task_id = pr.read_tasks_jsonl(self.context.tasks_file)[0]["id"]
        pr._persist_task_update(self.context.tasks_file, task_id, {"status": "failed"})
        self.invoke("reset", "--project", "one", "--task-id", task_id)
        self.assertEqual(pr.read_tasks_jsonl(self.context.tasks_file)[0]["status"], "todo")

    def test_platform_run_binding_persists_before_spawn_and_through_terminal(self):
        self.task()
        sync(self.context)
        import flowforge_pool_migration as migration

        migration.apply_import(self.context, actor="test")
        rows = pr.read_tasks_jsonl(self.context.tasks_file)
        task_ref = TaskRef.from_json(rows[0]["platform_task_ref"])
        output = self.workspace / "binding-output.md"
        output.write_text("# Binding output\n")
        request = RunnerRequest(
            AttemptRef(
                str(self.workspace),
                str(self.context.tasks_file),
                str(rows[0]["id"]),
                "attempt-binding",
                None,
            ),
            "s0",
            self.workspace,
            "run",
            (),
            (ArtifactRef("output", output, None, True),),
            StepSnapshot(
                "review",
                "codex",
                "runtime",
                None,
                None,
                None,
                {},
                "snapshot-digest",
                frozenset(),
            ),
            (),
            30,
            None,
        )
        runner = mock.Mock()
        runner.preflight.return_value = RunnerReport(True, (), {}, None)
        runner.start.side_effect = lambda start_request, sink: (
            self.assertIn("platform_run_id", self._history_entry(rows[0]["id"])),
            sink(
                RunnerEvent(
                    start_request.ref,
                    start_request.step_id,
                    1,
                    "2026-12-08T00:00:00+00:00",
                    "process",
                    {"pid": 123, "identity": "fixture:codex"},
                )
            ),
            mock.Mock(wait=lambda: RunnerResult("succeeded", None, 0, None, True, ())),
        )[-1]
        lease = acquire_execution(self.context)
        assert lease is not None
        self.addCleanup(lease.close)
        with mock.patch.object(Path, "home", return_value=self.base):
            result = dispatch_runner_step(self.context, lease, request, runner, lambda _: None)
            attempts.accept_step_outputs(
                self.context,
                request.ref,
                "s0",
                {output: hashlib.sha256(output.read_bytes()).hexdigest()},
                lease=lease,
            )
            attempts.finalize_attempt(
                self.context,
                request.ref,
                "succeeded",
                lease=lease,
            )
        self.assertEqual(result.outcome, "succeeded")
        runner.start.assert_called_once()
        entry = self._history_entry(rows[0]["id"])
        run_id = entry["platform_run_id"]
        run_ref = attempts.platform_run_ref(entry, task_ref)
        self.assertEqual(run_ref.task, task_ref)
        self.assertEqual(str(run_ref.run_id), run_id)

    def _history_entry(self, task_id):
        row = pr.read_tasks_jsonl(self.context.tasks_file)[0]
        self.assertEqual(row["id"], task_id)
        matches = [
            entry
            for entry in row["history"]
            if entry.get("ref", {}).get("attempt_id") == "attempt-binding"
        ]
        self.assertEqual(len(matches), 1)
        return matches[0]

    def test_runner_list_never_starts_model(self):
        with mock.patch("subprocess.Popen", side_effect=AssertionError("process started")):
            response = self.invoke("runner", "list", "--project", "one")
        reports = response["runners"]
        self.assertEqual([report["runner"] for report in reports], ["opencode", "codex"])
        self.assertTrue(reports[0]["available"])
        self.assertFalse(reports[1]["available"])
        for name in ("model", "instructions", "config"):
            self.assertEqual(reports[1]["capabilities"][name]["state"], "unverified")
        self.assertEqual(reports[1]["capabilities"]["codex_home"]["state"], "unsupported")

    def test_runner_report_does_not_leak_secrets(self):
        self.register("unavailable", self.workspace, self.inbox)
        path = self.root / "projects" / "unavailable.json"
        data = json.loads(path.read_text())
        data["opencode_bin"] = str(self.base / "PRIVATE_FIXTURE_SECRET")
        atomic_json(path, data)
        response = self.invoke("runner", "show", "opencode", "--project", "unavailable")
        self.assertNotIn("PRIVATE_FIXTURE_SECRET", repr(response))
        report = response["runner"]
        self.assertEqual(report["schema_version"], 1)
        self.assertFalse(report["available"])

    def test_runner_report_accepts_explicit_cli_runtime(self):
        with mock.patch("subprocess.Popen", side_effect=AssertionError("process started")):
            response = self.invoke(
                "runner",
                "show",
                "codex",
                "--project",
                "one",
                "--codex-bin",
                str(self.binary),
                "--codex-home",
                str(self.base),
            )
        runner = response["runner"]
        self.assertTrue(runner["available"])
        self.assertEqual(runner["capabilities"]["codex_home"]["state"], "supported")
        for name in ("model", "instructions", "config"):
            self.assertEqual(runner["capabilities"][name]["state"], "unverified")

    def test_mixed_runner_pipeline_uses_artifacts(self):
        steps = self.workflow("mixed")
        steps.append(
            {
                "id": "second",
                "label": "Second step",
                "runner": "codex",
                "role": "planner",
                "native_binding": "runtime",
            }
        )
        atomic_json(self.root / "workflows" / "mixed.json", {"steps": steps})
        context = replace(
            self.context, workflow="mixed", codex=str(self.binary), codex_home=self.base
        )
        self.task()
        sync(context)
        task_id = pr.read_tasks_jsonl(context.tasks_file)[0]["id"]
        inputs = []
        requests = []

        def fake_runner(name, **kwargs):
            adapter = mock.Mock()
            adapter.probe.return_value = offline_codex_report()
            adapter.preflight.return_value = RunnerReport(True, (), {}, None)

            def start(request, sink):
                requests.append(request)
                inputs.append(request.inputs[0].path.read_text())
                request.outputs[0].path.write_text(f"artifact from {name}")
                event = RunnerEvent(
                    request.ref,
                    request.step_id,
                    1,
                    "2026-12-08T00:00:00+00:00",
                    "process",
                    {"pid": 123, "identity": f"fixture:{name}"},
                )
                sink(event)
                session = SessionRef(name, request.ref.workspace, f"ses-{name}", None)
                attempt = mock.Mock()
                attempt.wait.return_value = RunnerResult("succeeded", None, 0, session, True, ())
                return attempt

            adapter.start.side_effect = start
            return adapter

        lease = Execution.open(context)
        self.assertIsNotNone(lease)
        with (
            lease,
            mock.patch.object(Path, "home", return_value=self.base),
            mock.patch("flowforge_execution.get_runner", side_effect=fake_runner),
            mock.patch("flowforge_runners.get_runner", side_effect=fake_runner),
        ):
            result = lease.run_task(task_id)
        self.assertTrue(result.ok, result.message)
        self.assertEqual(inputs, ["# A task", "artifact from opencode"])
        self.assertEqual([request.snapshot.runner for request in requests], ["opencode", "codex"])
        self.assertIsNone(requests[1].resume)
        row = pr.read_tasks_jsonl(context.tasks_file)[0]
        self.assertEqual(len(row["history"]), 1)
        self.assertEqual(row["history"][0]["phase"], "terminal")

    def test_output_required_after_adapter_success(self):
        steps = self.workflow("missing-output")
        steps.append(
            {
                "id": "second",
                "label": "Second step",
                "runner": "codex",
                "role": "planner",
                "native_binding": "runtime",
            }
        )
        atomic_json(self.root / "workflows" / "missing-output.json", {"steps": steps})
        context = replace(
            self.context, workflow="missing-output", codex=str(self.binary), codex_home=self.base
        )
        self.task()
        sync(context)
        task_id = pr.read_tasks_jsonl(context.tasks_file)[0]["id"]
        started = []

        def fake_runner(name, **kwargs):
            adapter = mock.Mock()
            adapter.probe.return_value = offline_codex_report()
            adapter.preflight.return_value = RunnerReport(True, (), {}, None)

            def start(request, sink):
                started.append(name)
                sink(
                    RunnerEvent(
                        request.ref,
                        request.step_id,
                        1,
                        "2026-12-08T00:00:00+00:00",
                        "process",
                        {"pid": 123, "identity": f"fixture:{name}"},
                    )
                )
                attempt = mock.Mock()
                attempt.wait.return_value = RunnerResult(
                    "succeeded",
                    None,
                    0,
                    SessionRef(name, request.ref.workspace, f"ses-{name}", None),
                    True,
                    (),
                )
                return attempt

            adapter.start.side_effect = start
            return adapter

        lease = Execution.open(context)
        self.assertIsNotNone(lease)
        with (
            lease,
            mock.patch.object(Path, "home", return_value=self.base),
            mock.patch("flowforge_execution.get_runner", side_effect=fake_runner),
            mock.patch("flowforge_runners.get_runner", side_effect=fake_runner),
        ):
            result = lease.run_task(task_id)
        self.assertFalse(result.ok)
        self.assertIn("required output artifact", result.message)
        self.assertEqual(started, ["opencode"])
        row = pr.read_tasks_jsonl(context.tasks_file)[0]
        self.assertNotIn("s0", row["checkpoints"])
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["history"][0]["phase"], "terminal")
        self.assertEqual(row["history"][0]["outcome"], "failed")

    def test_fingerprint_drift_invalidates_downstream(self):
        workflow_path = self.root / "workflows" / "drift.json"
        steps = self.workflow("drift")
        steps.append(
            {
                "id": "second",
                "label": "Second step",
                "runner": "codex",
                "role": "planner",
                "native_binding": "runtime",
            }
        )
        atomic_json(workflow_path, {"steps": steps})
        context = replace(
            self.context, workflow="drift", codex=str(self.binary), codex_home=self.base
        )
        self.task()
        sync(context)
        task_id = pr.read_tasks_jsonl(context.tasks_file)[0]["id"]
        requests = []

        def fake_runner(name, **kwargs):
            adapter = mock.Mock()
            adapter.probe.return_value = offline_codex_report()
            adapter.preflight.return_value = RunnerReport(True, (), {}, None)

            def start(request, sink):
                requests.append(request)
                if name == "opencode":
                    request.outputs[0].path.write_text("artifact from opencode")
                    changed = [dict(step) for step in steps]
                    changed[-1]["role"] = "reviewer"
                    atomic_json(workflow_path, {"steps": changed})
                sink(
                    RunnerEvent(
                        request.ref,
                        request.step_id,
                        1,
                        "2026-12-08T00:00:00+00:00",
                        "process",
                        {"pid": 123, "identity": f"fixture:{name}"},
                    )
                )
                attempt = mock.Mock()
                attempt.wait.return_value = RunnerResult(
                    "succeeded",
                    None,
                    0,
                    SessionRef(name, request.ref.workspace, f"ses-{name}", None),
                    True,
                    (),
                )
                return attempt

            adapter.start.side_effect = start
            return adapter

        lease = Execution.open(context)
        self.assertIsNotNone(lease)
        with (
            lease,
            mock.patch.object(Path, "home", return_value=self.base),
            mock.patch("flowforge_execution.get_runner", side_effect=fake_runner),
            mock.patch("flowforge_runners.get_runner", side_effect=fake_runner),
        ):
            result = lease.run_task(task_id)
        self.assertFalse(result.ok)
        self.assertIn("snapshot changed", result.message)
        self.assertEqual([request.snapshot.runner for request in requests], ["opencode"])
        row = pr.read_tasks_jsonl(context.tasks_file)[0]
        self.assertIn("s0", row["checkpoints"])
        self.assertNotIn("second", row["checkpoints"])
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["history"][0]["phase"], "terminal")
        self.assertEqual(row["history"][0]["outcome"], "failed")
