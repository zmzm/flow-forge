"""One disposable FlowForge cycle with a real isolated result and Textual decision."""

import asyncio
import hashlib
import json
import shutil
import unittest
from pathlib import Path
from uuid import uuid4

from tests import _bootstrap as _bootstrap

# isort: split

import flowforge_review as review
from flowforge_acceptance import accepted_decision
from flowforge_execution import Execution
from flowforge_pool_models import RunRef
from flowforge_profile_selection import set_project_profile
from flowforge_run_workspace import IsolatedRunSpec
from flowforge_storage import atomic_json
from tests import test_run_isolation as isolation


@unittest.skipUnless(shutil.which("/usr/bin/bwrap"), "Bubblewrap required")
class Pilot(unittest.TestCase):
    git = isolation.IsolatedRunTests.git
    register = isolation.IsolatedRunTests.register
    history = isolation.IsolatedRunTests.history
    setUp = isolation.IsolatedRunTests.setUp

    def test_isolated_standard_profile_to_confirmed_decision(self):
        try:
            from flowforge_ui import TasksUI
        except ModuleNotFoundError as error:
            if error.name not in {"textual", "rich"}:
                raise
            self.skipTest("TUI extras unavailable")

        project = set_project_profile(self.register("pilot"), "standard")
        source = project.workspace / "task.md"
        base = self.git(project.workspace, "rev-parse", "HEAD")
        spec = IsolatedRunSpec("same", base, request_id=str(uuid4()))
        rules = self.root / "criteria.json"
        # Fix expected outputs before any work starts, independently of the manifest.
        expected = source.read_bytes()
        checks = {}
        for step in ("grounded", "execution"):
            expected += b"\nfixture result\n"
            checks[f"output-{step}.md"] = hashlib.sha256(expected).hexdigest()
        atomic_json(rules, {"schema_version": 1, "artifacts": checks})

        async def wait(pilot, condition):
            for _ in range(150):
                if condition():
                    return
                await pilot.pause(0.02)
            self.fail(f"Timed out on {pilot.app.screen!r}")

        async def select():
            app = TasksUI(menu=True)
            async with app.run_test(size=(90, 30)) as pilot:
                await wait(pilot, lambda: not app.projects_screen.loading)
                await pilot.press("enter")
                tasks = app.screen
                self.assertEqual(tasks.tasks[0]["id"], spec.task_id)
                await pilot.press("p", "escape", "r")
                self.assertIn("offline pilot", tasks.status_text)
                self.assertNotIn("history", tasks.tasks[0])

        asyncio.run(select())
        # Direct live execution stays blocked; the pilot uses the explicit offline boundary.
        result = Execution.run_isolated(project, spec)
        self.assertEqual(result["outcome"], "succeeded")
        self.assertEqual(Execution.run_isolated(project, spec), result)
        (entry,) = self.history(project)
        self.assertEqual(entry["run_snapshot"]["step_ids"], ["grounded", "execution"])
        manifest = json.loads(Path(entry["result_evidence"]["manifest"]).read_bytes())
        self.assertEqual(manifest["base_revision"], base)
        for name, digest in checks.items():
            self.assertEqual(manifest["artifact_digests"][name], digest)
        receipt = review.start_review(project, spec.task_id, spec.request_id, rules, str(uuid4()))
        self.assertEqual(receipt["verdict"], "passed")
        self.assertEqual(receipt["target"]["run"], result["run"])
        self.assertNotEqual(receipt["reviewer_run"], result["run"])
        before = project.tasks_file.read_bytes()

        async def decide():
            app = TasksUI(menu=True)
            async with app.run_test(size=(90, 30)) as pilot:
                await wait(pilot, lambda: not app.projects_screen.loading)
                await pilot.press("enter", "h")
                history = app.screen
                await wait(pilot, lambda: getattr(getattr(history, "snapshot", None), "items", ()))
                await pilot.press("enter", "escape", "a")
                panel = app.screen
                await wait(pilot, lambda: getattr(panel, "offer", None))
                self.assertIn(receipt["target"]["fingerprint"], panel.offer.summary)
                self.assertEqual(review.review_status(project, spec.task_id)["action"], "decide")
                await pilot.press("y")
                await wait(pilot, lambda: "Accepted this exact result" in panel.details)
                await pilot.press("escape", "escape", "escape")
                self.assertIs(app.screen, app.projects_screen)

        task = RunRef.from_json(result["run"]).task
        self.assertIsNone(accepted_decision(project, task))
        asyncio.run(decide())
        local = accepted_decision(project, task)
        self.assertIsNotNone(local)
        self.assertEqual(local.result_fingerprint, receipt["target"]["fingerprint"])
        self.assertEqual(local.decision_id, receipt["decision_id"])
        self.assertEqual(review.review_status(project, spec.task_id)["state"], "done")
        self.assertEqual(project.tasks_file.read_bytes(), before)
        self.assertEqual(self.git(project.workspace, "rev-parse", "HEAD"), base)
        self.assertEqual(self.git(project.workspace, "status", "--porcelain"), "")
