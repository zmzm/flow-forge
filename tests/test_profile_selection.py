"""Profile selection exercises the actual CLI and canonical state without live providers."""

from __future__ import annotations

from tests import _bootstrap as _bootstrap

# isort: split

from dataclasses import replace
from pathlib import Path

import pipeline_runner
from flowforge_config import resolve_context
from flowforge_isolated import require_current_profile
from flowforge_pool_migration import (
    TaskPolicy,
    TaskPolicyPatch,
    apply_import,
    encode_row_policy,
    read_task_policy,
    update_task_policy,
)
from flowforge_pool_models import Dependency, DependencySelector, TaskRef
from flowforge_profile_selection import (
    profile_binding,
    profile_epochs,
    read_task,
    selected_profile_id,
    set_project_profile,
    set_task_profile,
)
from flowforge_storage import acquire_execution, read_tasks_jsonl
from tests.support.projects import ProjectCase


class ProfileSelectionTests(ProjectCase):
    def setUp(self):
        super().setUp()
        self.task()
        self.invoke("sync", "--project", "one")
        self.task_id = read_tasks_jsonl(self.context.tasks_file)[0]["id"]

    def test_project_and_task_precedence_through_cli(self):
        result = self.invoke("profile", "show", "--project", "one", "--task-id", self.task_id)
        self.assertEqual(result["profile"]["name"], "legacy")
        self.invoke("profile", "set", "--project", "one", "standard")
        expected = ["grounded", "execution", "review"]
        result = self.invoke("profile", "show", "--project", "one", "--task-id", self.task_id)
        self.assertEqual([x["id"] for x in result["profile"]["steps"]], expected)
        self.assertEqual(result["profile"]["steps"][0]["model"], self.context.steps()[1]["model"])
        result = self.invoke(
            "profile", "set", "--project", "one", "--task-id", self.task_id, "small-fix"
        )
        self.assertEqual(result["profile"]["source"], "task")
        self.assertEqual([x["id"] for x in result["profile"]["steps"]], ["quick-fix", "review"])
        result = self.invoke(
            "profile", "set", "--project", "one", "--task-id", self.task_id, "inherit"
        )
        self.assertEqual(result["profile"]["source"], "project")
        self.assertEqual(result["profile"]["name"], "standard")

    def test_switching_back_does_not_resurrect_old_profile_binding(self):
        context = set_project_profile(self.context, "standard")
        row = read_task(context, self.task_id)
        first = profile_binding(context, row)
        context = set_project_profile(context, "full")
        context = set_project_profile(context, "standard")
        self.assertNotEqual(first, profile_binding(context, row))
        selected = set_task_profile(context, self.task_id, "small-fix", expected_profile=None)
        before = profile_binding(context, selected)
        context = set_project_profile(context, "full")
        self.assertEqual(before, profile_binding(context, selected))
        set_task_profile(context, self.task_id, None, expected_profile="small-fix")
        selected = set_task_profile(context, self.task_id, "small-fix", expected_profile=None)
        self.assertNotEqual(before, profile_binding(context, selected))

    def test_agent_instructions_change_binding_without_profile_change(self):
        context = set_project_profile(self.context, "standard")
        row = read_task(context, self.task_id)
        first = profile_binding(context, row)
        entry = self.library / "agents" / "grounded-hard.md"
        entry.write_text(entry.read_text() + "\nChanged instructions.\n")
        self.assertNotEqual(first, profile_binding(context, row))

    def test_busy_or_stale_editor_does_not_overwrite(self):
        lease = acquire_execution(self.context)
        assert lease is not None
        try:
            with self.assertRaisesRegex(ValueError, "running"):
                set_project_profile(self.context, "standard")
            with self.assertRaisesRegex(ValueError, "running"):
                set_task_profile(self.context, self.task_id, "small-fix", expected_profile=None)
        finally:
            lease.close()
        set_project_profile(self.context, "standard")
        with self.assertRaisesRegex(ValueError, "changed"):
            set_project_profile(self.context, "full")
        self.assertEqual(resolve_context("one").workflow_profile, "standard")

    def test_running_context_observes_new_project_default(self):
        row = read_task(self.context, self.task_id)
        self.assertEqual(selected_profile_id(self.context, row), "legacy")
        set_project_profile(self.context, "full")
        self.assertEqual(selected_profile_id(self.context, row), "full")

    def test_standalone_override_survives_pool_enrollment(self):
        row = set_task_profile(self.context, self.task_id, "small-fix", expected_profile=None)
        policy = encode_row_policy(row, TaskPolicy())
        self.assertNotIn("profile", policy["overrides"])
        promoted = TaskPolicy.from_json(policy["pool"])
        assert promoted.profile is not None
        self.assertEqual(promoted.profile.name, "small-fix")
        self.assertGreater(promoted.revision, 1)

    def test_pool_dependency_edit_preserves_implicit_legacy_evidence(self):
        apply_import(self.context, actor="tester")
        row = read_task(self.context, self.task_id)
        task_file = Path(row["task_file"])
        before = pipeline_runner.build_pipeline_steps(
            task=row, task_file=task_file, context=self.context
        )[0]["fingerprint"]
        ref = TaskRef.from_json(row["platform_task_ref"])
        policy = update_task_policy(
            self.context,
            ref,
            expected_revision=1,
            patch=TaskPolicyPatch(
                dependencies=(
                    Dependency(
                        replace(ref, local_id="another"), DependencySelector("latest_accepted")
                    ),
                )
            ),
            actor="tester",
            reason="Unrelated dependency edit",
        )
        self.assertEqual(policy.revision, 2)
        row = read_task(self.context, self.task_id)
        self.assertEqual(profile_epochs(self.context, row), (0, 0))
        require_current_profile(self.context, row, {})
        after = pipeline_runner.build_pipeline_steps(
            task=row, task_file=task_file, context=self.context
        )[0]["fingerprint"]
        self.assertEqual(before, after)

    def test_pool_retains_epoch_after_migration_source_sync_and_inheritance(self):
        row = set_task_profile(self.context, self.task_id, "standard", expected_profile=None)
        before = profile_epochs(self.context, row)
        apply_import(self.context, actor="tester")
        row = read_task(self.context, self.task_id)
        self.assertEqual(before, profile_epochs(self.context, row))
        policy = read_task_policy(self.context, row)

        self.task(text="# Source changed")
        self.invoke("sync", "--project", "one")
        row = read_task(self.context, self.task_id)
        updated = read_task_policy(self.context, row)
        self.assertEqual(updated.revision, policy.revision + 1)
        self.assertNotEqual(updated.source_hash, policy.source_hash)
        self.assertEqual(before, profile_epochs(self.context, row))

        row = set_task_profile(self.context, self.task_id, None, expected_profile="standard")
        self.assertEqual((before[0] + 1, 0), profile_epochs(self.context, row))
        with self.assertRaisesRegex(ValueError, "predates workflow selection"):
            require_current_profile(self.context, row, {})
        row = set_task_profile(self.context, self.task_id, "standard", expected_profile=None)
        self.assertEqual((before[0] + 2, 0), profile_epochs(self.context, row))

    def test_pool_profile_epoch_defaults_to_zero_and_validates_exact_int(self):
        old = {"revision": 8, "dependencies": []}
        policy = TaskPolicy.from_json(old)
        self.assertEqual(policy.profile_epoch, 0)
        self.assertNotIn("profile_epoch", policy.to_json())
        for epoch in (True, -1, "1", None, 1.0):
            with self.subTest(epoch=epoch), self.assertRaisesRegex(ValueError, "profile_epoch"):
                TaskPolicy.from_json({**old, "profile_epoch": epoch})

    def test_return_to_legacy_does_not_reuse_old_checkpoint(self):
        row = read_task(self.context, self.task_id)
        task_file = Path(row["task_file"])
        before = pipeline_runner.build_pipeline_steps(
            task=row, task_file=task_file, context=self.context
        )[0]["fingerprint"]
        context = set_project_profile(self.context, "full")
        context = set_project_profile(context, "legacy")
        after = pipeline_runner.build_pipeline_steps(
            task=row, task_file=task_file, context=context
        )[0]["fingerprint"]
        self.assertNotEqual(before, after)
