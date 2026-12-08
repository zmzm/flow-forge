"""Stable task identity bindings for the shared pool."""

from __future__ import annotations

import dataclasses
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from uuid import UUID, uuid4

from tests import _bootstrap as _bootstrap

# isort: split

import flowforge_config as config
import flowforge_pool_identity as identity
import flowforge_pool_models as models


class PoolIdentityTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="flowforge-pool-identity-")
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.root = self.base / "config"
        self.state = self.base / "state"
        self.workspace = self.base / "workspace"
        self.workspace.mkdir()
        environment = mock.patch.dict(
            os.environ,
            {
                "FLOWFORGE_CONFIG_DIR": str(self.root),
                "FLOWFORGE_STATE_DIR": str(self.state),
                "PROJECT_DIR": "/stale/workspace",
                "TASKS_FILE": "/stale/queue",
            },
        )
        environment.start()
        self.addCleanup(environment.stop)

    def register(self, name: str, workspace: Path, queue: Path) -> config.RuntimeContext:
        path = self.root / "projects" / f"{name}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(
                {
                    "id": name,
                    "workspace": str(workspace),
                    "tasks_file": str(queue),
                    "artifacts_dir": str(self.state / name / "artifacts"),
                }
            ),
            encoding="utf-8",
        )
        return config.resolve_context(name, root=self.root)

    def apply_identity(
        self, context: config.RuntimeContext, binding: models.IdentityBinding
    ) -> None:
        path = context.artifacts_dir / "platform" / "v1" / "identity.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(binding.to_json(), ensure_ascii=False), encoding="utf-8")

    def test_same_local_id_across_projects_distinct(self):
        first_context = self.register("one", self.workspace, self.base / "one.jsonl")
        second_context = self.register(
            "two", self.base / "other-workspace", self.base / "two.jsonl"
        )

        first = identity.plan_binding(first_context)
        second = identity.plan_binding(second_context, [first])
        local_id = "задача-λ"
        first_task = first.task_ref(local_id)
        second_task = second.task_ref(local_id)

        self.assertNotEqual(first_task, second_task)
        self.assertNotEqual(
            models.RunRef(first_task, first_task.project_id),
            models.RunRef(second_task, first_task.project_id),
        )
        self.assertEqual(models.TaskRef.from_json(first_task.to_json()), first_task)
        run = models.RunRef(first_task, first_task.project_id)
        self.assertEqual(models.RunRef.from_json(run.to_json()), run)
        self.assertEqual(models.IdentityBinding.from_json(first.to_json()), first)
        self.assertEqual(first_task.local_id, local_id)
        self.assertEqual(first_task.to_json()["local_id"], local_id)

        selector = models.DependencySelector.exact(7, "a" * 64)
        dependency = models.Dependency(second_task, selector)
        self.assertEqual(models.Dependency.from_json(dependency.to_json()), dependency)

    def test_shared_workspace_and_aliased_queue_has_one_owner(self):
        first_context = self.register("one", self.workspace, self.base / "one.jsonl")
        second_context = self.register("two", self.workspace, self.base / "shared" / "two.jsonl")
        queue = self.base / "one.jsonl"
        queue_alias = self.base / "queue-alias.jsonl"
        queue_alias.symlink_to(queue)
        alias_context = self.register("three", self.workspace, queue_alias)

        self.assertIsNone(identity.read_identity(first_context))
        self.assertFalse(self.state.exists())

        owner = identity.plan_binding(first_context)
        sibling = identity.plan_binding(second_context, [owner])
        self.assertEqual(sibling.workspace_id, owner.workspace_id)
        self.assertNotEqual(sibling.queue_id, owner.queue_id)
        self.assertNotEqual(sibling.project_id, owner.project_id)

        with self.assertRaises(identity.IdentityConflict) as raised:
            identity.plan_binding(alias_context, [owner])
        self.assertEqual(raised.exception.reason, "binding_conflict")

        self.assertIsNone(identity.read_identity(alias_context))
        self.assertFalse(self.state.exists())

    def test_invalid_reference_and_copied_uuid_fail_closed(self):
        task = {
            "project_id": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
            "workspace_id": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
            "queue_id": "cccccccc-cccc-4ccc-8ccc-cccccccccccc",
            "local_id": "f2-d8",
        }
        with self.assertRaises(ValueError):
            models.TaskRef.from_json({**task, "project_id": task["project_id"].upper()})
        with self.assertRaises(ValueError):
            models.RunRef.from_json(
                {"task": {**task, "queue_id": "not-a-uuid"}, "run_id": task["project_id"]}
            )
        with self.assertRaises(ValueError):
            models.DependencySelector.from_json(
                {"mode": "exact", "task_revision": 0, "criteria_digest": "a" * 64}
            )
        with self.assertRaises(ValueError):
            models.DependencySelector.from_json(
                {"mode": "latest_accepted", "task_revision": 1, "criteria_digest": "a" * 64}
            )

        first_context = self.register("one", self.workspace, self.base / "one.jsonl")
        second_context = self.register(
            "two", self.base / "other-workspace", self.base / "two.jsonl"
        )
        owner = identity.plan_binding(first_context)
        copied = dataclasses.replace(
            owner,
            project_name="two",
            workspace=second_context.workspace,
            queue=second_context.tasks_file,
        )
        with self.assertRaises(identity.IdentityConflict) as raised:
            identity.plan_binding(second_context, [owner, copied])
        self.assertEqual(raised.exception.reason, "uuid_conflict")
        self.assertFalse(self.state.exists())

    def test_identical_copied_identity_and_stale_locator_fail_closed(self):
        first_context = self.register("one", self.workspace, self.base / "one.jsonl")
        second_context = self.register(
            "two", self.base / "other-workspace", self.base / "two.jsonl"
        )
        owner = identity.plan_binding(first_context)
        self.apply_identity(first_context, owner)
        self.apply_identity(second_context, owner)

        with self.assertRaises(identity.IdentityConflict) as raised:
            identity.plan_binding(second_context)
        self.assertEqual(raised.exception.reason, "binding_conflict")

        stale = dataclasses.replace(owner, queue=self.base / "old.jsonl")
        self.apply_identity(first_context, stale)
        with self.assertRaises(identity.IdentityConflict) as raised:
            identity.plan_binding(first_context)
        self.assertEqual(raised.exception.reason, "binding_conflict")
        self.assertEqual(identity.read_identity(first_context), stale)
        self.assertEqual(identity.read_identity(first_context).queue, self.base / "old.jsonl")

    def test_single_uuid_namespace_and_same_project_reservation(self):
        first_context = self.register("one", self.workspace, self.base / "one.jsonl")
        second_context = self.register(
            "two", self.base / "other-workspace", self.base / "two.jsonl"
        )
        owner = identity.plan_binding(first_context)
        collision = dataclasses.replace(
            owner,
            project_name="two",
            project_id=uuid4(),
            workspace_id=uuid4(),
            queue_id=owner.project_id,
            workspace=second_context.workspace,
            queue=second_context.tasks_file,
        )
        with self.assertRaises(identity.IdentityConflict) as raised:
            identity.plan_binding(second_context, [owner, collision])
        self.assertEqual(raised.exception.reason, "uuid_conflict")

        self.apply_identity(first_context, owner)
        self.assertEqual(identity.plan_binding(first_context, [owner]), owner)

    def test_preexisting_workspace_locator_conflicts(self):
        first_context = self.register("one", self.workspace, self.base / "one.jsonl")
        second_context = self.register("two", self.workspace, self.base / "two.jsonl")
        owner = identity.plan_binding(first_context)
        sibling = dataclasses.replace(
            owner,
            project_name="two",
            project_id=uuid4(),
            workspace_id=uuid4(),
            queue_id=uuid4(),
            queue=second_context.tasks_file,
        )

        self.apply_identity(first_context, owner)
        self.assertEqual(identity.plan_binding(first_context, [owner]), owner)
        self.apply_identity(second_context, sibling)
        with self.assertRaises(identity.IdentityConflict) as raised:
            identity.plan_binding(second_context)
        self.assertEqual(raised.exception.reason, "binding_conflict")

    def test_preexisting_queue_locator_conflicts(self):
        queue = self.base / "shared.jsonl"
        first_context = self.register("one", self.workspace, queue)
        second_context = self.register("two", self.workspace, queue)
        owner = identity.plan_binding(first_context)
        sibling = dataclasses.replace(
            owner,
            project_name="two",
            project_id=uuid4(),
            queue_id=uuid4(),
            queue=queue,
        )

        self.apply_identity(first_context, owner)
        self.apply_identity(second_context, sibling)
        with self.assertRaises(identity.IdentityConflict) as raised:
            identity.plan_binding(second_context)
        self.assertEqual(raised.exception.reason, "binding_conflict")

    def test_constructor_and_schema_validation_fail_closed(self):
        project_id = UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")
        with self.assertRaises(ValueError):
            models.TaskRef("not-a-uuid", project_id, project_id, "f2-d8")
        with self.assertRaises(ValueError):
            models.RunRef("not-a-task", project_id)
        with self.assertRaises(ValueError):
            models.IdentityBinding(
                "one",
                "not-a-uuid",
                project_id,
                project_id,
                self.workspace,
                self.base / "one.jsonl",
            )
        with self.assertRaises(ValueError):
            models.DependencySelector.exact(0, "a" * 64)
        with self.assertRaises(ValueError):
            models.DependencySelector.exact(1, "BAD")

        context = self.register("one", self.workspace, self.base / "one.jsonl")
        binding = identity.plan_binding(context)
        raw = binding.to_json()
        raw["schema_version"] = True
        with self.assertRaises(ValueError):
            models.IdentityBinding.from_json(raw)
        with self.assertRaises(ValueError):
            dataclasses.replace(binding, schema_version=True)

        path = self.root / "projects" / "display.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(
                {
                    "id": "other",
                    "workspace": str(self.workspace),
                    "tasks_file": str(self.base / "display.jsonl"),
                    "artifacts_dir": str(self.state / "display" / "artifacts"),
                }
            ),
            encoding="utf-8",
        )
        display_context = config.resolve_context("display", root=self.root)
        with self.assertRaises(identity.IdentityConflict) as raised:
            identity.plan_binding(display_context)
        self.assertEqual(raised.exception.reason, "binding_conflict")

        malformed_context = self.register("two", self.workspace, self.base / "two.jsonl")
        path = malformed_context.artifacts_dir / "platform" / "v1" / "identity.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{", encoding="utf-8")
        with self.assertRaises(identity.IdentityConflict) as raised:
            identity.read_identity(malformed_context)
        self.assertEqual(raised.exception.reason, "invalid_identity")


if __name__ == "__main__":
    unittest.main()
