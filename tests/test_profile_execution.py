"""Profile admission, sealed contracts and a real isolated repair + re-review."""

import shutil
import unittest
from uuid import uuid4

import flowforge_review as review
import pipeline_runner as pr
from flowforge_execution import Execution, preflight
from flowforge_isolated import require_current_profile
from flowforge_opencode import RunControl
from flowforge_profile_selection import read_task, set_project_profile, set_task_profile
from flowforge_run_workspace import IsolatedRunSpec
from flowforge_storage import write_tasks_jsonl
from tests import test_review, test_run_isolation


class ProfileExecutionTests(unittest.TestCase):
    git = test_run_isolation.IsolatedRunTests.git
    register = test_run_isolation.IsolatedRunTests.register
    history = test_run_isolation.IsolatedRunTests.history
    rules = test_review.ReviewTests.rules
    start = test_review.ReviewTests.start

    def setUp(self):
        test_run_isolation.IsolatedRunTests.setUp(self)
        self.context = self.register("pilot")

    def test_live_paths_fail_before_dispatch(self):
        context = set_project_profile(self.context, "standard")
        original = context.tasks_file.read_bytes()
        self.assertIn("isolated offline pilot", str(preflight(context, "same", False)["issues"]))
        with self.assertRaisesRegex(ValueError, "isolated offline pilot"):
            pr.run_selected_task("same", context=context)
        with (
            Execution.open(context) as execution,
            self.assertRaisesRegex(ValueError, "isolated offline pilot"),
        ):
            execution.run_task("same")
        self.assertEqual(context.tasks_file.read_bytes(), original)

    def test_override_cannot_skip_stages_or_review(self):
        row = set_task_profile(self.context, "same", "full", expected_profile=None)
        write_tasks_jsonl(self.context.tasks_file, [{**row, "run_steps": ["execution"]}])
        with self.assertRaisesRegex(ValueError, "run_steps"):
            Execution.run_isolated(self.context, IsolatedRunSpec("same"))
        self.assertNotIn("history", read_task(self.context, "same"))

    def test_snapshot_replay_and_selection_epoch(self):
        control = RunControl()
        control.request_stop()
        spec = IsolatedRunSpec("same", request_id=str(uuid4()))
        row = read_task(self.context, "same")
        require_current_profile(self.context, row, {})
        context = set_project_profile(self.context, "full")
        result = Execution.run_isolated(context, spec, control=control)
        snapshot = self.history(context)[0]["run_snapshot"]
        self.assertEqual(snapshot["step_ids"], ["concept", "grounded", "execution"])
        profile = snapshot["profile_binding"]["profile"]
        self.assertEqual(profile["steps"], [*snapshot["step_ids"], "review"])
        self.assertEqual(Execution.run_isolated(context, spec), result)
        context = set_project_profile(context, "legacy")
        with self.assertRaisesRegex(ValueError, "predates"):
            require_current_profile(context, row, {})
        context = set_project_profile(context, "full")
        with self.assertRaisesRegex(ValueError, "bindings changed"):
            Execution.run_isolated(context, spec)

    @unittest.skipUnless(shutil.which("/usr/bin/bwrap"), "Bubblewrap required")
    def test_profile_review_and_parent_bound_repair(self):
        self.context = set_project_profile(self.context, "small-fix")
        self.criteria = self.root / "criteria.json"
        self.args = (self.context, "same")
        Execution.run_isolated(self.context, IsolatedRunSpec("same"))
        original = self.history(self.context)[-1]["run_snapshot"]
        self.assertEqual(original["step_ids"], ["quick-fix"])
        self.rules()
        first = self.start()
        self.assertNotEqual(first["reviewer_run"], original["run"])
        review.decide(*self.args, first["decision_id"], "return", "Need correction")
        review.start_repair(*self.args, first["review_id"])
        repair = self.history(self.context)[-1]["run_snapshot"]
        self.assertEqual(repair["parent_run"], original["run"])
        self.assertEqual(repair["profile_binding"], original["profile_binding"])
        self.assertEqual(repair["step_ids"], ["repair"])
        self.assertEqual(repair["repair_profile"]["steps"], ["repair", "review"])
        self.rules()
        second = self.start()
        self.assertNotEqual(second["reviewer_run"], repair["run"])
        self.assertEqual(second["verdict"], "passed")
        changed = set_project_profile(self.context, "full")
        self.assertEqual(review.review_status(changed, "same")["state"], "blocked")
        with self.assertRaises(ValueError):
            review.decide(changed, "same", second["decision_id"], "accept")
