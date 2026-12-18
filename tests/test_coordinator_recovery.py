"""Offline recovery across Trello intake, dispatch and result delivery.

Only the admission proof, native result, acceptance source and remote are synthetic.
The coordinator journal, native queue, Trello import/export and their receipts are real.
"""

import json
from dataclasses import replace
from unittest import mock
from uuid import UUID, uuid4

import flowforge_storage as storage
import flowforge_trello as trello
from flowforge_coordinator_offline import Admission, Grant, Observation, OfflineCoordinator, Target
from flowforge_pool import PoolResult, PoolTask, ReadinessEvidence
from flowforge_pool_models import RunRef
from flowforge_trello_client import RemoteAction
from flowforge_trello_export import (
    ExportEvidence,
    VerifiedResult,
    apply_push,
    integration_status,
    preview_push,
)
from flowforge_trello_state import State
from tests.test_trello_client import oid
from tests.test_trello_import import TrelloCase


class Interrupted(BaseException):
    """Simulated process loss, outside normal transport exception handling."""


class RecoveryTests(TrelloCase):
    def interrupted_cycle(self):
        # The imported task exists only once after an interrupted import.
        with mock.patch.object(trello, "_finish_import", side_effect=Interrupted):
            with self.assertRaises(Interrupted):
                self.pull()
        self.assertEqual(self.pull().outcomes[0].disposition, "recovered")
        self.assertEqual(self.pull().outcomes[0].disposition, "unchanged")
        (row,) = self.rows()
        task = State.open(self.context).binding(oid(1)).task
        self.assertEqual(task.to_json(), row["platform_task_ref"])
        target = Target(
            task,
            1,
            row["source_hash"],
            "small-fix",
            ReadinessEvidence("1" * 64, "2" * 64, "3" * 64, "valid"),
        )
        self.grant = Grant(uuid4(), target, 300, 10, 0)
        admission = Admission(PoolResult(tasks=(PoolTask(task, "demo", "ready"),)), target, 4, 0)
        journal_dir = self.base.resolve() / "coordinator"
        native_receipt = self.base / "native-fixture.json"
        transport = mock.Mock()

        def dispatch(plan):
            # Synthetic downstream completes before the submit response is recorded locally.
            storage.atomic_json(
                native_receipt,
                {
                    "request": str(plan.grant.request),
                    "run": plan.run.to_json(),
                },
            )
            storage.update_task(
                self.context.tasks_file,
                task.local_id,
                {
                    "status": "done",
                    "history": [
                        {
                            "platform_run_id": str(plan.run.run_id),
                            "phase": "terminal",
                            "outcome": "succeeded",
                        }
                    ],
                },
            )
            raise Interrupted

        transport.submit_once.side_effect = dispatch
        coordinator = OfflineCoordinator.create(
            journal_dir, transport, lambda _: admission, lambda: 100
        )
        with self.assertRaises(Interrupted):
            coordinator.tick(self.grant)
        transport.submit_once.assert_called_once()

        # New coordinator AND new transport; no references to the original in-memory receipt.
        self.recovery_transport = mock.Mock()

        def lookup(plan):
            receipt = json.loads(native_receipt.read_text())
            return Observation(
                UUID(receipt["request"]), RunRef.from_json(receipt["run"]), "succeeded"
            )

        self.recovery_transport.lookup.side_effect = lookup

        def reopen():
            return OfflineCoordinator(
                journal_dir, self.recovery_transport, lambda _: admission, lambda: 110
            )

        self.reopen = reopen
        result = self.reopen().tick(self.grant)
        self.assertEqual(result.state, "succeeded")
        self.recovery_transport.lookup.assert_called_once()
        self.recovery_transport.submit_once.assert_not_called()
        self.receipt = result
        self.evidence = mock.Mock()
        self.evidence.read.return_value = ExportEvidence(
            "done",
            VerifiedResult(
                result.plan.run,
                target.revision,
                "a" * 64,
                "a" * 64,
                "a" * 64,
                "https://review.example/1",
                "https://acceptance.example/1",
            ),
        )
        self.client.move = mock.Mock(side_effect=self.move)
        self.client.comment = mock.Mock()

    def move(self, card, target):
        old = self.client.card(card).list_id
        self.client.update(list_id=target)
        self.client.activity.setdefault(card, []).insert(
            0, RemoteAction(oid(51), "updateCard", oid(40), {"old": {"idList": old}})
        )

    def assert_recovery(self, *, wrote_comment):
        self.interrupted_cycle()

        def comment(card, text):
            if wrote_comment:
                self.client.activity.setdefault(card, []).insert(
                    0, RemoteAction(oid(52), "commentCard", oid(40), {"text": text})
                )
            raise Interrupted

        self.client.comment.side_effect = comment
        before = self.context.tasks_file.read_bytes()

        def push():
            preview = preview_push(self.context, self.client, self.evidence)
            return apply_push(self.context, self.client, self.evidence, preview.digest)

        with self.assertRaises(Interrupted):
            push()
        report = push()
        self.assertEqual(
            [
                r.disposition
                for r in report.outcomes
                if r.operation == "comment" and r.card_id == oid(1)
            ],
            ["acknowledged" if wrote_comment else "needs_reconciliation"],
        )
        push()  # A further recovery pass must preserve the outcome without a repost.
        (card,) = integration_status(State.open(self.context))["cards"]
        self.assertEqual(card["card_id"], oid(1))
        (comment_receipt,) = [r for r in card["delivery"] if r["operation"] == "comment"]
        self.assertEqual(
            (comment_receipt["state"], comment_receipt["action_id"]),
            ("acknowledged", oid(52)) if wrote_comment else ("in_flight", None),
        )
        self.assertEqual(self.reopen().tick(self.grant), self.receipt)
        self.assertEqual(self.context.tasks_file.read_bytes(), before)
        self.assertEqual(self.client.move.call_count, 1)
        self.assertEqual(self.client.comment.call_count, 1)
        self.recovery_transport.submit_once.assert_not_called()

    def test_exact_delivery_marker_recovers_without_second_run_or_comment(self):
        self.assert_recovery(wrote_comment=True)

    def test_missing_delivery_marker_stays_unresolved_without_second_run_or_comment(self):
        self.assert_recovery(wrote_comment=False)

    def test_stale_export_plan_does_not_invalidate_terminal_dispatch_receipt(self):
        self.interrupted_cycle()
        original = self.evidence.read.return_value.result
        preview = preview_push(self.context, self.client, self.evidence)
        self.evidence.read.return_value = ExportEvidence(
            "done", replace(original, current_result="b" * 64)
        )
        with self.assertRaisesRegex(ValueError, "stale"):
            apply_push(self.context, self.client, self.evidence, preview.digest)
        self.client.move.assert_not_called()
        self.client.comment.assert_not_called()
        self.assertEqual(self.reopen().tick(self.grant), self.receipt)
        self.recovery_transport.submit_once.assert_not_called()
