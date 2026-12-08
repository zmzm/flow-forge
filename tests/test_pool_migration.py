"""Durable import, recovery and policy mutation for the shared task pool."""

from __future__ import annotations

import dataclasses
import json
import multiprocessing
import unittest
from pathlib import Path
from unittest import mock
from uuid import UUID

from tests import _bootstrap as _bootstrap

# isort: split

import flowforge_config as config
import flowforge_pool_identity as identity
import flowforge_pool_models as models
import flowforge_storage as storage
import flowforge_sync as discovery
from tests.support.projects import ProjectCase


def native_progress_worker(path: str, task_id: str, ready) -> None:
    ready.wait()
    storage.update_task(Path(path), task_id, {"status": "done", "stage": "execution"})


class PoolMigrationCase(ProjectCase):
    def setUp(self):
        super().setUp()
        self.platform_dir = self.context.artifacts_dir / "platform" / "v1"
        self.identity_path = self.platform_dir / "identity.json"

    def queue_bytes(self):
        return self.context.tasks_file.read_bytes()

    def rows(self):
        return storage.read_tasks_jsonl(self.context.tasks_file)

    def history_row(self):
        if not self.context.tasks_file.exists():
            self.task()
            discovery.sync(self.context)
        row = self.rows()[0]
        row["history"] = [
            {
                "runner_schema_version": 1,
                "ref": {"attempt_id": "attempt-1"},
                "phase": "terminal",
                "outcome": "succeeded",
            }
        ]
        row["status"] = "done"
        row["outputs"] = {"execution": "native-output"}
        row["checkpoints"] = {"execution": {"revision": 7}}
        storage.write_tasks_jsonl(self.context.tasks_file, [row])
        return row

    def crash_after(self, name, operation):
        original = getattr(migration_module(), name)

        def crashing(*args, **kwargs):
            original(*args, **kwargs)
            raise RuntimeError(f"crash after {name}")

        return crashing

    def crash_after_publishing_fence(self):
        original = migration_module()._publish_fence

        def crashing(context, manifest):
            original(context, manifest)
            raise RuntimeError("crash after durable intent")

        return crashing


def migration_module():
    import flowforge_pool_migration as migration

    return migration


