"""The native coordinator must never run on preview or an implicit approval."""

import json
import os
import subprocess
import time
from unittest import mock
from uuid import uuid4

from tests import _bootstrap as _bootstrap

# isort: split

from flowforge_storage import read_tasks_jsonl
from tests.support.projects import ProjectCase


class CoordinatorCommands(ProjectCase):
    def setUp(self):
        super().setUp()
        os.environ["HOME"] = str(self.base)
        os.environ["XDG_CONFIG_HOME"] = str(self.base / ".config")
        self.task()
        for args in [
            ["init", "-q"],
            [
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@example.invalid",
                "commit",
                "-qm",
                "base",
                "--allow-empty",
            ],
        ]:
            subprocess.run(["git", *args], cwd=self.workspace, check=True)
        self.invoke("sync", "--project", "one")
        self.invoke("pool", "import", "--project", "one", "--apply", "--actor", "fixture")
        self.task_id = read_tasks_jsonl(self.context.tasks_file)[0]["id"]
        self.invoke("coordinator", "init")
        self.prepare = [
            "coordinator",
            "prepare",
            "--project",
            "one",
            "--task-id",
            self.task_id,
            "--expires-at",
            str(int(time.time()) + 600),
            "--max-seconds",
            "30",
        ]
        self.path = self.base / "grant.json"

    def proposal(self):
        proposal = self.invoke(*self.prepare)
        self.assertFalse(proposal["dispatch"])
        self.assertIsNone(proposal["grant"]["max_cost_micros"])
        self.path.write_text(json.dumps(proposal))
        return proposal, [
            "coordinator",
            "tick",
            "--project",
            "one",
            "--from-file",
            str(self.path),
            "--approve",
            proposal["approval_sha256"],
        ]

    def test_refuses_missing_consent_tampered_grant_and_hard_cap(self):
        with mock.patch("flowforge_dispatch.tick", side_effect=AssertionError("unexpected tick")):
            for cap in ("0", "999"):
                error = self.invoke(*self.prepare, "--max-cost-micros", cap, expected=2)
                self.assertIn("budget_unenforceable", error["error"])
            proposal, tick = self.proposal()
            self.assertIn("--allow-unknown-cost", self.invoke(*tick, expected=2)["error"])
            self.path.write_text('{"project":"other",' + json.dumps(proposal)[1:])
            error = self.invoke(*tick, "--allow-unknown-cost", expected=2)
            self.assertIn("Duplicate", error["error"])
            proposal["grant"]["max_seconds"] += 1
            self.path.write_text(json.dumps(proposal))
            error = self.invoke(*tick, "--allow-unknown-cost", expected=2)
            self.assertIn("digest", error["error"])
        self.assertFalse((self.workspace / "calls.jsonl").exists())

    def test_pause_resume_foreground_replay_and_exact_stop(self):
        proposal, tick = self.proposal()
        tick.append("--allow-unknown-cost")
        self.assertTrue(self.invoke("coordinator", "pause", "--project", "one")["paused"])
        self.assertIn("paused", self.invoke(*tick, expected=2)["error"])
        self.assertFalse(self.invoke("coordinator", "resume", "--project", "one")["paused"])
        calls = self.workspace / "calls.jsonl"
        self.assertFalse(calls.exists())
        result = self.invoke(*tick)
        self.assertIsNone(result["cost_micros"])
        receipt = result["receipt"]
        self.assertEqual(receipt["state"], "succeeded")
        before = calls.read_bytes()
        self.assertTrue(before)
        lookup = ["--project", "one", "--request-id", proposal["grant"]["request"]]
        for action in ("status", "reconcile"):
            self.assertEqual(self.invoke("coordinator", action, *lookup)["receipt"], receipt)
        error = self.invoke("coordinator", "stop", *lookup, "--run-id", str(uuid4()), expected=2)
        self.assertIn("mismatch", error["error"])
        self.assertEqual(self.invoke(*tick)["receipt"], receipt)
        self.assertEqual(calls.read_bytes(), before)
        self.assertEqual(len(read_tasks_jsonl(self.context.tasks_file)[0]["history"]), 1)
