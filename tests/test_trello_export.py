from dataclasses import replace
from unittest import mock
from uuid import uuid4

import flowforge_storage as storage
from flowforge_acceptance import LocalDecision
from flowforge_pool_models import RunRef
from flowforge_trello_client import RemoteAction, RemoteError
from flowforge_trello_export import (
    ExportEvidence,
    NativeExportEvidence,
    VerifiedResult,
    apply_push,
    preview_push,
)
from flowforge_trello_state import State
from tests.test_trello_client import oid
from tests.test_trello_import import TrelloCase


class PushTests(TrelloCase):
    def setUp(self):
        super().setUp()
        self.pull()
        self.evidence = NativeExportEvidence()
        self.sends = []
        self.lost = set()
        self.client.move = self.move
        self.client.comment = self.comment
        self.client.writer = lambda: oid(40)
        self.task_ref = State.open(self.context).binding(oid(1)).task

    def move(self, card, target):
        self.sends.append(("move", card, target))
        self.client.update(list_id=target)
        self.client.activity.setdefault(card, []).insert(
            0, RemoteAction(oid(51), "updateCard", oid(40), {"old": {"idList": oid(30)}})
        )
        if "move" in self.lost:
            raise RemoteError("remote_error", "response lost", ambiguous=True)

    def comment(self, card, text):
        self.sends.append(("comment", card, text))
        self.client.activity.setdefault(card, []).insert(
            0, RemoteAction(oid(52), "commentCard", oid(40), {"text": text})
        )
        if "comment" in self.lost:
            raise RemoteError("remote_error", "response lost", ambiguous=True)
        return oid(52)

    def set_status(self, status, **fields):
        storage.update_task(
            self.context.tasks_file, self.task_ref.local_id, {"status": status, **fields}
        )

    def push(self):
        plan = preview_push(self.context, self.client, self.evidence)
        return apply_push(self.context, self.client, self.evidence, plan.digest)

    def accept(self):
        run = RunRef(self.task_ref, uuid4())
        self.set_status(
            "done",
            history=[dict(platform_run_id=str(run.run_id), phase="terminal", outcome="succeeded")],
        )
        self.result = VerifiedResult(
            run,
            1,
            "a" * 64,
            "a" * 64,
            "a" * 64,
            "https://review.example/reviews/1",
            "https://review.example/acceptance/1",
        )
        self.evidence = mock.Mock()
        self.evidence.read.side_effect = lambda *args: ExportEvidence("done", self.result)

    def test_native_done_only_promotes_to_review(self):
        self.set_status("done")
        before = self.context.tasks_file.read_bytes()
        result = self.push()
        self.assertIn("acceptance_unavailable", {item.disposition for item in result.outcomes})
        self.assertEqual(self.sends, [("move", oid(1), oid(31))])
        self.assertEqual(self.context.tasks_file.read_bytes(), before)
        self.assertEqual(self.pull().outcomes[0].disposition, "unchanged")
        self.push()
        self.assertEqual(len(self.sends), 1)

    def test_bound_card_with_local_only_receipt_cannot_publish(self):
        self.set_status("done")
        # Simulate the local decision authority's return value at this boundary;
        # the isolated fixture runner is not authorized to execute imported cards.
        decision = LocalDecision(str(uuid4()), 1, "a" * 64, str(uuid4()), str(uuid4()), "b" * 64)
        with mock.patch(
            "flowforge_trello_export.accepted_decision", return_value=decision
        ) as reader:
            plan = preview_push(self.context, self.client, self.evidence)
            reader.assert_called_with(self.context, self.task_ref)
            self.assertTrue(
                any(
                    o.disposition == "acceptance_unavailable"
                    and o.detail == "local_pilot_acceptance_not_publishable"
                    for o in plan.outcomes
                )
            )
            self.assertEqual(
                [(o.operation, o.desired) for o in plan.operations], [("move", oid(31))]
            )
            self.assertFalse(self.sends)
            result = apply_push(self.context, self.client, self.evidence, plan.digest)
            self.assertTrue(any(o.disposition == "acceptance_unavailable" for o in result.outcomes))
        self.assertEqual(self.sends, [("move", oid(1), oid(31))])
        self.assertEqual(self.client.card(oid(1)).list_id, oid(31))

    def test_exact_result_and_lost_responses_reconcile_without_replay(self):
        self.accept()
        self.lost = {"move", "comment"}
        before = self.context.tasks_file.read_bytes()
        result = self.push()
        self.assertEqual(
            [entry.disposition for entry in result.outcomes], ["acknowledged", "acknowledged"]
        )
        self.assertEqual([entry[0] for entry in self.sends], ["move", "comment"])
        self.assertEqual(self.sends[0][-1], oid(32))
        self.assertIn(self.result.acceptance_url, self.sends[1][-1])
        self.push()
        self.assertEqual(len(self.sends), 2)
        self.assertEqual(self.context.tasks_file.read_bytes(), before)

    def test_remote_move_or_stale_acceptance_prevents_send(self):
        self.set_status("running")
        plan = preview_push(self.context, self.client, self.evidence)
        self.client.update(list_id=oid(90))
        with self.assertRaisesRegex(ValueError, "stale"):
            apply_push(self.context, self.client, self.evidence, plan.digest)
        self.assertEqual(self.push().outcomes[0].disposition, "conflict")
        self.client.update(list_id=oid(30))
        self.accept()
        plan = preview_push(self.context, self.client, self.evidence)
        self.result = replace(self.result, current_result="b" * 64)
        with self.assertRaisesRegex(ValueError, "stale"):
            apply_push(self.context, self.client, self.evidence, plan.digest)
        self.assertEqual(self.sends, [])
        self.push()
        self.assertEqual(self.sends, [("move", oid(1), oid(31))])

    def test_in_flight_comment_without_marker_is_never_reposted(self):
        self.accept()
        self.client.comment = mock.Mock(side_effect=RuntimeError("crash before send"))
        with self.assertRaisesRegex(RuntimeError, "crash"):
            self.push()
        self.client.comment.assert_called_once()
        self.client.comment.reset_mock()
        report = self.push()
        self.assertEqual(report.outcomes[0].disposition, "needs_reconciliation")
        self.client.comment.assert_not_called()

    def test_competing_push_during_comment_is_reconciliation_only(self):
        self.accept()
        reports = []

        def send(card, text):
            reports.append(self.push())
            return self.comment(card, text)

        self.client.comment = send
        self.push()
        self.assertEqual([entry[0] for entry in self.sends], ["move", "comment"])
        self.assertEqual(reports[0].outcomes[0].disposition, "needs_reconciliation")

    def test_export_uses_only_bound_card_and_preserves_native_files(self):
        self.set_status("running")
        self.client.items[oid(2)] = replace(self.client.items[oid(1)], id=oid(2))
        before = {
            path: path.read_bytes()
            for path in self.state.rglob("*")
            if path.is_file() and "integrations" not in path.parts
        }
        self.push()
        self.assertEqual(self.sends, [("move", oid(1), oid(33))])
        self.assertEqual(
            before,
            {
                path: path.read_bytes()
                for path in self.state.rglob("*")
                if path.is_file() and "integrations" not in path.parts
            },
        )

    def test_outbound_list_must_belong_to_mapped_board(self):
        self.set_status("running")
        self.client.list_boards[oid(33)] = oid(21)
        report = self.push()
        self.assertEqual(report.outcomes[0].disposition, "conflict")
        self.assertEqual(self.sends, [])

    def test_prepared_move_is_retired_if_mapping_changes(self):
        self.set_status("running")
        from flowforge_trello_export import _persist

        def crash_on_claim(state, operation, record, status, **fields):
            if status == "in_flight":
                raise RuntimeError("crash after prepare")
            return _persist(state, operation, record, status, **fields)

        with mock.patch("flowforge_trello_export._persist", side_effect=crash_on_claim):
            with self.assertRaisesRegex(RuntimeError, "crash"):
                self.push()
        self.mapping["status_lists"]["running"] = oid(34)
        self.write_mapping(self.mapping)
        outcome = self.push()
        self.assertEqual(outcome.outcomes[0].disposition, "conflict")
        self.assertEqual(self.sends, [])
        self.push()
        self.assertEqual(self.sends, [("move", oid(1), oid(34))])

    def test_definite_denial_can_be_retried_with_a_new_plan(self):
        self.set_status("running")
        self.client.move = mock.Mock(side_effect=RemoteError("auth_required", "Fixture denial"))
        self.assertEqual(self.push().outcomes[0].disposition, "auth_required")
        self.client.move = self.move
        self.assertEqual(self.push().outcomes[0].disposition, "acknowledged")
        self.assertEqual(self.sends, [("move", oid(1), oid(33))])

    def test_move_readback_detects_intervening_human_action(self):
        self.set_status("running")

        def move_after_human(card, target):
            self.client.activity[card] = [
                RemoteAction(oid(50), "updateCard", oid(41), {"old": {"idList": oid(30)}})
            ]
            self.client.update(list_id=oid(90))
            self.move(card, target)

        self.client.move = move_after_human
        self.assertEqual(self.push().outcomes[0].disposition, "conflict")
        state = State.open(self.context)
        self.assertNotIn("ack_list", state.read_card(oid(1)))
        self.assertEqual(self.push().outcomes[0].disposition, "conflict")
        self.assertEqual(len(self.sends), 1)
