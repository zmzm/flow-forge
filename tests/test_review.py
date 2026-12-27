"""Offline FP-08 acceptance exercises against real sealed FP-07 results."""

import io
import json
import shutil
import subprocess
import unittest
from pathlib import Path
from unittest import mock
from uuid import uuid4

import flowforge_review as review
from flowforge_acceptance import accepted_decision
from flowforge_cli import main
from flowforge_execution import Execution
from flowforge_pool_models import RunRef
from flowforge_run_workspace import IsolatedRunSpec
from flowforge_sections import load_section
from flowforge_storage import atomic_json
from tests import test_run_isolation as isolation


@unittest.skipUnless(shutil.which("/usr/bin/bwrap"), "Bubblewrap required")
class ReviewTests(unittest.TestCase):
    git = isolation.IsolatedRunTests.git
    register = isolation.IsolatedRunTests.register
    history = isolation.IsolatedRunTests.history

    def setUp(self):
        isolation.IsolatedRunTests.setUp(self)
        self.context = self.register("pilot")
        self.args = (self.context, "same")
        self.criteria = self.root / "criteria.json"
        Execution.run_isolated(self.context, IsolatedRunSpec("same"))
        self.rules()

    def rules(self, wrong=False):
        entry = self.history(self.context)[-1]
        with open(entry["result_evidence"]["manifest"]) as stream:
            files = json.load(stream)["artifact_digests"]
        self.name = next(n for n in files if n.startswith("output-"))
        atomic_json(
            self.criteria,
            {
                "schema_version": 1,
                "artifacts": {self.name: "0" * 64 if wrong else files[self.name]},
            },
        )

    def start(self, key=None):
        entry = self.history(self.context)[-1]
        return review.start_review(
            *self.args, entry["request_id"], self.criteria, key or str(uuid4())
        )

    def status(self):
        return review.review_status(*self.args)

    def test_exact(self):
        original = self.context.tasks_file.read_bytes()
        result = self.start()
        self.assertEqual(result["verdict"], "passed", result)
        self.assertNotEqual(result["reviewer_run"], result["target"]["run"])
        self.assertEqual(self.start(result["review_id"]), result)
        self.assertEqual(self.status()["action"], "decide")
        pending = load_section("Approvals").items
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0].status, "Decision pending")
        self.assertIn("Verified isolated result bundle", load_section("Runs").items[0].details)
        with self.assertRaises(ValueError):
            review.decide(*self.args, result["decision_id"], "reject")
        review.decide(*self.args, result["decision_id"], "accept")
        self.assertEqual(self.status()["state"], "done")
        task = RunRef.from_json(result["target"]["run"]).task
        self.assertEqual(accepted_decision(self.context, task).decision_id, result["decision_id"])
        self.assertFalse(load_section("Approvals").items)
        self.assertEqual(original, self.context.tasks_file.read_bytes())
        self.rules(True)
        self.assertIsNone(accepted_decision(self.context, task))
        self.assertNotEqual(self.status()["state"], "done")

    def test_return_and_repair(self):
        for i in range(2):
            result = self.start()
            review.decide(*self.args, result["decision_id"], "return", "Need correction")
            key = result["review_id"]
            repaired = review.start_repair(*self.args, key)
            self.assertEqual(repaired["outcome"], "succeeded")
            self.assertEqual(review.start_repair(*self.args, key), repaired)
            self.assertEqual(len(self.history(self.context)), i + 2)
            self.assertEqual(
                self.history(self.context)[-1]["run_snapshot"]["parent_run"],
                result["target"]["run"],
            )
            self.rules()
        self.rules(True)
        failed = self.start()
        self.assertEqual(failed["verdict"], "changes_requested")
        with self.assertRaises(ValueError):
            self.start()
        self.assertEqual(self.status()["action"], "repair_limit")
        with self.assertRaises(ValueError):
            review.start_repair(*self.args, failed["review_id"])

    def test_cli_stale_bundle_and_superseded_request(self):
        first = self.start()
        with self.assertRaises(ValueError):
            self.start()
        with mock.patch.object(review.time, "time", return_value=first["expires_at"]):
            second = self.start()
        with self.assertRaises(ValueError):
            review.decide(*self.args, first["decision_id"], "accept")
        args = ["--project", "pilot", "--task-id", "same", "--json"]
        with (
            mock.patch.object(review.time, "time", return_value=second["finished_at"]),
            mock.patch("sys.stdout", new_callable=io.StringIO) as stdout,
        ):
            self.assertEqual(main(["review", "status", *args]), 0)
            self.assertEqual(json.loads(stdout.getvalue())["decision_id"], second["decision_id"])
        entry = self.history(self.context)[-1]
        artifact = Path(entry["result_evidence"]["manifest"]).parent / self.name
        artifact.chmod(0o600)
        artifact.write_bytes(b"changed")
        with mock.patch("sys.stdout", new_callable=io.StringIO):
            self.assertEqual(
                main(["review", "accept", *args, "--decision-id", second["decision_id"]]), 2
            )
        self.assertEqual(self.status()["state"], "blocked")

    def test_interrupted_claim_is_reconciled_without_replay(self):
        key = str(uuid4())
        with mock.patch.object(review, "_run", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.start(key)
        self.assertEqual(self.status()["action"], "reconcile")
        with mock.patch.object(review, "_run") as runner:
            review.reconcile_review(*self.args, key)
            self.assertEqual(self.start(key)["verdict"], "inconclusive")
            runner.assert_not_called()
        self.assertEqual(self.start()["verdict"], "passed")

    def test_concurrent_claim_and_identity(self):
        key = str(uuid4())
        with review._lease(self.context):
            with self.assertRaises(ValueError):
                self.start(key)
        self.assertEqual(self.status()["reviews"], [])
        result = self.start(key)
        other = self.register("second")
        with self.assertRaises(ValueError):
            review.decide(other, "same", result["decision_id"], "accept")
        self.rules(True)
        with self.assertRaises(ValueError):
            self.start(key)

    def test_expiry_and_failure(self):
        with mock.patch.object(review, "_run", side_effect=subprocess.TimeoutExpired("review", 60)):
            self.assertEqual(self.start()["verdict"], "inconclusive")
        result = self.start()
        with mock.patch.object(review.time, "time", return_value=result["expires_at"]):
            with self.assertRaises(ValueError):
                review.decide(*self.args, result["decision_id"], "accept")
        review.decide(*self.args, result["decision_id"], "reject", "Rejected")
        self.assertEqual(self.status()["action"], "rejected")
