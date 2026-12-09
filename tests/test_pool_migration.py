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
import flowforge_runner_config as runner_config
import flowforge_storage as storage
import flowforge_sync as discovery
import pipeline_runner as pr
from flowforge_execution import Execution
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
    def test_recover_rejects_blank_actor_before_leases_and_files(self):
        migration = migration_module()
        self.history_row()

        with mock.patch.object(
            migration,
            "_publish_fence",
            side_effect=self.crash_after_publishing_fence(),
        ):
            with self.assertRaisesRegex(RuntimeError, "crash after durable intent"):
                migration.apply_import(self.context, actor="tester")

        before = {
            str(path): path.read_bytes() for path in sorted(self.base.rglob("*")) if path.is_file()
        }
        with self.assertRaisesRegex(ValueError, "requires a non-blank actor"):
            migration.recover_import(self.context, action="resume", actor=" ")
        after = {
            str(path): path.read_bytes() for path in sorted(self.base.rglob("*")) if path.is_file()
        }
        self.assertEqual(after, before)

    def test_import_preserves_runner_overrides_and_resolve_step(self):
        migration = migration_module()
        self.task()
        self.task("b")
        discovery.sync(self.context)
        discovery.sync(self.context)
        rows = self.rows()
        rows[0]["platform_policy"] = {
            "schema_version": 1,
            "overrides": {"model": "fixture/override"},
        }
        storage.write_tasks_jsonl(self.context.tasks_file, rows)

        migration.apply_import(self.context, actor="tester")
        imported = self.rows()
        with_override, without_override = imported
        self.assertEqual(
            with_override["platform_policy"],
            {
                "schema_version": 1,
                "overrides": {"model": "fixture/override"},
                "pool": with_override["platform_policy"]["pool"],
            },
        )
        self.assertEqual(
            without_override["platform_policy"],
            {
                "schema_version": 1,
                "overrides": {},
                "pool": without_override["platform_policy"]["pool"],
            },
        )

        step = {"id": "execution", "label": "Execution", "agent": "execution-plan"}
        overridden = runner_config.resolve_step(self.context, with_override, step)
        plain = runner_config.resolve_step(self.context, without_override, step)
        self.assertEqual(overridden.model, "fixture/override")
        self.assertEqual(plain.model, "fixture/execution-plan")

    def test_policy_codec_round_trips_acceptance_and_rejects_boolean_versions(self):
        migration = migration_module()
        acceptance = migration.TaskAcceptance(
            decision_id="decision-1",
            task_revision=2,
            criteria_digest="a" * 64,
        )
        policy = migration.TaskPolicy(revision=2, acceptance=acceptance)
        self.assertEqual(migration.TaskPolicy.from_json(policy.to_json()), policy)

        task = {
            "platform_schema_version": True,
            "platform_policy": {"schema_version": 1, "pool": policy.to_json()},
        }
        with self.assertRaises(ValueError):
            runner_config.resolve_step(self.context, task, {"id": "s", "label": "S"})
        task = {
            "platform_schema_version": 1,
            "platform_policy": {"schema_version": True, "pool": policy.to_json()},
        }
        with self.assertRaises(ValueError):
            runner_config.resolve_step(self.context, task, {"id": "s", "label": "S"})

    def test_manifest_blob_tampering_prevents_any_recovery_overwrite(self):
        migration = migration_module()
        self.history_row()
        binding = identity.plan_binding(self.context)
        storage.atomic_json(self.identity_path, binding.to_json())
        original_queue = self.queue_bytes()
        original_identity = self.identity_path.read_bytes()

        def crash_after_fence(context, manifest):
            original_publish(context, manifest)
            raise RuntimeError("crash after durable intent")

        original_publish = migration._publish_fence
        with mock.patch.object(migration, "_publish_fence", side_effect=crash_after_fence):
            with self.assertRaisesRegex(RuntimeError, "crash after durable intent"):
                migration.apply_import(self.context, actor="tester")

        manifest = migration._load_manifest_from_fence(self.context)
        manifest_path = migration._manifest_path(self.context, str(manifest["id"]))
        queue_record = manifest["queue"]
        identity_record = manifest["identity"]
        assert isinstance(queue_record, dict) and isinstance(identity_record, dict)
        queue_backup = Path(str(queue_record["backup_locator"]))
        identity_backup = Path(str(identity_record["backup_locator"]))
        original_queue_backup = queue_backup.read_bytes()
        original_identity_backup = identity_backup.read_bytes()
        original_manifest = json.loads(json.dumps(manifest))
        cases = {
            "queue_target": lambda: queue_record.update(
                target_bytes=queue_record["target_bytes"] + " "
            ),
            "identity_target": lambda: identity_record.update(
                target_bytes=identity_record["target_bytes"] + " "
            ),
            "queue_backup": lambda: Path(str(queue_record["backup_locator"])).write_text(
                "tampered", encoding="utf-8"
            ),
            "identity_backup": lambda: Path(str(identity_record["backup_locator"])).write_text(
                "tampered", encoding="utf-8"
            ),
        }
        for label, tamper in cases.items():
            with self.subTest(label):
                self.context.tasks_file.write_bytes(original_queue)
                self.identity_path.write_bytes(original_identity)
                storage.atomic_json(manifest_path, original_manifest)
                queue_backup.write_bytes(original_queue_backup)
                identity_backup.write_bytes(original_identity_backup)
                manifest = migration._load_manifest_from_fence(self.context)
                queue_record = manifest["queue"]
                identity_record = manifest["identity"]
                assert isinstance(queue_record, dict) and isinstance(identity_record, dict)
                tamper()
                storage.atomic_json(manifest_path, manifest)
                with self.assertRaisesRegex(ValueError, "manifest hash mismatch") as raised:
                    migration.recover_import(self.context, action="resume", actor="recovery")
                self.assertEqual(raised.exception.reason, "manifest_hash_mismatch")
                self.assertEqual(self.queue_bytes(), original_queue)
                self.assertEqual(self.identity_path.read_bytes(), original_identity)

    def test_manifest_invalid_digest_is_migration_error(self):
        migration = migration_module()
        self.history_row()

        with mock.patch.object(
            migration,
            "_publish_fence",
            side_effect=self.crash_after_publishing_fence(),
        ):
            with self.assertRaisesRegex(RuntimeError, "crash after durable intent"):
                migration.apply_import(self.context, actor="tester")

        manifest = migration._load_manifest_from_fence(self.context)
        queue_record = manifest["queue"]
        assert isinstance(queue_record, dict)
        queue_record["original_hash"] = "not-a-digest"
        storage.atomic_json(migration._manifest_path(self.context, str(manifest["id"])), manifest)

        with self.assertRaisesRegex(ValueError, "manifest queue original_hash") as raised:
            migration.recover_import(self.context, action="resume", actor="recovery")
        self.assertEqual(raised.exception.reason, "invalid_manifest")

    def test_stale_identity_is_rejected_as_authority(self):
        migration = migration_module()
        self.history_row()
        migration.apply_import(self.context, actor="tester")
        config_data = config.read_object(self.context.config_file)
        config_data.pop("tasks_dir", None)
        moved_inbox = self.base / "moved-inbox"
        moved_inbox.mkdir()
        config_data["workspace"] = str(self.base / "moved-workspace")
        config_data["tasks_dir"] = str(moved_inbox)
        config_data["tasks_file"] = str(self.base / "moved-queue.jsonl")
        self.base.joinpath("moved-queue.jsonl").write_bytes(self.queue_bytes())
        storage.atomic_json(self.context.config_file, config_data)
        moved_context = config.resolve_context("one")

        self.task("new-source")
        with self.assertRaisesRegex(ValueError, "identity") as raised:
            discovery.sync(moved_context)
        self.assertEqual(raised.exception.reason, "stale_identity")

    def test_rebind_validates_workspace_ownership_and_destination_refs(self):
        migration = migration_module()
        self.history_row()
        migration.apply_import(self.context, actor="tester")
        old = identity.read_identity(self.context)

        moved_workspace = self.base / "moved-workspace"
        moved_workspace.mkdir()
        moved_queue = self.base / "moved-queue.jsonl"
        moved_queue.write_bytes(self.queue_bytes())
        self.register("other", moved_workspace, tasks_file=self.base / "other.jsonl")
        other_queue = self.base / "other.jsonl"
        other_queue.write_text(json.dumps({"id": "other", "task_file": "other"}) + "\n")
        other_context = config.resolve_context("other")
        migration.apply_import(other_context, actor="tester")

        config_data = config.read_object(self.context.config_file)
        config_data.pop("tasks_dir", None)
        config_data["workspace"] = str(moved_workspace)
        config_data["tasks_file"] = str(moved_queue)
        storage.atomic_json(self.context.config_file, config_data)
        moved_context = config.resolve_context("one")

        with self.assertRaisesRegex(ValueError, "workspace") as raised:
            migration.rebind_identity(moved_context, expected=old, actor="operator", reason="move")
        self.assertEqual(raised.exception.reason, "binding_conflict")

    def test_policy_cas_requires_execution_lease_and_preserves_native_progress(self):
        migration = migration_module()
        self.history_row()
        migration.apply_import(self.context, actor="tester")
        binding = identity.read_identity(self.context)
        local_id = str(self.rows()[0]["id"])
        task = binding.task_ref(local_id)
        patch = migration.TaskPolicyPatch(profile=migration.TaskProfile("review", 1))
        lease = storage.acquire_execution(self.context)
        self.assertIsNotNone(lease)
        try:
            with self.assertRaisesRegex(ValueError, "execution busy"):
                migration.update_task_policy(
                    self.context,
                    task,
                    expected_revision=1,
                    patch=patch,
                    actor="editor",
                    reason="blocked",
                )
        finally:
            lease.close()

        storage.update_task(
            self.context.tasks_file,
            local_id,
            {"status": "done", "stage": "execution", "latest_native": {"attempt": "attempt-1"}},
        )
        updated = migration.update_task_policy(
            self.context,
            task,
            expected_revision=1,
            patch=patch,
            actor="editor",
            reason="dependency edit",
        )
        self.assertEqual(updated.revision, 2)
        row = self.rows()[0]
        self.assertEqual(row["status"], "done")
        self.assertEqual(row["stage"], "execution")
        self.assertEqual(row["latest_native"], {"attempt": "attempt-1"})

    def test_invalid_legacy_source_hash_is_sanitized_without_erasing_native_data(self):
        migration = migration_module()
        self.history_row()
        row = self.rows()[0]
        row["source_hash"] = "not-a-digest"
        storage.write_tasks_jsonl(self.context.tasks_file, [row])

        migration.apply_import(self.context, actor="tester")
        imported = self.rows()[0]
        self.assertEqual(imported["source_hash"], "not-a-digest")
        self.assertIsNone(migration.read_task_policy(self.context, imported).source_hash)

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
        self.assertFalse(storage.queue_fence_path(self.context.tasks_file).exists())

        binding = identity.read_identity(self.context)
        row = self.rows()[0]
        self.assertEqual(row["platform_schema_version"], 1)
        local_id = str(row["id"])
        self.assertEqual(
            models.TaskRef.from_json(row["platform_task_ref"]), binding.task_ref(local_id)
        )
        policy = row["platform_policy"]["pool"]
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

    def test_import_fence_blocks_supported_writers(self):
        migration = migration_module()
        self.history_row()
        original = self.queue_bytes()
        task_id = self.rows()[0]["id"]
        artifact_dir = self.context.artifacts_dir / discovery.source_id("a")
        artifact_dir.mkdir(parents=True, exist_ok=True)
        artifact_marker = artifact_dir / "artifact.txt"
        artifact_marker.write_text("preserve", encoding="utf-8")
        with mock.patch.object(
            migration,
            "_publish_fence",
            side_effect=self.crash_after_publishing_fence(),
        ):
            with self.assertRaisesRegex(RuntimeError, "crash after durable intent"):
                migration.apply_import(self.context, actor="tester")
        self.assertTrue(storage.queue_fence_path(self.context.tasks_file).is_file())

        record = {"runner_schema_version": 1, "ref": {"attempt_id": "attempt-1"}}
        source = self.inbox / "a" / "task.md"
        source.write_text("# Changed during import\n")
        self.addCleanup(source.write_text, "# A task")
        writers = (
            lambda: storage.update_task(self.context.tasks_file, task_id, {"status": "todo"}),
            lambda: storage.append_history(self.context.tasks_file, task_id, {}),
            lambda: storage.upsert_runner_history(
                self.context.tasks_file, task_id, "attempt-1", record
            ),
            lambda: storage._persist_task_update(
                self.context.tasks_file, task_id, {"status": "todo"}
            ),
            lambda: storage.recover_stale_running_tasks(self.context.tasks_file),
            lambda: discovery.sync(self.context),
            lambda: discovery._reset_task(self.context, task_id),
        )
        for writer in writers:
            with self.subTest(writer=writer):
                with self.assertRaises(storage.QueueFenceError):
                    writer()
                self.assertEqual(self.queue_bytes(), original)
        self.assertTrue(artifact_dir.is_dir())
        self.assertEqual(artifact_marker.read_text(encoding="utf-8"), "preserve")

    def test_cli_automatic_preflight_skips_dependency_first_todo(self):
        self.task("dep")
        self.task("next")
        discovery.sync(self.context)
        migration_module().apply_import(self.context, actor="tester")
        rows = self.rows()
        dep = next(row for row in rows if row["source_key"] == "dep")
        next_row = next(row for row in rows if row["source_key"] == "next")
        target = models.TaskRef.from_json(next_row["platform_task_ref"])
        policy = dep["platform_policy"]["pool"]
        policy["dependencies"] = [
            models.Dependency(
                target,
                models.DependencySelector.exact(1, "0" * 64),
            ).to_json()
        ]
        storage.write_tasks_jsonl(self.context.tasks_file, rows)

        seen = []

        def run_task(task_id, callback=None, **kwargs):
            seen.append(task_id)
            current = self.rows()
            for row in current:
                if row["id"] == task_id:
                    row["status"] = "done"
            storage.write_tasks_jsonl(self.context.tasks_file, current)
            return pr.RunResult(True, task_id, None, None, "ok")

        with mock.patch.object(Execution, "run_task", side_effect=run_task):
            result = self.invoke("run", "--project", "one", "--max-tasks", "5")

        self.assertEqual(seen, [next_row["id"]])
        self.assertEqual(result["reason"], "pool_dependencies")
        self.assertEqual(result["completed"], 1)
        self.assertEqual(
            next(row["status"] for row in self.rows() if row["id"] == dep["id"]),
            "todo",
        )

    def test_imported_override_without_dependencies_resolves_configured_runner(self):
        migration = migration_module()
        self.task()
        discovery.sync(self.context)
        storage.atomic_json(
            self.root / "workflows" / "codex.json",
            {
                "steps": [
                    {
                        "id": "s0",
                        "label": "Codex step",
                        "runner": "codex",
                        "role": "planner",
                        "native_binding": "runtime",
                    }
                ]
            },
        )
        context = dataclasses.replace(self.context, workflow="codex")
        rows = self.rows()
        rows[0]["platform_policy"] = {
            "schema_version": 1,
            "overrides": {
                "runner": "codex",
                "role": "planner",
                "native_binding": "runtime",
            },
        }
        storage.write_tasks_jsonl(context.tasks_file, rows)
        migration.apply_import(context, actor="tester")
        row = storage.read_tasks_jsonl(context.tasks_file)[0]
        steps = context.steps(row)
        snapshot = runner_config.resolve_step(context, row, steps[0])
        self.assertEqual(snapshot.runner, "codex")
        self.assertEqual(snapshot.role, "planner")
        self.assertEqual(snapshot.native_binding, "runtime")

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

                fence = storage.queue_fence_path(self.context.tasks_file)
                self.assertTrue(fence.is_file())
                manifest = migration._load_manifest_from_fence(self.context)
                reservation_ids.update(migration._manifest_uuids(manifest))

                report = migration.recover_import(self.context, action="resume", actor="recovery")
                self.assertEqual(report.state, "imported")
                self.assertFalse(fence.exists())
                row = self.rows()[0]
                self.assertEqual(row["platform_policy"]["pool"]["revision"], 1)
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

        fence = storage.queue_fence_path(self.context.tasks_file)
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
            storage.queue_fence_path(alias),
            storage.queue_fence_path(self.context.tasks_file),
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
        self.assertFalse(storage.queue_fence_path(self.context.tasks_file).exists())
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

    def test_prefence_manifest_reuse_validates_binding_ownership(self):
        migration = migration_module()
        self.history_row()
        original = self.queue_bytes()

        def crash_before_fence(context, manifest):
            raise RuntimeError("crash before durable intent")

        with mock.patch.object(migration, "_publish_fence", side_effect=crash_before_fence):
            with self.assertRaisesRegex(RuntimeError, "crash before durable"):
                migration.apply_import(self.context, actor="tester")

        config_data = config.read_object(self.context.config_file)
        config_data["workspace"] = str(self.base / "moved-workspace")
        storage.atomic_json(self.context.config_file, config_data)
        moved_context = config.resolve_context("one")

        with self.assertRaisesRegex(ValueError, "workspace") as raised:
            migration.apply_import(moved_context, actor="tester")
        self.assertEqual(raised.exception.reason, "workspace_locator_mismatch")
        self.assertEqual(self.queue_bytes(), original)
        self.assertFalse(storage.queue_fence_path(self.context.tasks_file).exists())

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

    def test_rebind_audit_failure_preserves_identity_and_retry_is_idempotent(self):
        migration = migration_module()
        self.history_row()
        migration.apply_import(self.context, actor="tester")
        old = identity.read_identity(self.context)
        original_identity = self.identity_path.read_bytes()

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
        audit_path = identity.identity_path(moved_context).parent / "identity-rebinds.json"

        audit_path.write_text("{", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "invalid identity rebind") as raised:
            migration.rebind_identity(
                moved_context, expected=old, actor="operator", reason="host move"
            )
        self.assertEqual(raised.exception.reason, "invalid_rebind_record")
        self.assertEqual(self.identity_path.read_bytes(), original_identity)

        audit_path.unlink()
        with mock.patch.object(migration, "_atomic_json", side_effect=OSError("audit unavailable")):
            with self.assertRaisesRegex(OSError, "audit unavailable"):
                migration.rebind_identity(
                    moved_context, expected=old, actor="operator", reason="host move"
                )
        self.assertEqual(self.identity_path.read_bytes(), original_identity)
        self.assertFalse(audit_path.exists())

        with mock.patch.object(storage, "atomic_json", side_effect=OSError("identity unavailable")):
            with self.assertRaisesRegex(OSError, "identity unavailable"):
                migration.rebind_identity(
                    moved_context, expected=old, actor="operator", reason="host move"
                )
        self.assertEqual(self.identity_path.read_bytes(), original_identity)
        records = json.loads(audit_path.read_text(encoding="utf-8"))["records"]
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["state"], "intent")

        result = migration.rebind_identity(
            moved_context, expected=old, actor="operator", reason="host move"
        )
        records = json.loads(audit_path.read_text(encoding="utf-8"))["records"]
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["state"], "intent")
        self.assertEqual(identity.read_identity(moved_context), result)

    def test_rebind_rejects_nonempty_unbound_destination_but_allows_empty(self):
        migration = migration_module()
        self.history_row()
        migration.apply_import(self.context, actor="tester")
        old = identity.read_identity(self.context)
        original_identity = self.identity_path.read_bytes()

        moved_workspace = self.base / "moved-workspace"
        moved_workspace.mkdir()
        moved_queue = self.base / "moved-queue.jsonl"
        moved_queue.write_text(
            json.dumps({"id": "native", "task_file": "native"}) + "\n", encoding="utf-8"
        )
        config_data = config.read_object(self.context.config_file)
        config_data.pop("tasks_dir", None)
        config_data["workspace"] = str(moved_workspace)
        config_data["tasks_file"] = str(moved_queue)
        storage.atomic_json(self.context.config_file, config_data)
        moved_context = config.resolve_context("one")

        with self.assertRaisesRegex(ValueError, "destination queue is unbound") as raised:
            migration.rebind_identity(
                moved_context, expected=old, actor="operator", reason="host move"
            )
        self.assertEqual(raised.exception.reason, "destination_data_mismatch")
        self.assertEqual(self.identity_path.read_bytes(), original_identity)

        moved_queue.write_bytes(b"")
        result = migration.rebind_identity(
            moved_context, expected=old, actor="operator", reason="host move"
        )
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
        self.assertEqual(row["platform_policy"]["pool"]["revision"], 2)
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
