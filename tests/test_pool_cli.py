"""CLI integration for the read-only pool projection and guarded pool mutations."""

from __future__ import annotations

import json
import unittest
from pathlib import Path
from unittest import mock

from tests import _bootstrap as _bootstrap

# isort: split

import flowforge_cli as cli
import flowforge_config as config
import flowforge_pool_identity as identity
from tests.support.projects import ProjectCase


class PoolCliTests(ProjectCase):
    def setUp(self):
        super().setUp()
        (self.root / "projects" / "one.json").unlink()

    def _write_queue(self, path: Path, workspace: Path, local_id: str = "same") -> None:
        task_file = workspace / "task.md"
        task_file.parent.mkdir(parents=True, exist_ok=True)
        task_file.write_text(f"# {local_id}\n", encoding="utf-8")
        path.write_text(
            json.dumps(
                {
                    "id": local_id,
                    "title": local_id,
                    "status": "todo",
                    "task_file": str(task_file),
                }
            )
            + "\n",
            encoding="utf-8",
        )

    def _snapshot(self) -> dict[str, bytes]:
        return {
            str(path.relative_to(self.base)): path.read_bytes()
            for path in sorted(self.base.rglob("*"))
            if path.is_file()
        }

    def test_list_reads_all_projects_without_writes(self):
        first_workspace = self.workspace
        first_queue = self.base / "first.jsonl"
        self._write_queue(first_queue, first_workspace)
        self.register("first", first_workspace, tasks_file=first_queue)

        second_workspace = self.base / "second-workspace"
        second_workspace.mkdir()
        second_queue = self.base / "second.jsonl"
        self._write_queue(second_queue, second_workspace)
        self.register("second", second_workspace, tasks_file=second_queue)

        for name in ("first", "second"):
            self.invoke("pool", "import", "--project", name, "--apply", "--actor", "fixture")

        before = self._snapshot()
        result = self.invoke("pool", "list")
        self.assertEqual(self._snapshot(), before)

        self.assertEqual(result["pool_schema_version"], 1)
        self.assertEqual(result["project_errors"], [])
        self.assertEqual(len(result["tasks"]), 2)
        self.assertEqual({task["registration"] for task in result["tasks"]}, {"first", "second"})

        first_ref = next(
            task["task_ref"] for task in result["tasks"] if task["registration"] == "first"
        )
        second_ref = next(
            task["task_ref"] for task in result["tasks"] if task["registration"] == "second"
        )
        self.assertEqual(first_ref["local_id"], "same")
        self.assertEqual(second_ref["local_id"], "same")
        for field in ("project_id", "workspace_id", "queue_id"):
            self.assertNotEqual(first_ref[field], second_ref[field], field)

    def test_list_reports_partial_errors_and_filters_after_projection(self):
        healthy_workspace = self.workspace
        healthy_queue = self.base / "healthy.jsonl"
        self._write_queue(healthy_queue, healthy_workspace, local_id="healthy")
        self.register("healthy", healthy_workspace, tasks_file=healthy_queue)
        self.invoke("pool", "import", "--project", "healthy", "--apply", "--actor", "fixture")

        bad_workspace = self.base / "bad-workspace"
        bad_workspace.mkdir()
        bad_queue = self.base / "bad.jsonl"
        self._write_queue(bad_queue, bad_workspace, local_id="bad")
        self.register("bad", bad_workspace, tasks_file=bad_queue)
        self.invoke("pool", "import", "--project", "bad", "--apply", "--actor", "fixture")
        bad_queue.write_text("{not json\n", encoding="utf-8")

        (self.root / "projects" / "broken.json").write_text("{not json\n", encoding="utf-8")

        result = self.invoke("pool", "list")
        self.assertEqual(result["pool_schema_version"], 1)
        self.assertEqual(
            {task["registration"] for task in result["tasks"]},
            {"healthy"},
        )
        errors = {(error["project"], error["reason"]) for error in result["project_errors"]}
        self.assertIn(("broken", "invalid_registration"), errors)
        self.assertIn(("bad", "read_error"), errors)

        filtered = self.invoke("pool", "list", "--project", "healthy")
        self.assertEqual(filtered["pool_schema_version"], 1)
        self.assertEqual(len(filtered["tasks"]), 1)
        self.assertEqual(filtered["tasks"][0]["registration"], "healthy")
        self.assertEqual(filtered["project_errors"], [])

    def test_filtered_list_validates_names_from_one_registration_snapshot(self):
        healthy_workspace = self.base / "healthy-workspace"
        healthy_workspace.mkdir()
        healthy_queue = self.base / "healthy.jsonl"
        self._write_queue(healthy_queue, healthy_workspace, local_id="healthy")
        self.register("healthy", healthy_workspace, tasks_file=healthy_queue)
        self.invoke("pool", "import", "--project", "healthy", "--apply", "--actor", "fixture")

        (self.root / "projects" / "broken.json").write_text("{not json\n", encoding="utf-8")

        real_list_projects = config.list_projects
        list_projects = mock.MagicMock(side_effect=real_list_projects)
        with mock.patch.object(config, "list_projects", list_projects):
            with mock.patch.object(cli, "list_projects", list_projects):
                result = self.invoke("pool", "list", "--project", "healthy")

        self.assertEqual(result["project_errors"], [])
        self.assertEqual(len(result["tasks"]), 1)
        self.assertEqual(result["tasks"][0]["registration"], "healthy")
        self.assertEqual(list_projects.call_count, 1)

    def test_pool_identity_errors_use_configuration_envelope(self):
        workspace = self.base / "identity-workspace"
        workspace.mkdir()
        self.register("one", workspace, tasks_dir=workspace)
        context = config.resolve_context("one", root=self.root)
        context.tasks_file.parent.mkdir(parents=True, exist_ok=True)
        self._write_queue(context.tasks_file, workspace)
        identity_path = identity.identity_path(context)
        identity_path.parent.mkdir(parents=True, exist_ok=True)
        identity_path.write_text("{not json\n", encoding="utf-8")

        result = self.invoke("pool", "import", "--project", "one", expected=2)
        self.assertEqual(result["reason"], "configuration_error")
        self.assertIn("invalid_identity", result["error"])

    def test_explicit_import_recover_and_rebind_use_same_owner_api(self):
        workspace = self.workspace
        queue = self.base / "pool.jsonl"
        self._write_queue(queue, workspace)
        self.register("pool", workspace, tasks_file=queue)

        before = self._snapshot()
        dry_run = self.invoke("pool", "import", "--project", "pool")
        self.assertEqual(dry_run["pool_schema_version"], 1)
        self.assertEqual(dry_run["state"], "pending")
        self.assertEqual(self._snapshot(), before)

        applied = self.invoke("pool", "import", "--project", "pool", "--apply", "--actor", "tester")
        self.assertEqual(applied["state"], "imported")
        self.assertEqual(applied["reason"], "completed")

        recovered = self.invoke(
            "pool", "recover", "--project", "pool", "--action", "rollback", "--actor", "tester"
        )
        self.assertEqual(recovered["state"], "imported")
        self.assertEqual(recovered["reason"], "already_decided")

        old_context = config.resolve_context("pool", root=self.root)
        old_binding = identity.read_identity(old_context)
        assert old_binding is not None

        new_workspace = self.base / "moved-workspace"
        new_workspace.mkdir()
        new_queue = self.base / "moved.jsonl"
        new_queue.write_bytes(queue.read_bytes())
        raw = config.read_object(old_context.config_file)
        raw["workspace"] = str(new_workspace)
        raw["tasks_file"] = str(new_queue)
        config_path = old_context.config_file
        assert config_path is not None
        config_path.write_text(json.dumps(raw), encoding="utf-8")

        rebound = self.invoke(
            "pool",
            "rebind",
            "--project",
            "pool",
            "--previous-workspace",
            str(old_binding.workspace),
            "--previous-queue",
            str(old_binding.queue),
            "--actor",
            "mover",
            "--reason",
            "relocate",
        )
        self.assertEqual(rebound["pool_schema_version"], 1)
        self.assertEqual(rebound["identity"]["workspace_locator"], str(new_workspace))
        self.assertEqual(rebound["identity"]["queue_locator"], str(new_queue))

        new_context = config.resolve_context("pool", root=self.root)
        moved_binding = identity.read_identity(new_context)
        assert moved_binding is not None
        self.assertEqual(moved_binding.workspace, new_workspace.resolve())
        self.assertEqual(moved_binding.queue, new_queue.resolve())

    def test_recover_requires_nonblank_actor(self):
        workspace = self.workspace
        queue = self.base / "pool.jsonl"
        self._write_queue(queue, workspace)
        self.register("pool", workspace, tasks_file=queue)

        result = self.invoke(
            "pool",
            "recover",
            "--project",
            "pool",
            "--action",
            "resume",
            "--actor",
            " ",
            expected=2,
        )
        self.assertEqual(result["reason"], "configuration_error")
        self.assertIn("requires a non-blank actor", result["error"])


if __name__ == "__main__":
    unittest.main()