class ImportTests(PoolMigrationCase):
    def test_dry_run_and_repeat_import(self):
        migration = migration_module()
        original = self.history_row()
        before = self.queue_bytes()
        expected_output = original["outputs"]
        expected_checkpoints = original["checkpoints"]

        report = migration.inspect_import(self.context)
        self.assertEqual(report.project, "one")
        self.assertEqual(report.state, "pending")
        self.assertEqual(report.row_count, 1)
        self.assertEqual(report.attempt_count, 1)
        self.assertEqual(report.reason, "not_imported")
        self.assertIsNone(report.manifest_id)
        self.assertEqual(self.queue_bytes(), before)
        self.assertFalse(self.platform_dir.exists())

        report = migration.apply_import(self.context, actor="tester")
        self.assertEqual(report.state, "imported")
        self.assertEqual(report.row_count, 1)
        self.assertEqual(report.attempt_count, 1)
        self.assertEqual(report.reason, "completed")
        self.assertIsInstance(UUID(report.manifest_id), UUID)
        self.assertFalse(migration._fence_path(self.context.tasks_file).exists())

        binding = identity.read_identity(self.context)
        row = self.rows()[0]
        self.assertEqual(row["platform_schema_version"], 1)
        local_id = str(row["id"])
        self.assertEqual(
            models.TaskRef.from_json(row["platform_task_ref"]), binding.task_ref(local_id)
        )
        policy = row["platform_policy"]
        self.assertEqual(policy["schema_version"], 1)
        self.assertEqual(policy["revision"], 1)
        self.assertEqual(policy["dependencies"], [])
        self.assertNotIn("profile", policy)
        self.assertNotIn("acceptance", policy)
        self.assertEqual(row["status"], "done")
        self.assertEqual(row["outputs"], expected_output)
        self.assertEqual(row["checkpoints"], expected_checkpoints)
        self.assertEqual(
            models.RunRef.from_json(row["history"][0]["platform_run_ref"]).task,
            binding.task_ref(local_id),
        )

        committed = self.queue_bytes()
        repeat = migration.apply_import(self.context, actor="tester")
        self.assertEqual(repeat.state, "imported")
        self.assertEqual(repeat.reason, "already_imported")
        self.assertIsNone(repeat.manifest_id)
        self.assertEqual(self.queue_bytes(), committed)
        self.assertEqual(identity.read_identity(self.context), binding)

    def test_recovery_after_each_durable_phase(self):
        migration = migration_module()
        self.history_row()
        original = self.queue_bytes()
        reservation_ids = set()

        for phase in ("intent", "identity", "queue"):
            with self.subTest(phase):
                self.context.tasks_file.write_bytes(original)
                if self.identity_path.exists():
                    self.identity_path.unlink()
                patch_name = {
                    "intent": "_publish_fence",
                    "identity": "_write_identity_target",
                    "queue": "_write_queue_target",
                }[phase]
                wrapper = (
                    self.crash_after_publishing_fence()
                    if phase == "intent"
                    else self.crash_after(patch_name, migration_module()._write_identity_target)
                )
                if phase == "queue":
                    wrapper = self.crash_after(
                        "_write_queue_target", migration_module()._write_queue_target
                    )
                with mock.patch.object(migration, patch_name, side_effect=wrapper):
                    with self.assertRaisesRegex(RuntimeError, "crash after"):
                        migration.apply_import(self.context, actor="tester")

                fence = migration._fence_path(self.context.tasks_file)
                self.assertTrue(fence.is_file())
                manifest = migration._load_manifest_from_fence(self.context)
                reservation_ids.update(migration._manifest_uuids(manifest))

                report = migration.recover_import(self.context, action="resume", actor="recovery")
                self.assertEqual(report.state, "imported")
                self.assertFalse(fence.exists())
                row = self.rows()[0]
                self.assertEqual(row["platform_policy"]["revision"], 1)
                self.assertEqual(
                    row["history"][0]["platform_run_ref"]["run_id"],
                    manifest["runs"]["attempt-1"]["run_id"],
                )

        self.context.tasks_file.write_bytes(original)
        if self.identity_path.exists():
            self.identity_path.unlink()
        with mock.patch.object(
            migration,
            "_write_queue_target",
            side_effect=self.crash_after(
                "_write_queue_target", migration_module()._write_queue_target
            ),
        ):
            with self.assertRaisesRegex(RuntimeError, "crash after"):
                migration.apply_import(self.context, actor="tester")

        fence = migration._fence_path(self.context.tasks_file)
        manifest = migration._load_manifest_from_fence(self.context)
        reservation_ids.update(migration._manifest_uuids(manifest))
        rollback = migration.recover_import(self.context, action="rollback", actor="recovery")
        self.assertEqual(rollback.state, "rolled_back")
        self.assertEqual(self.queue_bytes(), original)
        self.assertIsNone(identity.read_identity(self.context))
        self.assertFalse(fence.exists())
        reservations = json.loads(
            (migration._migration_dir(self.context) / "reservations.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertTrue(reservation_ids.issubset(set(reservations["uuids"])))
        decisions = json.loads(
            (migration._migration_dir(self.context) / "decisions.json").read_text(encoding="utf-8")
        )
        self.assertEqual(decisions["records"][-1]["action"], "rollback")

        new_report = migration.apply_import(self.context, actor="tester")
        new_binding = identity.read_identity(self.context)
        self.assertNotIn(str(new_binding.project_id), reservations["uuids"])
        self.assertNotIn(str(new_binding.queue_id), reservations["uuids"])
        self.assertEqual(new_report.state, "imported")

    def test_changed_bytes_prevent_recovery(self):
        migration = migration_module()
        self.history_row()
        original = self.queue_bytes()
        with mock.patch.object(
            migration,
            "_publish_fence",
            side_effect=self.crash_after_publishing_fence(),
        ):
            with self.assertRaisesRegex(RuntimeError, "crash after"):
                migration.apply_import(self.context, actor="tester")

        changed = original + b'{"id":"outside"}\n'
        alias = self.base / "queue-alias.jsonl"
        alias.symlink_to(self.context.tasks_file)
        self.assertEqual(
            migration._fence_path(alias), migration._fence_path(self.context.tasks_file)
        )
        self.assertFalse(alias.with_name(alias.name + ".flowforge-import-fence").exists())
        self.context.tasks_file.write_bytes(changed)
        with self.assertRaisesRegex(ValueError, "queue hash mismatch") as raised:
            migration.recover_import(self.context, action="resume", actor="recovery")
        self.assertEqual(raised.exception.reason, "queue_hash_mismatch")
        self.assertEqual(self.queue_bytes(), changed)
        self.assertIsNone(identity.read_identity(self.context))
        with self.assertRaisesRegex(ValueError, "import fence"):
            storage.write_tasks_jsonl(self.context.tasks_file, self.rows())

    def test_prefence_manifest_retains_reservations_without_durable_intent(self):
        migration = migration_module()
        self.history_row()
        original = self.queue_bytes()

        def crash_before_fence(context, manifest):
            raise RuntimeError("crash before durable intent")

        with mock.patch.object(migration, "_publish_fence", side_effect=crash_before_fence):
            with self.assertRaisesRegex(RuntimeError, "crash before durable"):
                migration.apply_import(self.context, actor="tester")

        self.assertEqual(self.queue_bytes(), original)
        self.assertIsNone(identity.read_identity(self.context))
        self.assertFalse(migration._fence_path(self.context.tasks_file).exists())
        manifest = migration._incomplete_manifests(self.context)[0]
        reservation_ids = migration._manifest_uuids(manifest)
        reservations = json.loads(
            (migration._migration_dir(self.context) / "reservations.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertTrue(reservation_ids.issubset(set(reservations["uuids"])))

        report = migration.apply_import(self.context, actor="tester")
        binding = identity.read_identity(self.context)
        self.assertEqual(report.state, "imported")
        self.assertEqual(report.manifest_id, manifest["id"])
        self.assertEqual(binding, models.IdentityBinding.from_json(manifest["binding"]))

    def test_busy_lease_and_unknown_version_leave_queue_untouched(self):
        migration = migration_module()
        self.history_row()
        original = self.queue_bytes()
        lease = storage.acquire_execution(self.context)
        self.assertIsNotNone(lease)
        try:
            report = migration.apply_import(self.context, actor="tester")
            self.assertEqual(report.state, "busy")
            self.assertEqual(report.reason, "execution_busy")
            self.assertIsNone(report.manifest_id)
            self.assertEqual(self.queue_bytes(), original)
            self.assertFalse(self.identity_path.exists())
        finally:
            lease.close()

        manifest_dir = migration._migration_dir(self.context)
        manifest_dir.mkdir(parents=True, exist_ok=True)
        manifest = {
            "schema_version": 99,
            "id": "00000000-0000-4000-8000-000000000000",
            "queue_locator": str(self.context.tasks_file),
        }
        manifest_path = manifest_dir / f"{manifest['id']}.json"
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        migration._publish_fence(self.context, manifest)
        with self.assertRaisesRegex(ValueError, "unsupported migration schema") as raised:
            migration.apply_import(self.context, actor="tester")
        self.assertEqual(raised.exception.reason, "unsupported_schema")
        self.assertEqual(self.queue_bytes(), original)
        self.assertFalse(self.identity_path.exists())

    def test_rebind_preserves_ids_and_rejects_mismatched_destination(self):
        migration = migration_module()
        self.history_row()
        migration.apply_import(self.context, actor="tester")
        old = identity.read_identity(self.context)

        moved_workspace = self.base / "moved-workspace"
        moved_workspace.mkdir()
        moved_queue = self.base / "moved-queue.jsonl"
        moved_queue.write_bytes(self.queue_bytes())
        config_data = config.read_object(self.context.config_file)
        config_data.pop("tasks_dir", None)
        config_data["workspace"] = str(moved_workspace)
        config_data["tasks_file"] = str(moved_queue)
        storage.atomic_json(self.context.config_file, config_data)
        moved_context = config.resolve_context("one")

        result = migration.rebind_identity(
            moved_context,
            expected=old,
            actor="operator",
            reason="host move",
        )
        self.assertEqual(
            (result.project_id, result.workspace_id, result.queue_id),
            (old.project_id, old.workspace_id, old.queue_id),
        )
        self.assertEqual(result.workspace, moved_workspace.resolve())
        self.assertEqual(result.queue, moved_queue.resolve())

        mismatched = dataclasses.replace(old, project_name="two")
        with self.assertRaisesRegex(ValueError, "identity belongs") as raised:
            migration.rebind_identity(moved_context, expected=mismatched, actor="x", reason="x")
        self.assertEqual(raised.exception.reason, "binding_mismatch")
        self.assertEqual(identity.read_identity(moved_context), result)


class PolicyTests(PoolMigrationCase):
    def test_policy_cas_preserves_concurrent_native_progress(self):
        migration = migration_module()
        self.history_row()
        migration.apply_import(self.context, actor="tester")
        binding = identity.read_identity(self.context)
        task = binding.task_ref(str(self.rows()[0]["id"]))
        target = models.TaskRef(
            UUID("bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"),
            UUID("cccccccc-cccc-4ccc-8ccc-cccccccccccc"),
            UUID("dddddddd-dddd-4ddd-8ddd-dddddddddddd"),
            "upstream",
        )
        patch = migration.TaskPolicyPatch(
            dependencies=(models.Dependency(target, models.DependencySelector("latest_accepted")),),
            profile=migration.TaskProfile(name="review", revision=1),
        )

        ready = multiprocessing.Event()
        worker = multiprocessing.Process(
            target=native_progress_worker,
            args=(str(self.context.tasks_file), str(self.rows()[0]["id"]), ready),
        )
        worker.start()
        self.addCleanup(worker.join)
        self.addCleanup(worker.terminate)
        ready.set()
        updated = migration.update_task_policy(
            self.context,
            task,
            expected_revision=1,
            patch=patch,
            actor="editor",
            reason="dependency edit",
        )
        worker.join(5)
        self.assertFalse(worker.is_alive())

        self.assertEqual(updated.revision, 2)
        self.assertEqual(updated.dependencies, patch.dependencies)
        self.assertEqual(updated.profile, patch.profile)
        row = self.rows()[0]
        self.assertEqual(row["platform_policy"]["revision"], 2)
        self.assertEqual(row["status"], "done")
        self.assertEqual(row["stage"], "execution")
        self.assertEqual(row["history"][0]["ref"]["attempt_id"], "attempt-1")

        with self.assertRaisesRegex(ValueError, "policy revision mismatch") as raised:
            migration.update_task_policy(
                self.context,
                task,
                expected_revision=1,
                patch=patch,
                actor="editor",
                reason="stale edit",
            )
        self.assertEqual(raised.exception.reason, "revision_mismatch")


if __name__ == "__main__":
    unittest.main()
