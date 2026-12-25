"""Foreground dispatch through a disposable native executable and real journal."""

import json
import os
import signal
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from unittest.mock import patch
from uuid import uuid4

from tests import _bootstrap as _bootstrap

# isort: split

import flowforge_attempts as attempts
import flowforge_dispatch as native
import pipeline_runner as runner
from flowforge_admission import candidate
from flowforge_coordinator_offline import Grant, OfflineCoordinator
from flowforge_execution import Execution
from flowforge_run_workspace import PilotReservation
from flowforge_storage import read_tasks_jsonl, write_tasks_jsonl
from tests.support.projects import ProjectCase


class DispatchTests(ProjectCase):
    def setUp(self):
        super().setUp()
        os.environ["HOME"] = str(self.base)
        os.environ["XDG_CONFIG_HOME"] = str(self.base / ".config")
        for args in (["init", "-q"], ["commit", "--allow-empty", "-qm", "base"]):
            subprocess.run(
                ["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid", *args],
                check=True,
                cwd=self.workspace,
            )
        (self.workspace / ".git/info/exclude").write_text("pause\nfail\ncalls.jsonl\n")
        self.task()
        self.invoke("sync", "--project", "one")
        self.invoke("pool", "import", "--project", "one", "--apply", "--actor", "fixture")
        self.queue = self.context.tasks_file
        self.calls = self.workspace / "calls.jsonl"
        task = read_tasks_jsonl(self.queue)[0]["id"]
        self.grant = Grant(
            uuid4(),
            candidate("one", task).target,
            int(time.time()) + 120,
            60,
            None,
            unknown_cost_one_run=True,
        )
        native.initialize()

    def tick(self):
        return native.tick("one", self.grant, allow_unknown_cost=True)

    def test_native_terminal_history_exactly_once(self):
        result = self.tick()
        self.assertEqual(result.state, "succeeded")
        row = read_tasks_jsonl(self.queue)[0]
        self.assertEqual(len(row["history"]), 1)
        entry = row["history"][0]
        self.assertEqual(entry["platform_run_id"], str(result.plan.run.run_id))
        self.assertEqual(entry["ref"]["request_id"], str(self.grant.request))
        self.assertNotIn("run_snapshot", entry)
        self.assertTrue(all(s["result"]["cleanup_confirmed"] for s in entry["steps"]))
        self.assertEqual(len(self.calls.read_text().splitlines()), 3)
        self.assertEqual(self.tick(), result)
        self.assertEqual(native.reconcile("one", self.grant.request), result)
        self.assertEqual(len(self.calls.read_text().splitlines()), 3)
        with self.assertRaises(ValueError):
            native.stop("one", result.plan.run)

    def test_budget_pause_and_busy_pilot(self):
        with self.assertRaisesRegex(ValueError, "budget_unenforceable"):
            native.tick("one", self.grant, allow_unknown_cost=False)
        hard = replace(self.grant, max_cost_micros=0, unknown_cost_one_run=False)
        with self.assertRaisesRegex(ValueError, "budget_unenforceable"):
            native.tick("one", hard, allow_unknown_cost=True)
        with self.assertRaises(ValueError):
            Grant.parse({**hard.json(), "max_cost_micros": None})
        native.set_paused("one", True)
        self.assertTrue(native.is_paused("one"))
        with self.assertRaisesRegex(ValueError, "paused"):
            self.tick()
        native.set_paused("one", False)
        permit = PilotReservation.acquire(native._reservation_root(), owner={"task_id": "other"})
        self.addCleanup(permit.release, "terminal")
        with self.assertRaisesRegex(ValueError, "already active"):
            self.tick()
        self.assertEqual(self.tick().state, "not_dispatched")
        self.assertFalse(self.calls.exists())

    def test_final_admission_under_lease_rejects_changed_inputs(self):
        original = native.admission
        calls = []

        def check(project, task):
            calls.append(task)
            if len(calls) == 2:
                self.assertIsNone(Execution.open(self.context))
                self.task(text="changed")
            return original(project, task)

        with patch.object(native, "admission", check), self.assertRaisesRegex(ValueError, "stale"):
            self.tick()
        self.assertEqual(self.tick().state, "not_dispatched")
        self.assertFalse(self.calls.exists())

    def test_reconcile_after_lost_reply_and_reject_conflicting_evidence(self):
        with patch.object(OfflineCoordinator, "reconcile", side_effect=InterruptedError):
            with self.assertRaises(InterruptedError):
                self.tick()
        rows = read_tasks_jsonl(self.queue)
        entry = rows[0]["history"][0]
        for record, field, invalid in (
            (entry, "attempt_id", "unrelated"),
            (entry["steps"][0]["inputs"][0], "digest", "0" * 64),
            (entry["steps"][-1]["snapshot"], "runner", "codex"),
        ):
            original = record[field]
            record[field] = invalid
            write_tasks_jsonl(self.queue, rows)
            self.assertEqual(self.tick().state, "unknown")
            record[field] = original
        original = entry["platform_run_id"]
        entry["platform_run_id"] = str(uuid4())
        write_tasks_jsonl(self.queue, rows)
        self.assertEqual(self.tick().state, "unknown")
        entry["platform_run_id"] = original
        entry["steps"][0]["result"]["cleanup_confirmed"] = False
        write_tasks_jsonl(self.queue, rows)
        self.assertEqual(native.reconcile("one", self.grant.request).state, "unknown")
        entry["steps"][0]["result"]["cleanup_confirmed"] = True
        write_tasks_jsonl(self.queue, rows)
        self.assertEqual(native.reconcile("one", self.grant.request).state, "succeeded")
        self.assertEqual(len(self.calls.read_text().splitlines()), 3)

    def test_guard_rejected_before_handoff(self):
        guard = attempts.workspace_guard_path(self.context)
        guard.parent.mkdir(parents=True, exist_ok=True)
        guard.write_text("{}")
        with self.assertRaisesRegex(ValueError, "guard"):
            self.tick()
        self.assertEqual(self.tick().state, "not_dispatched")
        self.assertFalse(self.calls.exists())

    def test_reloaded_selection_rechecked_before_mutation(self):
        original = Execution.run_task

        def change(lease, *args, **kwargs):
            rows = read_tasks_jsonl(self.queue)
            rows[0]["run_steps"] = ["concept"]
            write_tasks_jsonl(self.queue, rows)
            return original(lease, *args, **kwargs)

        with patch.object(Execution, "run_task", change):
            self.assertEqual(self.tick().state, "unknown")
        self.assertEqual(read_tasks_jsonl(self.queue)[0]["status"], "todo")
        self.assertFalse(self.calls.exists())

    def test_source_rechecked_after_native_prepare(self):
        original = runner.prepare_step

        def change(*args, **kwargs):
            original(*args, **kwargs)
            self.task(text="replaced after prepare")

        with patch.object(runner, "prepare_step", change):
            self.assertEqual(self.tick().state, "unknown")
        self.assertFalse(self.calls.exists())

    def test_prepared_environment_is_bound_at_spawn(self):
        original = runner.prepare_step

        def change(*args, **kwargs):
            original(*args, **kwargs)
            staged = next(self.context.runs_dir.glob("*.opencode/agents/concept-plan.md"))
            staged.write_text("changed prompt")

        with patch.object(runner, "prepare_step", change):
            self.assertEqual(self.tick().state, "unknown")
        self.assertFalse(self.calls.exists())

    def test_first_spawn_rechecks_workspace_after_prepare(self):
        original = runner.prepare_step

        def change(*args, **kwargs):
            original(*args, **kwargs)
            (self.workspace / "unapproved").touch()

        with patch.object(runner, "prepare_step", change):
            self.assertEqual(self.tick().state, "unknown")
        self.assertFalse(self.calls.exists())

    def test_deadline_during_prepare_prevents_spawn(self):
        original = runner.prepare_step
        with patch.object(native, "time", wraps=time) as clock:

            def expire(*args, **kwargs):
                original(*args, **kwargs)
                clock.monotonic.return_value = time.monotonic() + 120

            with patch.object(runner, "prepare_step", expire):
                self.assertEqual(self.tick().state, "unknown")
        self.assertFalse(self.calls.exists())

    def test_stop_during_prepare_prevents_spawn(self):
        original = runner.prepare_step

        def interrupt(*args, **kwargs):
            original(*args, **kwargs)
            native.stop("one", native.receipt("one", self.grant.request).plan.run)

        with patch.object(runner, "prepare_step", interrupt):
            self.assertEqual(self.tick().state, "unknown")
        self.assertFalse(self.calls.exists())

    def test_repair_interrupted_terminal_writes_only_for_matching_guard(self):
        with (
            patch.object(attempts, "_remove_guard"),
            patch.object(OfflineCoordinator, "reconcile", side_effect=InterruptedError),
            self.assertRaises(InterruptedError),
        ):
            self.tick()
        rows = read_tasks_jsonl(self.queue)
        outputs = rows[0].pop("outputs")
        rows[0]["status"] = "running"
        write_tasks_jsonl(self.queue, rows)
        guard = attempts.workspace_guard_path(self.context)
        original = guard.read_text()
        guard.write_text(json.dumps({**json.loads(original), "process": None}))
        self.assertEqual(self.tick().state, "unknown")
        self.assertEqual(read_tasks_jsonl(self.queue), rows)
        guard.write_text(original)
        self.assertEqual(self.tick().state, "succeeded")
        self.assertFalse(guard.exists())
        repaired = read_tasks_jsonl(self.queue)[0]
        self.assertEqual(repaired["status"], "done")
        self.assertEqual(repaired["outputs"], outputs)
        self.assertEqual(len(self.calls.read_text().splitlines()), 3)

    def test_reconciliation_leaves_newer_attempt_unchanged(self):
        with (
            patch.object(OfflineCoordinator, "reconcile", side_effect=InterruptedError),
            self.assertRaises(InterruptedError),
        ):
            self.tick()
        rows = read_tasks_jsonl(self.queue)
        rows[0].update(status="running", attempt_id="newer", execution_request_id=str(uuid4()))
        write_tasks_jsonl(self.queue, rows)
        self.assertEqual(self.tick().state, "succeeded")
        self.assertEqual(read_tasks_jsonl(self.queue), rows)

    def test_durable_stop_reaches_live_owner(self):
        (self.workspace / "pause").touch()
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(self.tick)
            limit = time.monotonic() + 5
            while not self.calls.exists() and not future.done() and time.monotonic() < limit:
                time.sleep(0.01)
            self.assertTrue(self.calls.exists())
            current = native.receipt("one", self.grant.request)
            with self.assertRaises(ValueError):
                native.stop("one", replace(current.plan.run, run_id=uuid4()))
            native.stop("one", current.plan.run)
            result = future.result(timeout=5)
            self.assertEqual(result.state, "cancelled")
            self.assertEqual(result.stop_status, "delivered")
        self.assertEqual(len(self.calls.read_text().splitlines()), 1)

    def test_deadline_cancels_native_process_without_external_tick(self):
        (self.workspace / "pause").touch()
        self.grant = replace(self.grant, max_seconds=2)
        result = self.tick()
        self.assertEqual(result.state, "cancelled")
        self.assertEqual(len(self.calls.read_text().splitlines()), 1)
        entry = read_tasks_jsonl(self.queue)[0]["history"][0]
        self.assertTrue(entry["steps"][0]["result"]["cleanup_confirmed"])

    def test_foreground_signals_cancel_and_restore_handlers(self):
        (self.workspace / "pause").touch()
        old = {sig: signal.getsignal(sig) for sig in (signal.SIGTERM, signal.SIGINT)}

        def interrupt():
            limit = time.monotonic() + 5
            while not self.calls.exists() and time.monotonic() < limit:
                time.sleep(0.01)
            self.assertTrue(self.calls.exists())
            for sig, previous in old.items():
                handler = signal.getsignal(sig)
                self.assertIsNot(handler, previous)
                assert callable(handler)
                handler(sig, None)

        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(interrupt)
            self.assertEqual(self.tick().state, "cancelled")
            future.result()
        for sig, previous in old.items():
            self.assertIs(signal.getsignal(sig), previous)

    def test_pause_between_claim_and_dispatch_and_missing_request(self):
        with self.assertRaisesRegex(ValueError, "Unknown coordinator request"):
            native.receipt("one", uuid4())
        original = OfflineCoordinator.authorize_dispatch

        def pause(journal, plan, validate):
            native.set_paused("one", True)
            return original(journal, plan, validate)

        with patch.object(OfflineCoordinator, "authorize_dispatch", pause):
            self.assertEqual(self.tick().state, "not_dispatched")
        self.assertFalse(self.calls.exists())

    def test_ambiguous_handoff_never_replayed(self):
        with patch.object(Execution, "run_task", side_effect=InterruptedError) as run:
            self.assertEqual(self.tick().state, "unknown")
            self.assertEqual(self.tick().state, "unknown")
            self.assertEqual(run.call_count, 1)
        self.assertEqual(
            json.loads((native._reservation_root() / "reservation.json").read_text())["phase"],
            "unknown",
        )
        with self.assertRaisesRegex(ValueError, "slot"):
            native.tick("one", replace(self.grant, request=uuid4()), allow_unknown_cost=True)
        self.assertFalse(self.calls.exists())
