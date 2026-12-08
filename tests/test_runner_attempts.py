"""Durable admission: crashes must never authorize a second native dispatch."""

from __future__ import annotations

import fcntl
import hashlib
import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock
from uuid import uuid4

from tests import _bootstrap as _bootstrap

# isort: split

import flowforge_attempts as attempts
import flowforge_storage as storage
from flowforge_config import RuntimeContext
from flowforge_execution import ConfigurationError, Execution, dispatch_runner_step
from flowforge_requests import native_attempt
from flowforge_runners import (
    ArtifactRef,
    AttemptRef,
    RunnerEvent,
    RunnerReport,
    RunnerRequest,
    RunnerResult,
    StepSnapshot,
)
from flowforge_sync import reset_task


class RunnerAdmissionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.addCleanup(mock.patch.stopall)
        mock.patch.object(Path, "home", return_value=self.base).start()
        self.workspace = self.base / "workspace"
        self.workspace.mkdir()
        self.context = RuntimeContext(
            "one",
            self.workspace,
            self.base / "queue.jsonl",
            self.base / "runs",
            self.base / "config",
        )
        storage.write_tasks_jsonl(self.context.tasks_file, [{"id": "one"}, {"id": "two"}])
        self.lease = storage.acquire_execution(self.context)
        assert self.lease is not None
        self.addCleanup(self.lease.close)
        self.request = self.make_request()
        self.spawn_count = 0

    def make_request(self, *, step="concept", attempt="attempt-1", task="one", context=None):
        context = context or self.context
        return RunnerRequest(
            AttemptRef(str(context.workspace), str(context.tasks_file), task, attempt, "request-1"),
            step,
            context.workspace,
            "private message",
            (),
            (),
            StepSnapshot(
                "planner", "opencode", "planner", "model", "instructions", "config", {}, step
            ),
            ("permission-ref",),
            30,
            None,
        )

    def result(self, outcome="succeeded", cleanup=True):
        return RunnerResult(outcome, None, 0, None, cleanup, ())

    def prepare(self, request=None, *, spawn=True):
        request = request or self.request
        attempts.prepare_step(self.context, request, lease=self.lease)
        if spawn:
            attempts.record_spawn(
                self.context, request.ref, request.step_id, 123, "boot:start:123", lease=self.lease
            )

    def finish(self, result=None):
        attempts.finish_step(
            self.context, self.request.ref, "concept", result or self.result(), lease=self.lease
        )

    def rows(self):
        return storage.read_tasks_jsonl(self.context.tasks_file)

    def admission(self, task="one", context=None, lease=None):
        attempts.assert_dispatch_allowed(context or self.context, task, lease=lease or self.lease)
        self.spawn_count += 1

    def test_reset_cannot_clear_unresolved_attempt(self):
        self.prepare()
        self.finish(self.result(outcome="unknown"))
        self.assertFalse(attempts.workspace_guard_path(self.context).exists())
        before = self.rows()
        self.lease.close()

        with self.assertRaisesRegex(ValueError, "Unresolved runner history"):
            reset_task(self.context, "one")

        self.assertEqual(self.rows(), before)
        reset_task(self.context, "two")
        self.assertEqual(self.rows()[1]["status"], "todo")

    def test_recovery_does_not_clear_guard(self):
        storage.update_task(self.context.tasks_file, "one", {"status": "running"})
        storage.update_task(self.context.tasks_file, "two", {"status": "running"})
        self.prepare()
        guard_path = attempts.workspace_guard_path(self.context)
        guarded = guard_path.read_bytes()

        self.assertEqual(attempts.recover_stale_attempts(self.context, lease=self.lease), [])
        self.assertEqual(guard_path.read_bytes(), guarded)
        self.assertEqual([row["status"] for row in self.rows()], ["running", "running"])

        self.finish(self.result(outcome="unknown"))
        self.assertFalse(guard_path.exists())
        self.assertEqual(attempts.recover_stale_attempts(self.context, lease=self.lease), ["two"])
        self.assertEqual([row["status"] for row in self.rows()], ["running", "failed"])

    def test_unknown_blocks_fresh_session_and_reset(self):
        storage.update_task(self.context.tasks_file, "one", {"status": "failed"})
        self.prepare()
        self.finish(self.result(outcome="unknown"))
        before = self.rows()
        self.lease.close()

        execution = Execution.open(self.context)
        assert execution is not None
        with execution, mock.patch("flowforge_execution.preflight") as preflight:
            with self.assertRaisesRegex(ConfigurationError, "Unresolved runner history"):
                execution.run_task("one", fresh_session=True)
            preflight.assert_not_called()
        with self.assertRaisesRegex(ValueError, "Unresolved runner history"):
            reset_task(self.context, "one")
        self.assertEqual(self.rows(), before)

    def test_api_projection_distinguishes_native_evidence_from_accepted_outcome(self):
        record = {
            "native_queue": str(self.context.tasks_file),
            "task_id": self.request.ref.task_id,
            "request_id": self.request.ref.request_id,
        }
        self.prepare()
        self.finish()
        projected = native_attempt(record)
        self.assertIsNotNone(projected)
        self.assertFalse(projected["terminal"])
        attempts.finalize_attempt(self.context, self.request.ref, "failed", lease=self.lease)
        projected = native_attempt(record)
        self.assertTrue(projected["terminal"])
        self.assertFalse(projected["ok"])
        self.assertEqual(projected["attempt_id"], self.request.ref.attempt_id)

    def test_native_dispatch_seals_guard_before_start(self):
        spawned = mock.Mock()
        spawned.wait.return_value = self.result()
        runner = mock.Mock()
        runner.preflight.return_value = RunnerReport(True, (), {}, None)
        path = attempts.workspace_guard_path(self.context)

        def start(request, sink):
            self.assertEqual(json.loads(path.read_text())["phase"], "intent")
            self.assertEqual(self.rows()[0]["history"][0]["phase"], "prepared")
            sink(
                RunnerEvent(
                    request.ref,
                    request.step_id,
                    1,
                    "2026-12-08T00:00:00+00:00",
                    "process",
                    {"pid": 123, "identity": "fixture:start"},
                )
            )
            return spawned

        runner.start.side_effect = start
        self.assertEqual(
            dispatch_runner_step(self.context, self.lease, self.request, runner, lambda _: None),
            spawned.wait.return_value,
        )
        spawned.close.assert_called_once_with()
        step = self.rows()[0]["history"][0]["steps"][0]
        self.assertEqual(step["process"]["pid"], 123)
        self.assertEqual(step["result"]["outcome"], "succeeded")
        self.assertTrue(path.exists())

    def test_input_drift_denies_dispatch_before_reservation(self):
        source = self.base / "task.md"
        source.write_bytes(b"selected version")
        digest = hashlib.sha256(source.read_bytes()).hexdigest()
        request = replace(self.request, inputs=(ArtifactRef("task", source, digest, True),))
        source.write_bytes(b"changed before spawn")
        with self.assertRaisesRegex(ValueError, "input.*digest"):
            self.prepare(request)
        self.assertFalse(attempts.workspace_guard_path(self.context).exists())
        self.assertNotIn("history", self.rows()[0])

    def test_unverified_required_capability_denies_dispatch(self):
        snapshot = replace(self.request.snapshot, requires=frozenset({"native_roles"}))
        request = replace(self.request, snapshot=snapshot)
        runner = mock.Mock()
        runner.probe.return_value = RunnerReport(True, (), {}, None)
        with self.assertRaisesRegex(ConfigurationError, "native_roles"):
            dispatch_runner_step(self.context, self.lease, request, runner, lambda _: None)
        runner.start.assert_not_called()
        self.assertFalse(attempts.workspace_guard_path(self.context).exists())

    def test_alias_roots_share_guard(self):
        alias = self.base / "alias"
        alias.symlink_to(self.workspace, target_is_directory=True)
        other = replace(
            self.context,
            workspace=alias,
            config_dir=self.base / "other-config",
            runs_dir=self.base / "other-state",
        )
        self.assertEqual(
            attempts.workspace_guard_path(self.context), attempts.workspace_guard_path(other)
        )
        self.prepare()
        self.lease.close()
        lease = storage.acquire_execution(other)
        self.addCleanup(lease.close)
        with self.assertRaises(ValueError):
            self.admission(context=other, lease=lease)
        self.assertEqual(self.spawn_count, 0)

    def test_two_queues_same_workspace_share_guard(self):
        self.prepare()
        other = replace(self.context, tasks_file=self.base / "other-queue.jsonl")
        storage.write_tasks_jsonl(other.tasks_file, [{"id": "two"}])
        self.lease.close()
        lease = storage.acquire_execution(other)
        self.addCleanup(lease.close)
        with self.assertRaises(ValueError):
            self.admission("two", other, lease)
        self.assertEqual(self.spawn_count, 0)

    def test_prepared_crash_blocks_spawn(self):
        real = attempts.atomic_json

        def fail_dispatch_intent(path, value):
            if value["phase"] == "intent":
                raise OSError("guard write failed")
            return real(path, value)

        with mock.patch.object(attempts, "atomic_json", side_effect=fail_dispatch_intent):
            with self.assertRaises(OSError):
                self.prepare()
        with self.assertRaises(ValueError):
            self.admission()
        self.assertEqual(self.spawn_count, 0)
        self.assertEqual(self.rows()[0]["history"][0]["phase"], "prepared")

    def test_atomic_write_failure_prevents_spawn(self):
        # Fail before replace, after replace (directory fsync), and at replace itself.
        for operation, index in (("fsync", 1), ("fsync", 2), ("replace", 1)):
            with self.subTest(operation=operation, index=index):
                real = getattr(storage.os, operation)
                calls = 0

                def fail(*args, fail_at=index, operation=real):
                    nonlocal calls
                    calls += 1
                    if calls == fail_at:
                        raise OSError("injected persistence failure")
                    return operation(*args)

                with mock.patch.object(storage.os, operation, side_effect=fail):
                    with self.assertRaises(OSError):
                        self.prepare()
                self.assertEqual(self.spawn_count, 0)
                # Clean only test fixtures, under the retained lease.
                storage.write_tasks_jsonl(self.context.tasks_file, [{"id": "one"}, {"id": "two"}])

    def test_cleanup_and_outcome_are_independent(self):
        self.prepare()
        self.finish(self.result("unknown", True))
        self.assertFalse(attempts.workspace_guard_path(self.context).exists())
        with self.assertRaises(ValueError):
            self.admission()
        self.admission("two")
        self.assertEqual(self.spawn_count, 1)
        self.assertNotEqual(self.rows()[0]["history"][0]["phase"], "terminal")

    def test_unconfirmed_cleanup_blocks_entire_workspace(self):
        self.prepare()
        self.finish(self.result("succeeded", False))
        with self.assertRaises(ValueError):
            self.admission("two")
        self.assertTrue(attempts.workspace_guard_path(self.context).exists())

    def test_history_failure_keeps_guard(self):
        self.prepare()
        with mock.patch.object(storage, "write_tasks_jsonl", side_effect=OSError("queue failed")):
            with self.assertRaises(OSError):
                self.finish(self.result("unknown", True))
        self.assertTrue(attempts.workspace_guard_path(self.context).exists())
        with self.assertRaises(ValueError):
            self.admission("two")

    def test_terminal_history_is_not_rewritten(self):
        self.prepare()
        self.finish()
        attempts.finalize_attempt(self.context, self.request.ref, "succeeded", lease=self.lease)
        before = self.context.tasks_file.read_bytes()
        attempts.finalize_attempt(self.context, self.request.ref, "succeeded", lease=self.lease)
        self.assertEqual(before, self.context.tasks_file.read_bytes())
        record = self.rows()[0]["history"][0]
        with self.assertRaises(ValueError):
            storage.upsert_runner_history(
                self.context.tasks_file, "one", "attempt-1", {**record, "outcome": "failed"}
            )
        self.assertEqual(before, self.context.tasks_file.read_bytes())
        self.admission()

    def test_platform_run_id_is_immutable_in_common_upsert(self):
        run_id = str(uuid4())
        storage.write_tasks_jsonl(
            self.context.tasks_file,
            [
                {
                    "id": "one",
                    "history": [
                        {
                            "runner_schema_version": 1,
                            "ref": {"attempt_id": "attempt-1"},
                            "platform_run_id": run_id,
                        }
                    ],
                }
            ],
        )
        storage.upsert_runner_history(
            self.context.tasks_file,
            "one",
            "attempt-1",
            {"runner_schema_version": 1, "ref": {"attempt_id": "attempt-1"}},
        )
        self.assertEqual(self.rows()[0]["history"][0]["platform_run_id"], run_id)
        with self.assertRaisesRegex(ValueError, "platform_run_id is immutable"):
            storage.upsert_runner_history(
                self.context.tasks_file,
                "one",
                "attempt-1",
                {
                    "runner_schema_version": 1,
                    "ref": {"attempt_id": "attempt-1"},
                    "platform_run_id": str(uuid4()),
                },
            )
        self.assertEqual(self.rows()[0]["history"][0]["platform_run_id"], run_id)

    def test_closed_or_wrong_lease_is_rejected(self):
        wrong = replace(self.context, runs_dir=self.base / "wrong-runs")
        with self.assertRaises(ValueError):
            attempts.assert_dispatch_allowed(wrong, "one", lease=self.lease)
        self.lease.close()
        with self.assertRaises(ValueError):
            self.prepare()
        self.assertNotIn("history", self.rows()[0])

    def test_released_handle_is_not_lease(self):
        fcntl.flock(self.lease.handles[0], fcntl.LOCK_UN)
        with self.assertRaises(ValueError):
            self.prepare()

    def test_multi_step_attempt_has_one_history_record_and_distinct_snapshots(self):
        self.prepare()
        self.finish()
        second = self.make_request(step="execution")
        self.prepare(second)
        attempts.finish_step(
            self.context, second.ref, second.step_id, self.result(), lease=self.lease
        )
        attempts.finalize_attempt(self.context, second.ref, "failed", lease=self.lease)
        history = self.rows()[0]["history"]
        self.assertEqual(len(history), 1)
        self.assertEqual(
            [s["snapshot"]["digest"] for s in history[0]["steps"]], ["concept", "execution"]
        )
        self.assertEqual(history[0]["outcome"], "failed")
        self.assertFalse(attempts.workspace_guard_path(self.context).exists())

    def test_same_step_prepare_never_authorizes_replay(self):
        self.prepare()
        with self.assertRaises(ValueError):
            self.prepare()
        self.finish()
        with self.assertRaises(ValueError):
            self.prepare()

    def test_required_previous_output_checked_before_next_step(self):
        output = self.base / "concept.md"
        self.request = replace(self.request, outputs=(ArtifactRef("concept", output, None, True),))
        self.prepare()
        self.finish()
        with self.assertRaises(ValueError):
            self.prepare(self.make_request(step="execution"))
        self.assertEqual(len(self.rows()[0]["history"][0]["steps"]), 1)

    def test_artifact_acceptance_binds_next_step_to_validated_output(self):
        output = self.base / "concept.md"
        self.request = replace(self.request, outputs=(ArtifactRef("concept", output, None, True),))
        self.prepare()
        self.finish()
        output.write_bytes(b"accepted content")
        next_request = self.make_request(step="execution")
        with self.assertRaisesRegex(ValueError, "not accepted"):
            self.prepare(next_request)
        with self.assertRaisesRegex(ValueError, "not accepted"):
            attempts.finalize_attempt(self.context, self.request.ref, "succeeded", lease=self.lease)
        digest = hashlib.sha256(output.read_bytes()).hexdigest()
        attempts.accept_step_outputs(
            self.context, self.request.ref, "concept", {output: digest}, lease=self.lease
        )
        output.write_bytes(b"changed content")
        with self.assertRaisesRegex(ValueError, "digest differs"):
            self.prepare(next_request)
        output.write_bytes(b"accepted content")
        self.prepare(next_request)

    def test_corrupt_guard_and_missing_history_block_read_only_inspection(self):
        path = attempts.workspace_guard_path(self.context)
        self.assertFalse(path.parent.exists())
        attempts.assert_dispatch_allowed(self.context, "one", lease=self.lease)
        self.assertFalse(path.parent.exists())
        self.prepare()
        path.write_text('{"schema_version": 999}')
        before = path.read_bytes()
        with self.assertRaises(ValueError):
            self.admission()
        self.assertEqual(before, path.read_bytes())
        self.assertEqual(self.spawn_count, 0)

    def test_process_session_evidence_is_scoped_and_safe(self):
        self.prepare()
        attempts.record_spawn(
            self.context, self.request.ref, "concept", 123, "boot:start:123", lease=self.lease
        )
        event = RunnerEvent(
            self.request.ref,
            "concept",
            1,
            "2026-12-07T00:00:00Z",
            "session",
            {"session_id": "native-1", "secret": "SENTINEL"},
        )
        attempts.record_observation(self.context, event, lease=self.lease)
        attempts.record_observation(self.context, event, lease=self.lease)
        record = self.rows()[0]["history"][0]
        self.assertEqual(record["steps"][0]["process"]["pid"], 123)
        self.assertEqual(record["steps"][0]["session"]["native_id"], "native-1")
        self.assertNotIn("SENTINEL", json.dumps(record))
        foreign = replace(event, ref=replace(self.request.ref, workspace=str(self.base)))
        with self.assertRaises(ValueError):
            attempts.record_observation(self.context, foreign, lease=self.lease)

    def test_guard_deletion_failure_keeps_admission_closed(self):
        self.prepare()
        self.finish()
        with mock.patch.object(Path, "unlink", side_effect=OSError("cannot remove guard")):
            with self.assertRaises(OSError):
                attempts.finalize_attempt(
                    self.context, self.request.ref, "succeeded", lease=self.lease
                )
        with self.assertRaises(ValueError):
            self.admission()
        attempts.finalize_attempt(self.context, self.request.ref, "succeeded", lease=self.lease)
        self.admission()

    def test_unknown_cannot_be_finalized_as_failure_or_success(self):
        self.prepare()
        self.finish(self.result("unknown", True))
        for outcome in ("succeeded", "failed", "unknown"):
            with self.subTest(outcome=outcome), self.assertRaises(ValueError):
                attempts.finalize_attempt(self.context, self.request.ref, outcome, lease=self.lease)

    def test_guard_persistence_failure_prevents_dispatch(self):
        real_write = attempts.atomic_json

        def fail_guard(path, value):
            if value["phase"] == "reserved":
                return real_write(path, value)
            with mock.patch.object(storage.os, "fsync", side_effect=OSError("guard fsync failed")):
                real_write(path, value)

        with mock.patch.object(attempts, "atomic_json", side_effect=fail_guard):
            with self.assertRaises(OSError):
                self.prepare()
                self.spawn_count += 1
        self.assertEqual(self.spawn_count, 0)
        with self.assertRaises(ValueError):
            self.admission()

    def test_unknown_reconciliation_receipt_allows_finalization_without_replay(self):
        self.prepare()
        self.finish(self.result("unknown", True))
        self.finish(self.result("failed", True))
        attempts.finalize_attempt(self.context, self.request.ref, "failed", lease=self.lease)
        self.assertEqual(len(self.rows()[0]["history"][0]["reconciliation_receipts"]), 1)
        self.admission()

    def test_guard_removal_directory_fsync_failure_has_durable_history(self):
        self.prepare()
        self.finish()
        with mock.patch.object(
            attempts, "_sync_directory", side_effect=OSError("directory fsync failed")
        ):
            with self.assertRaises(OSError):
                attempts.finalize_attempt(
                    self.context, self.request.ref, "succeeded", lease=self.lease
                )
        self.assertEqual(self.rows()[0]["history"][0]["phase"], "terminal")
        attempts.finalize_attempt(self.context, self.request.ref, "succeeded", lease=self.lease)
        self.admission()

    def test_missing_referenced_history_and_duplicate_ids_fail_closed(self):
        self.prepare()
        storage.write_tasks_jsonl(self.context.tasks_file, [{"id": "one"}])
        with self.assertRaises(ValueError):
            self.finish()
        with self.assertRaises(ValueError):
            self.admission()
        self.assertEqual(self.spawn_count, 0)

    def test_foreign_result_session_cannot_clear_guard(self):
        from flowforge_runners import SessionRef

        self.prepare()
        foreign = replace(
            self.result(), session=SessionRef("codex", str(self.workspace), "thread", None)
        )
        with self.assertRaises(ValueError):
            self.finish(foreign)
        self.assertTrue(attempts.workspace_guard_path(self.context).exists())

    def test_upsert_preserves_concurrent_queue_edits_and_legacy_history(self):
        storage.update_task(self.context.tasks_file, "one", {"history": [{"outcome": "legacy"}]})
        self.prepare()
        storage.update_task(self.context.tasks_file, "one", {"title": "edited"})
        self.finish()
        row = self.rows()[0]
        self.assertEqual(row["title"], "edited")
        self.assertEqual(row["history"][0], {"outcome": "legacy"})
        self.assertEqual(len(row["history"]), 2)

    def test_guard_retains_native_identity_for_reconciliation(self):
        self.prepare(spawn=False)
        attempts.record_spawn(
            self.context, self.request.ref, "concept", 321, "boot:start:321", lease=self.lease
        )
        event = RunnerEvent(
            self.request.ref,
            "concept",
            1,
            "2026-12-07T00:00:00Z",
            "session",
            {"session_id": "session-1"},
        )
        attempts.record_observation(self.context, event, lease=self.lease)
        guard = json.loads(attempts.workspace_guard_path(self.context).read_text())
        self.assertEqual(guard["process"], {"pid": 321, "identity": "boot:start:321"})
        self.assertEqual(guard["session"]["native_id"], "session-1")
        self.assertNotIn("private message", json.dumps(guard))

    def test_completed_native_step_evidence_is_immutable(self):
        self.prepare()
        self.finish()
        before = self.context.tasks_file.read_bytes()
        with self.assertRaises(ValueError):
            self.finish(replace(self.result(), return_code=9))
        self.assertEqual(before, self.context.tasks_file.read_bytes())

    def test_guard_failure_after_history_blocks_alternate_queue(self):
        real = attempts.atomic_json
        calls = 0

        def fail_second(path, value):
            nonlocal calls
            calls += 1
            # Existing implementation has only a post-history write; fixed
            # implementation first reserves globally, then seals dispatch intent.
            if value.get("phase") == "intent":
                raise OSError("dispatch guard write failed")
            return real(path, value)

        with mock.patch.object(attempts, "atomic_json", side_effect=fail_second):
            with self.assertRaises(OSError):
                self.prepare()
        self.lease.close()
        other = replace(self.context, tasks_file=self.base / "queue-b.jsonl")
        storage.write_tasks_jsonl(other.tasks_file, [{"id": "one"}])
        lease = storage.acquire_execution(other)
        self.addCleanup(lease.close)
        with self.assertRaises(ValueError):
            self.admission(context=other, lease=lease)
        self.assertEqual(self.spawn_count, 0)

    def test_malformed_terminal_history_never_authorizes_dispatch(self):
        self.prepare()
        self.finish()
        attempts.finalize_attempt(self.context, self.request.ref, "succeeded", lease=self.lease)
        valid = self.rows()
        for mutate in (
            lambda r: r.pop("outcome"),
            lambda r: r.update(outcome="unknown"),
            lambda r: r["steps"][0]["result"].update(return_code=True),
            lambda r: r["steps"][0]["result"].update(session={"secret": "TOKEN"}),
            lambda r: r["steps"][0].update(observations="corrupt"),
        ):
            with self.subTest(mutate=mutate):
                rows = json.loads(json.dumps(valid))
                mutate(rows[0]["history"][0])
                storage.write_tasks_jsonl(self.context.tasks_file, rows)
                with self.assertRaises(ValueError):
                    self.admission()
        self.assertEqual(self.spawn_count, 0)

    def test_session_turn_identity_rejects_structures_and_secret_text(self):
        self.prepare()
        before = self.context.tasks_file.read_bytes()
        for turn_id in ({"secret": "TOKEN"}, ["TOKEN"], "TOKEN\nsecret", "x" * 1025):
            event = RunnerEvent(
                self.request.ref,
                "concept",
                1,
                "2026-12-07T00:00:00Z",
                "session",
                {"session_id": "s", "turn_id": turn_id},
            )
            with self.subTest(turn_id=turn_id), self.assertRaises(ValueError):
                attempts.record_observation(self.context, event, lease=self.lease)
            self.assertEqual(before, self.context.tasks_file.read_bytes())

    def test_all_events_order_session_receipts_and_terminal_session_must_match(self):
        from flowforge_runners import SessionRef

        self.prepare()
        output = RunnerEvent(
            self.request.ref,
            "concept",
            10,
            "2026-12-07T00:00:00Z",
            "output",
            {"text": "not history"},
        )
        attempts.record_observation(self.context, output, lease=self.lease)
        stale = RunnerEvent(
            self.request.ref,
            "concept",
            9,
            "2026-12-07T00:00:00Z",
            "session",
            {"session_id": "stale"},
        )
        with self.assertRaises(ValueError):
            attempts.record_observation(self.context, stale, lease=self.lease)
        session = replace(
            stale, sequence=11, payload={"session_id": "current", "turn_id": "turn-1"}
        )
        attempts.record_observation(self.context, session, lease=self.lease)
        with self.assertRaises(ValueError):
            self.finish(
                replace(
                    self.result(),
                    session=SessionRef("opencode", str(self.workspace), "different", "turn-1"),
                )
            )
        self.finish(
            replace(
                self.result(),
                session=SessionRef("opencode", str(self.workspace), "current", "turn-1"),
            )
        )
        self.assertEqual(
            self.rows()[0]["history"][0]["steps"][0]["result"]["session"]["native_id"], "current"
        )

    def test_result_without_spawn_evidence_cannot_release_guard(self):
        attempts.prepare_step(self.context, self.request, lease=self.lease)
        for outcome, cleanup in (
            ("succeeded", True),
            ("failed", True),
            ("unknown", True),
            ("failed", False),
        ):
            with self.subTest(outcome=outcome, cleanup=cleanup), self.assertRaises(ValueError):
                self.finish(self.result(outcome, cleanup))
        self.assertTrue(attempts.workspace_guard_path(self.context).exists())
        with self.assertRaises(ValueError):
            attempts.finalize_attempt(self.context, self.request.ref, "succeeded", lease=self.lease)
        self.assertEqual(self.rows()[0]["history"][0]["steps"][0]["phase"], "prepared")

    def test_terminal_history_receipt_and_process_corruption_blocks_admission(self):
        self.prepare()
        self.finish(self.result("unknown", True))
        self.finish(self.result("failed", True))
        attempts.finalize_attempt(self.context, self.request.ref, "failed", lease=self.lease)
        valid = self.rows()
        for mutate in (
            lambda r: r.update(reconciliation_receipts=[{"secret": "TOKEN"}]),
            lambda r: r["reconciliation_receipts"][0]["previous"].update(cleanup_confirmed="yes"),
            lambda r: r["steps"][0].pop("process"),
        ):
            with self.subTest(mutate=mutate):
                rows = json.loads(json.dumps(valid))
                mutate(rows[0]["history"][0])
                storage.write_tasks_jsonl(self.context.tasks_file, rows)
                with self.assertRaises(ValueError):
                    self.admission()
        self.assertEqual(self.spawn_count, 0)

    def test_session_identity_cannot_be_overwritten(self):
        self.prepare()
        event = RunnerEvent(
            self.request.ref,
            "concept",
            1,
            "2026-12-07T00:00:00Z",
            "session",
            {"session_id": "first"},
        )
        attempts.record_observation(self.context, event, lease=self.lease)
        before = self.context.tasks_file.read_bytes()
        with self.assertRaises(ValueError):
            attempts.record_observation(
                self.context,
                replace(event, sequence=2, payload={"session_id": "second"}),
                lease=self.lease,
            )
        self.assertEqual(before, self.context.tasks_file.read_bytes())

    def test_all_post_reservation_persistence_windows_block_alternate_queue(self):
        for target in ("history", "intent"):
            for operation, fail_at in (("fsync", 1), ("fsync", 2), ("replace", 1)):
                with self.subTest(target=target, operation=operation, fail_at=fail_at):
                    storage.write_tasks_jsonl(self.context.tasks_file, [{"id": "one"}])
                    attempts.workspace_guard_path(self.context).unlink(missing_ok=True)
                    real_op = getattr(storage.os, operation)
                    real_history = storage.write_tasks_jsonl
                    real_guard = attempts.atomic_json
                    calls = 0

                    def fault(*args, original=real_op, index=fail_at):
                        nonlocal calls
                        calls += 1
                        if calls == index:
                            raise OSError("persistence crash window")
                        return original(*args)

                    def history_write(
                        path, rows, op=operation, original=real_history, failure=fault
                    ):
                        with mock.patch.object(storage.os, op, side_effect=failure):
                            original(path, rows)

                    def guard_write(path, value, op=operation, original=real_guard, failure=fault):
                        if value["phase"] == "intent":
                            with mock.patch.object(storage.os, op, side_effect=failure):
                                original(path, value)
                        else:
                            original(path, value)

                    patched = (
                        mock.patch.object(storage, "write_tasks_jsonl", side_effect=history_write)
                        if target == "history"
                        else mock.patch.object(attempts, "atomic_json", side_effect=guard_write)
                    )
                    with patched, self.assertRaises(OSError):
                        self.prepare()
                        self.spawn_count += 1
                    self.lease.close()
                    other = replace(self.context, tasks_file=self.base / "queue-b.jsonl")
                    storage.write_tasks_jsonl(other.tasks_file, [{"id": "one"}])
                    lease = storage.acquire_execution(other)
                    try:
                        with self.assertRaises(ValueError):
                            self.admission(context=other, lease=lease)
                    finally:
                        lease.close()
                    self.lease = storage.acquire_execution(self.context)
                    self.addCleanup(self.lease.close)
        self.assertEqual(self.spawn_count, 0)
