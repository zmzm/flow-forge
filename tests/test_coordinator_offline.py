from __future__ import annotations

import json
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from flowforge_coordinator_offline import Admission, Grant, Observation, OfflineCoordinator, Target
from flowforge_pool import PoolResult, PoolTask, ReadinessEvidence
from flowforge_pool_models import RunRef, TaskRef


class LostProcess(BaseException):
    pass


class FakeTransport:
    def __init__(self):
        self.submissions = []
        self.lookups = []
        self.stops = []
        self.observation = None
        self.crash = False

    def submit_once(self, plan):
        self.submissions.append(plan)
        self.observation = Observation(plan.grant.request, plan.run, "running")
        if self.crash:
            raise LostProcess
        return self.observation

    def lookup(self, plan):
        self.lookups.append(plan)
        return self.observation

    def request_stop(self, plan):
        self.stops.append(plan)


class OfflineCoordinatorTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve() / "coordinator"
        task = TaskRef(uuid4(), uuid4(), uuid4(), "same-local-id")
        self.target = Target(
            task, 1, "1" * 64, "small-fix", ReadinessEvidence("2" * 64, "3" * 64, "4" * 64, "valid")
        )
        self.grant = Grant(uuid4(), self.target, 150, 8, 0)
        self.admission = Admission(
            PoolResult(tasks=(PoolTask(task, "demo", "ready"),)), self.target, 6, 0
        )
        self.transport = FakeTransport()
        self.now = 100
        self.coordinator = OfflineCoordinator.create(
            self.root, self.transport, lambda _: self.admission, lambda: self.now
        )

    def reopen(self):
        return OfflineCoordinator(
            self.root, self.transport, lambda _: self.admission, lambda: self.now
        )

    def test_exact_grant_expiry_readiness_and_finite_caps(self):
        other = replace(self.target.task, queue_id=uuid4())
        for grant in (
            replace(self.grant, expires_at=100),
            replace(self.grant, max_seconds=5),
            replace(self.grant, target=replace(self.target, task=other)),
            replace(self.grant, target=replace(self.target, profile="full")),
            replace(self.grant, target=replace(self.target, revision=2)),
            replace(self.grant, target=replace(self.target, source_digest="5" * 64)),
        ):
            with self.subTest(grant=grant), self.assertRaises(ValueError):
                self.coordinator.tick(grant)
        for seconds, cost in ((None, 0), (6, None), (6, 1), (False, 0)):
            self.admission = replace(
                self.admission, required_seconds=seconds, required_cost_micros=cost
            )
            with self.assertRaises(ValueError):
                self.coordinator.tick(self.grant)
        self.assertFalse(self.transport.submissions)
        self.assertEqual(json.loads(self.coordinator.path.read_text())["consumed"], {})

    def test_ready_does_not_authorize_ambiguous_or_running_pool(self):
        current = self.admission.pool.tasks[0]
        for rows in (
            (current, current),
            (replace(current, state="blocked"),),
            (
                current,
                replace(current, task=replace(current.task, local_id="other"), state="running"),
            ),
        ):
            self.admission = replace(self.admission, pool=PoolResult(tasks=rows))
            with self.assertRaises(ValueError):
                self.coordinator.tick(self.grant)
        self.assertFalse(self.transport.submissions)

    def test_restart_after_claim_before_submit_is_lookup_only(self):
        with patch.object(self.transport, "submit_once", side_effect=LostProcess):
            with self.assertRaises(LostProcess):
                self.coordinator.tick(self.grant)
        restarted = self.reopen()
        self.assertEqual(restarted.tick(self.grant).state, "unknown")
        with self.assertRaisesRegex(ValueError, "slot"):
            restarted.tick(replace(self.grant, request=uuid4()))
        self.assertFalse(self.transport.submissions)
        self.assertEqual(len(self.transport.lookups), 1)

    def test_restart_after_submit_uses_exact_receipt_without_dispatch(self):
        self.transport.crash = True
        with self.assertRaises(LostProcess):
            self.coordinator.tick(self.grant)
        restarted = self.reopen()
        saved = self.transport.submissions[0]
        other_task = replace(saved.run.task, project_id=uuid4())
        for observation in (
            Observation(uuid4(), saved.run, "succeeded"),
            Observation(self.grant.request, RunRef(other_task, saved.run.run_id), "succeeded"),
            Observation(self.grant.request, RunRef(saved.run.task, uuid4()), "succeeded"),
        ):
            self.transport.observation = observation
            self.assertEqual(restarted.tick(self.grant).state, "unknown")
        self.transport.observation = Observation(self.grant.request, saved.run, "succeeded")
        self.assertEqual(restarted.reconcile(self.grant.request).state, "succeeded")
        with self.assertRaisesRegex(ValueError, "conflicts"):
            restarted.tick(replace(self.grant, max_seconds=7))
        self.now = 500
        self.assertEqual(restarted.tick(self.grant).state, "succeeded")
        self.assertEqual(self.transport.submissions, [saved])

    def test_pause_stop_deadline_do_not_release_unresolved_slot(self):
        self.coordinator.pause(self.target.task.project_id)
        started = self.reopen()
        with self.assertRaisesRegex(ValueError, "paused"):
            started.tick(self.grant)
        started.pause(self.target.task.project_id, False)
        receipt = started.tick(self.grant)
        self.assertEqual(receipt.plan.deadline, 108)
        self.assertEqual(receipt.plan.grant.max_cost_micros, 0)
        started.pause(self.target.task.project_id)
        with self.assertRaisesRegex(ValueError, "matching"):
            started.stop(RunRef(receipt.plan.run.task, uuid4()))
        self.now = 108
        self.transport.observation = None
        self.assertEqual(self.reopen().reconcile(self.grant.request).state, "unknown")
        self.reopen().stop(receipt.plan.run)
        self.assertEqual(self.transport.stops, [receipt.plan])
        with self.assertRaisesRegex(ValueError, "slot"):
            self.reopen().tick(replace(self.grant, request=uuid4()))

    def test_stop_delivery_can_retry_exact_run_without_replaying_work(self):
        plan = self.coordinator.tick(self.grant).plan
        with patch.object(self.transport, "request_stop", side_effect=LostProcess):
            with self.assertRaises(LostProcess):
                self.coordinator.stop(plan.run)
        restarted = self.reopen()
        with patch.object(self.transport, "request_stop", side_effect=TimeoutError):
            self.assertEqual(restarted.reconcile(self.grant.request).stop_status, "requested")
        self.assertEqual(restarted.reconcile(self.grant.request).stop_status, "delivered")
        self.assertEqual(self.transport.stops, [plan])
        self.assertEqual(self.transport.submissions, [plan])
        with self.assertRaisesRegex(ValueError, "slot"):
            restarted.tick(replace(self.grant, request=uuid4()))
        self.transport.observation = Observation(self.grant.request, plan.run, "cancelled")
        self.assertEqual(restarted.reconcile(self.grant.request).state, "cancelled")

    def test_competing_ticks_are_serialized_across_coordinators(self):
        barrier = threading.Barrier(2)

        def run(grant):
            coordinator = self.reopen()
            barrier.wait(timeout=5)
            try:
                return coordinator.tick(grant).state
            except ValueError as error:
                return str(error)

        with ThreadPoolExecutor(2) as pool:
            outcomes = list(pool.map(run, (self.grant, replace(self.grant, request=uuid4()))))
        self.assertCountEqual(outcomes, ["running", "Coordinator slot is active or uncertain"])
        self.assertEqual(len(self.transport.submissions), 1)

    def test_proven_expiry_before_submit_consumes_grant_without_fencing_slot(self):
        save = self.coordinator._save

        def save_and_expire(journal):
            save(journal)
            self.now = self.grant.expires_at

        with patch.object(self.coordinator, "_save", side_effect=save_and_expire):
            self.assertEqual(self.coordinator.tick(self.grant).state, "not_dispatched")
        self.assertFalse(self.transport.submissions)
        self.assertEqual(self.reopen().tick(self.grant).state, "not_dispatched")
        fresh = replace(self.grant, request=uuid4(), expires_at=self.now + 50)
        self.assertEqual(self.reopen().tick(fresh).state, "running")
        self.assertEqual(len(self.transport.submissions), 1)

    def test_inconsistent_durable_deadline_is_not_repaired_or_used(self):
        self.coordinator.tick(self.grant)
        path = self.coordinator.path
        data = json.loads(path.read_text())
        data["consumed"][str(self.grant.request)]["deadline"] += 1
        path.write_text(json.dumps(data))
        with self.assertRaises(ValueError):
            self.reopen().reconcile(self.grant.request)
        self.assertFalse(self.transport.lookups)

    def test_missing_journal_never_initializes_on_reopen(self):
        self.coordinator.tick(self.grant)
        self.coordinator.path.unlink()
        with self.assertRaisesRegex(ValueError, "journal is missing"):
            self.reopen().tick(self.grant)
        with self.assertRaises(FileExistsError):
            OfflineCoordinator.create(
                self.root, self.transport, lambda _: self.admission, lambda: self.now
            )
        self.assertEqual(len(self.transport.submissions), 1)

    def test_invalid_or_redirected_state_refuses_progress(self):
        path = self.coordinator.path
        path.write_text('{"version":1,"version":1,"paused":[],"consumed":{}}')
        with self.assertRaises(ValueError):
            self.coordinator.tick(self.grant)
        path.write_text(json.dumps({"version": True, "paused": [], "consumed": {}}))
        with self.assertRaises(ValueError):
            self.coordinator.tick(self.grant)
        path.unlink()
        sentinel = self.root / "other.json"
        sentinel.write_text("unchanged")
        path.symlink_to(sentinel)
        with self.assertRaises(ValueError):
            self.coordinator.tick(self.grant)
        self.assertEqual(sentinel.read_text(), "unchanged")
        self.assertFalse(self.transport.submissions)


if __name__ == "__main__":
    unittest.main()
