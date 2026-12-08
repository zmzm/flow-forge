"""Standalone projects: configuration, migration, discovery, locks and CLI integration."""

from __future__ import annotations

import json
import multiprocessing
import os
import shutil
import sqlite3
import subprocess
import sys
import time
import unittest
from dataclasses import FrozenInstanceError, replace
from pathlib import Path
from unittest import mock

from tests import _bootstrap as _bootstrap

# isort: split

import flowforge_agents as agents
import flowforge_config as config
import flowforge_pool_identity as identity
import flowforge_storage as storage
import flowforge_sync as discovery
import headless_runner as hr
import pipeline_runner as pr
from notifications import NullNotifier
from tests.support.projects import ROOT, ProjectCase


def mutate_worker(path, key, ready):
    ready.wait()
    storage.update_task(Path(path), "one", {key: True})


class ConfigurationTests(ProjectCase):
    def test_explicit_project_ignores_legacy_environment(self):
        self.assertEqual(self.context.workspace, self.workspace)
        self.assertEqual(self.context.tasks_file, self.state / "one/tasks.jsonl")
        self.assertFalse(self.context.month_gate)

    def test_registered_resolution_independent_of_cwd(self):
        original = Path.cwd()
        try:
            os.chdir(self.base)
            first = config.resolve_context("one")
            os.chdir(self.workspace)
            self.assertEqual(first, config.resolve_context("one"))
        finally:
            os.chdir(original)

    def test_config_relative_and_cli_relative_paths_and_precedence(self):
        storage.atomic_json(
            self.root / "config.json",
            {"defaults": {"step_timeout": 10, "heartbeat": 5, "month_gate": True}},
        )
        path = self.base / "custom/project.json"
        storage.atomic_json(
            path,
            {
                "id": "custom",
                "workspace": "../external",
                "tasks_dir": "../inbox",
                "step_timeout": 20,
            },
        )
        result = config.resolve_context(
            project_config=str(path), overrides={"step_timeout": 30, "runs_dir": "relative-runs"}
        )
        self.assertEqual(result.step_timeout, 30)
        self.assertEqual(result.heartbeat, 5)
        self.assertTrue(result.month_gate)
        self.assertEqual(result.workspace, self.workspace)
        self.assertEqual(result.runs_dir, (Path.cwd() / "relative-runs").resolve())

    def test_codex_configuration_precedence_and_environment_immutable(self):
        central_home = self.base / "central-codex"
        project_home = self.base / "project-codex"
        cli_home = self.base / "cli-codex"
        central_binary = self.base / "central-codex-bin"
        project_binary = self.base / "project-codex-bin"
        storage.atomic_json(
            self.root / "config.json",
            {"defaults": {"codex_bin": str(central_binary), "codex_home": str(central_home)}},
        )
        raw = config.read_object(self.context.config_file)
        raw.update({"codex_bin": str(project_binary), "codex_home": str(project_home)})
        storage.atomic_json(self.context.config_file, raw)

        original_environment = dict(os.environ)
        with mock.patch.dict(os.environ, {"CODEX_HOME": str(self.base / "process-home")}):
            project_context = config.resolve_context("one")
            cli_context = config.resolve_context("one", overrides={"codex_home": str(cli_home)})

        self.assertEqual(project_context.codex, str(project_binary))
        self.assertEqual(project_context.codex_home, project_home)
        self.assertEqual(project_context.codex_source, "project")
        self.assertEqual(cli_context.codex_home, cli_home)
        self.assertEqual(cli_context.codex_home_source, "cli")
        self.assertEqual(os.environ, original_environment)
        with self.assertRaises(FrozenInstanceError):
            project_context.codex_home = cli_home

    def test_missing_or_ambiguous_project_does_not_guess(self):
        self.invoke("run", "--project", "missing", expected=2)
        self.invoke("run", expected=2)
        with self.assertRaises(ValueError):
            config.resolve_context("one", str(self.context.config_file))

    def test_invalid_configuration(self):
        for overrides in (
            {"max_tasks": 0},
            {"max_runtime": -1},
            {"month_gate": "false"},
            {"step_timeout": "bad"},
            {"source_mode": "unknown"},
        ):
            with self.subTest(overrides=overrides), self.assertRaises(ValueError):
                config.resolve_context("one", overrides=overrides)

    def test_default_is_original_workflow_even_with_extra_agents(self):
        steps = self.context.steps()
        self.assertEqual([s["id"] for s in steps], ["concept", "grounded", "execution"])
        self.assertEqual([s["agent"] for s in steps], self.names[:3])
        self.assertEqual(steps, pr.read_step_configs(ROOT / "steps.json"))

    def test_invocation_task_project_central_workflow_precedence(self):
        for name, count in [("central", 2), ("project", 4), ("task", 1), ("invocation", 5)]:
            self.workflow(name, count)
        storage.atomic_json(self.root / "config.json", {"defaults": {"workflow": "central"}})
        self.assertEqual(len(config.resolve_context("one").steps()), 2)
        raw = config.read_object(self.context.config_file)
        raw["workflow"] = "project"
        storage.atomic_json(self.context.config_file, raw)
        context = config.resolve_context("one")
        self.assertEqual(len(context.steps()), 4)
        self.assertEqual(len(context.steps({"workflow": "task"})), 1)
        self.assertEqual(
            len(replace(context, workflow_override="invocation").steps({"workflow": "task"})), 5
        )
        self.assertEqual(len(context.steps()), 4)
        for candidate, task in [
            (replace(context, workflow_override="absent"), {}),
            (context, {"workflow": "absent"}),
        ]:
            with self.assertRaises(ValueError):
                candidate.steps(task)

    def test_workflow_editor_forks_project_default(self):
        before = (ROOT / "steps.json").read_bytes()
        revised = config.save_project_steps(self.context, self.workflow("short", 2))
        self.assertEqual(len(revised.steps()), 2)
        self.assertEqual(len(config.resolve_context("one").steps()), 2)
        self.assertEqual((ROOT / "steps.json").read_bytes(), before)
        self.assertEqual(len(config.list_projects()), 1)

    def test_inspection_redacts_credentials(self):
        with mock.patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "private-telegram-token"}):
            result = self.invoke("project", "show", "one")
        self.assertNotIn("private-telegram-token", json.dumps(result))

    def test_telegram_settings_precedence_and_project_opt_out(self):
        (self.root / "notifications.env").write_text(
            "TELEGRAM_ENABLED=true\nTELEGRAM_CHAT_ID=123\n"
        )
        with mock.patch.dict(os.environ, {"TELEGRAM_CHAT_ID": "456"}, clear=True):
            settings = config.notification_settings(self.root, {})
            self.assertEqual(settings["TELEGRAM_CHAT_ID"], "456")
            self.assertEqual(settings["TELEGRAM_ENABLED"], "true")
            disabled = config.notification_settings(self.root, {"notifications": False})
        self.assertEqual(disabled["TELEGRAM_ENABLED"], "false")

    def test_imports_and_help_without_environment_or_dotenv(self):
        env = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith(("PROJECT_", "TASKS_", "FLOWFORGE_", "TELEGRAM_"))
        }
        env["PYTHONPATH"] = str(ROOT)
        for name in ["pipeline_runner", "headless_runner", "flowforge_cli", "flowforge_config"]:
            result = subprocess.run(
                [sys.executable, "-c", "import " + name],
                env=env,
                cwd=self.base,
                capture_output=True,
                text=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
        for name in ["flowforge", "run-task.py", "watch-task.py", "tasks-ui.py"]:
            result = subprocess.run(
                [sys.executable, str(ROOT / name), "--help"],
                env=env,
                cwd=self.base,
                capture_output=True,
                text=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("PROJECT_DIR", env)


class LibraryTests(ProjectCase):
    def test_complete_library_preserves_all_bytes(self):
        entries = agents.catalog(self.context)
        self.assertEqual([i["id"] for i in entries], sorted(self.names))
        for name in self.names:
            self.assertEqual(
                (self.source / (name + ".md")).read_bytes(),
                (self.library / "agents" / (name + ".md")).read_bytes(),
            )
        self.assertEqual(
            agents.validate_agents(self.context, ["custom"])["custom"]["model"], "fixture/custom"
        )

    def test_preview_no_state_and_lists_unsupported_files(self):
        destination = self.base / "never-created/library"
        (self.source / "unsupported.yaml").write_text("agent: nope")
        result = agents.import_library(self.source, destination)
        self.assertFalse(result["ready"])
        self.assertEqual(len(result["agents"]), 6)
        self.assertEqual(len(result["skipped"]), 1)
        self.assertFalse(destination.parent.exists())
        with self.assertRaises(ValueError):
            agents.import_library(self.source, destination, apply=True)
        self.assertFalse(destination.parent.exists())

    def test_repeat_import_never_overwrites_local_edits(self):
        result = agents.import_library(self.source, self.library)
        self.assertTrue(all(item["action"] == "identical" for item in result["agents"]))
        target = self.library / "agents/custom.md"
        target.write_text(target.read_text() + "local edit")
        result = agents.import_library(self.source, self.library)
        self.assertFalse(result["ready"])
        with self.assertRaises(ValueError):
            agents.import_library(self.source, self.library, apply=True)
        self.assertIn("local edit", target.read_text())

    def test_staged_import_keeps_recoverable_backup(self):
        (self.source / "extra.md").write_bytes((self.source / "custom.md").read_bytes())
        result = agents.import_library(self.source, self.library, apply=True)
        self.assertTrue(Path(result["backup"]).is_dir())
        self.assertFalse((Path(result["backup"]) / "agents/extra.md").exists())
        self.assertTrue((self.library / "agents/extra.md").exists())

    def test_missing_dependency_explicitly_blocks_import(self):
        path = self.source / "custom.md"
        path.write_text(path.read_text() + "\n{file:../prompts/missing.txt}\n")
        preview = agents.import_library(self.source, self.library)
        self.assertFalse(preview["ready"])
        self.assertTrue(any("missing dependency" in issue for issue in preview["issues"]))

    def test_explicit_reusable_resource_migrates_and_source_can_disappear(self):
        support = self.source.parent / "prompts/common.txt"
        support.parent.mkdir()
        support.write_text("REUSABLE_RESOURCE")
        path = self.source / "custom.md"
        path.write_text(path.read_text() + "\n{file:../prompts/common.txt}\n")
        library = self.root / "independent-library"
        result = agents.import_library(
            self.source, library, {str(support): "resources/common.txt"}, apply=True
        )
        self.assertTrue(result["ready"])
        context = replace(self.context, agents_dir=library)
        shutil.rmtree(self.source.parent)
        self.assertEqual(
            agents.validate_agents(context, ["custom"])["custom"]["model"], "fixture/custom"
        )
        snapshot = self.base / "runtime-snapshot"
        environment = agents.prepare_opencode(context, snapshot)
        self.assertEqual(environment["OPENCODE_CONFIG_DIR"], str(snapshot))
        definition = (snapshot / "agents/custom.md").read_text()
        self.assertIn(str(snapshot / "resources/common.txt"), definition)
        self.assertEqual((snapshot / "resources/common.txt").read_text(), "REUSABLE_RESOURCE")
        self.assertNotIn(str(self.source.parent), definition)
        self.workflow("custom-only", agent="custom")
        context = replace(context, workflow="custom-only")
        self.task()
        discovery.sync(context)
        from flowforge_execution import Execution

        lock = Execution.open(context)
        try:
            outcome = hr.run_batch(
                hr.BatchConfig(), NullNotifier(), context=context, quiet=True, execution=lock
            )
        finally:
            lock.close()
        self.assertEqual(outcome.completed, 1)

    def test_secret_resources_refused(self):
        secret = self.base / ".env"
        secret.write_text("TOKEN=fixture")
        result = agents.import_library(
            self.source, self.base / "target", {str(secret): "resources/env"}
        )
        self.assertFalse(result["ready"])

    def test_invalid_and_missing_agent_identifiers(self):
        with self.assertRaises(ValueError):
            agents.validate_agents(self.context, ["../escape"])
        path = self.library / "agents/broken.md"
        path.write_text("not frontmatter")
        with self.assertRaises(ValueError):
            agents.validate_agents(self.context, ["broken"])

    def test_project_override_is_explicit_and_model_matches_injected_definition(self):
        project_agents = self.workspace / ".opencode/agents"
        project_agents.mkdir(parents=True)
        override = (
            (self.library / "agents/review.md")
            .read_text()
            .replace("fixture/review", "project/model")
        )
        (project_agents / "review.md").write_text(override)
        with self.assertRaises(ValueError):
            agents.validate_agents(self.context, ["review"])
        context = replace(self.context, project_agents=True)
        item = agents.validate_agents(context, ["review"])["review"]
        self.assertEqual(item["origin"], "project")
        self.assertEqual(item["model"], "project/model")
        snapshot = self.base / "snapshot"
        agents.prepare_opencode(context, snapshot)
        self.assertEqual((snapshot / "agents/review.md").read_text(), override)

    def test_catalog_selection_has_no_step_allowlist(self):
        self.workflow("many", 5, "custom")
        task = {"id": "a", "agents": {"s1": "repair"}}
        context = replace(self.context, workflow="many")
        steps = pr.build_pipeline_steps(
            task=task,
            task_file=self.task(),
            context=context,
        )
        self.assertEqual(len(steps), 5)
        self.assertEqual(steps[1]["agent"], "repair")
        self.assertEqual(steps[2]["agent"], "custom")
        self.assertEqual(steps[1]["display_model"], "fixture/repair")


class DiscoveryTests(ProjectCase):
    def test_recursive_deterministic_stable_ids_and_root_task(self):
        self.task("z/common")
        self.task("a/common")
        self.task(".")
        (self.inbox / "ignore.md").write_text("ignored")
        self.assertEqual(list(discovery.discover(self.inbox)), [".", "a/common", "z/common"])
        result = discovery.sync(self.context)
        self.assertEqual(len(result["added"]), 3)
        tasks = pr.read_tasks_jsonl(self.context.tasks_file)
        self.assertEqual(len({t["id"] for t in tasks}), 3)
        ids = {t["source_key"]: t["id"] for t in tasks}
        self.task("first")
        discovery.sync(self.context)
        for row in pr.read_tasks_jsonl(self.context.tasks_file):
            if row["source_key"] in ids:
                self.assertEqual(row["id"], ids[row["source_key"]])

    def test_repeat_sync_preserves_status_sessions_overrides_and_unknown_fields(self):
        self.task("a")
        self.task("b")
        discovery.sync(self.context)
        tasks = pr.read_tasks_jsonl(self.context.tasks_file)
        for i, task in enumerate(tasks):
            task.update(
                status=["done", "failed"][i],
                session_id="session",
                outputs={"concept": "/old/output"},
                run_steps=["execution"],
                agents={"execution": "custom"},
                workflow="other",
                history=[{"x": 1}],
                unknown={"hello": "world"},
            )
        pr.write_tasks_jsonl(self.context.tasks_file, tasks)
        discovery.sync(self.context)
        after = pr.read_tasks_jsonl(self.context.tasks_file)
        for before, current in zip(tasks, after, strict=True):
            for key, value in before.items():
                self.assertEqual(current[key], value)
        self.assertEqual(len(after), 2)

    def test_change_requires_reset_and_missing_sources_retained(self):
        source = self.task()
        discovery.sync(self.context)
        row = pr.read_tasks_jsonl(self.context.tasks_file)[0]
        storage.update_task(self.context.tasks_file, row["id"], {"status": "done"})
        source.write_text("# changed")
        report = discovery.sync(self.context)
        self.assertEqual(report["changed"], [row["id"]])
        self.assertEqual(pr.read_tasks_jsonl(self.context.tasks_file)[0]["status"], "done")
        with self.assertRaises(ValueError):
            pr.run_selected_task(row["id"], context=self.context)
        discovery.reset_task(self.context, row["id"])
        after = pr.read_tasks_jsonl(self.context.tasks_file)[0]
        self.assertEqual(after["status"], "todo")
        self.assertNotIn("source_changed", after)
        source.unlink()
        report = discovery.sync(self.context)
        self.assertEqual(report["missing"], [row["id"]])
        self.assertEqual(len(pr.read_tasks_jsonl(self.context.tasks_file)), 1)
        with self.assertRaises((ValueError, FileNotFoundError)):
            pr.run_selected_task(row["id"], context=self.context)

    def test_sync_preserves_policy_and_invalidates_changed_source(self):
        import flowforge_pool_migration as migration
        import flowforge_pool_models as models

        source = self.task()
        discovery.sync(self.context)
        migration.apply_import(self.context, actor="tester")
        binding = identity.read_identity(self.context)
        local_id = str(pr.read_tasks_jsonl(self.context.tasks_file)[0]["id"])
        task = binding.task_ref(local_id)
        patch = migration.TaskPolicyPatch(profile=migration.TaskProfile("review", 1))
        policy = migration.update_task_policy(
            self.context,
            task,
            expected_revision=1,
            patch=patch,
            actor="editor",
            reason="select profile",
        )
        self.assertEqual(policy.profile, migration.TaskProfile("review", 1))
        storage.update_task(
            self.context.tasks_file,
            local_id,
            {
                "status": "done",
                "outputs": {"execution": "native-output"},
                "checkpoints": {"execution": {"revision": 7}},
                "history": [{"runner_schema_version": 1, "ref": {"attempt_id": "attempt-1"}}],
            },
        )

        source.write_text("# changed")
        changed = discovery.sync(self.context)
        row = pr.read_tasks_jsonl(self.context.tasks_file)[0]
        current_policy = migration.read_task_policy(self.context, row)
        self.assertEqual(changed["changed"], [local_id])
        self.assertEqual(current_policy.revision, 3)
        self.assertEqual(current_policy.profile, migration.TaskProfile("review", 1))
        self.assertEqual(current_policy.source_hash, row["observed_source_hash"])
        self.assertEqual(row["status"], "done")
        self.assertEqual(row["outputs"], {"execution": "native-output"})
        self.assertEqual(row["checkpoints"], {"execution": {"revision": 7}})
        self.assertEqual(row["history"][0]["ref"]["attempt_id"], "attempt-1")

        discovery.sync(self.context)
        unchanged_row = pr.read_tasks_jsonl(self.context.tasks_file)[0]
        self.assertEqual(migration.read_task_policy(self.context, unchanged_row).revision, 3)
        source.unlink()
        discovery.sync(self.context)
        missing_row = pr.read_tasks_jsonl(self.context.tasks_file)[0]
        self.assertTrue(missing_row["source_missing"])
        self.assertEqual(models.TaskRef.from_json(missing_row["platform_task_ref"]), task)
        self.assertEqual(migration.read_task_policy(self.context, missing_row).revision, 3)

        source.write_text("# changed")
        restored = discovery.sync(self.context)
        self.assertEqual(restored["restored"], [local_id])
        self.assertEqual(
            migration.read_task_policy(
                self.context, pr.read_tasks_jsonl(self.context.tasks_file)[0]
            ).revision,
            3,
        )

        self.task("b")
        discovery.sync(self.context)
        new_row = next(
            row for row in pr.read_tasks_jsonl(self.context.tasks_file) if row["source_key"] == "b"
        )
        new_policy = migration.read_task_policy(self.context, new_row)
        self.assertEqual(
            models.TaskRef.from_json(new_row["platform_task_ref"]).local_id, new_row["id"]
        )
        self.assertEqual(new_policy.revision, 1)
        self.assertEqual(new_policy.dependencies, ())

    def test_dry_run_preflight_and_status_create_no_state(self):
        self.task()
        self.assertFalse(self.state.exists())
        preview = self.invoke("sync", "--project", "one", "--dry-run")
        self.assertEqual(len(preview["added"]), 1)
        self.invoke("doctor", "--project", "one")
        self.invoke("status", "--project", "one")
        self.assertFalse(self.state.exists())
        self.assertFalse(self.context.tasks_file.with_name("tasks.jsonl.mutation.lock").exists())

    def test_symlink_directories_and_files_are_ignored(self):
        outside = self.base / "outside"
        outside.mkdir()
        (outside / "task.md").write_text("outside")
        (self.inbox / "linked-directory").symlink_to(outside, target_is_directory=True)
        (self.inbox / "task.md").symlink_to(outside / "task.md")
        self.assertEqual(discovery.discover(self.inbox), {})

    def test_malformed_queue_and_collisions_do_not_modify_queue(self):
        self.task()
        for bad in [
            "[]\n",
            "{not json}\n",
            '{"id":"a","task_file":"a"}\n{"id":"a","task_file":"b"}\n',
            json.dumps({"id": discovery.source_id("a"), "task_file": "existing"}) + "\n",
        ]:
            self.context.tasks_file.parent.mkdir(parents=True, exist_ok=True)
            self.context.tasks_file.write_text(bad)
            with self.assertRaises(ValueError):
                discovery.sync(self.context)
            self.assertEqual(self.context.tasks_file.read_text(), bad)

    def test_jsonl_only_sync_explicitly_rejected(self):
        queue = self.base / "queue.jsonl"
        queue.write_text("")
        self.register("jsonl", self.workspace, tasks_file=queue)
        self.invoke("sync", "--project", "jsonl", "--dry-run", expected=2)


class LockTests(ProjectCase):
    def test_workspace_alias_and_shared_queue_conflict_but_distinct_projects_do_not(self):
        lock = storage.acquire_execution(self.context)
        self.addCleanup(lock.close)
        alias = self.base / "workspace-alias"
        alias.symlink_to(self.workspace)
        shared_workspace = replace(
            self.context,
            project_id="alias",
            workspace=alias,
            tasks_file=self.base / "other.jsonl",
            runs_dir=self.base / "other-runs",
        )
        self.assertIsNone(storage.acquire_execution(shared_workspace))
        other_workspace = self.base / "other-workspace"
        other_workspace.mkdir()
        shared_queue = replace(
            self.context, workspace=other_workspace, runs_dir=self.base / "other-runs"
        )
        self.assertIsNone(storage.acquire_execution(shared_queue))
        distinct = replace(shared_queue, tasks_file=self.base / "other.jsonl")
        other = storage.acquire_execution(distinct)
        self.assertIsNotNone(other)
        other.close()

    def test_legacy_run_lock_is_also_observed(self):
        handle = pr.acquire_lock(self.context.runs_dir / ".flowforge.lock")
        try:
            self.assertIsNone(storage.acquire_execution(self.context))
        finally:
            pr.release_lock(handle)

    def test_queue_transactions_preserve_concurrent_field_edits(self):
        pr.write_tasks_jsonl(
            self.context.tasks_file, [{"id": "one", "task_file": "unused", "status": "todo"}]
        )
        ctx = multiprocessing.get_context("spawn")
        ready = ctx.Event()
        workers = [
            ctx.Process(
                target=mutate_worker, args=(str(self.context.tasks_file), "field" + str(i), ready)
            )
            for i in range(6)
        ]
        for worker in workers:
            worker.start()
        ready.set()
        for worker in workers:
            worker.join(5)
            self.assertEqual(worker.exitcode, 0)
        task = pr.read_tasks_jsonl(self.context.tasks_file)[0]
        self.assertTrue(all(task["field" + str(i)] for i in range(6)))

    def test_busy_json_is_distinct_and_does_not_recover_active_task(self):
        self.task()
        discovery.sync(self.context)
        task_id = pr.read_tasks_jsonl(self.context.tasks_file)[0]["id"]
        storage.update_task(self.context.tasks_file, task_id, {"status": "running"})
        lock = storage.acquire_execution(self.context)
        try:
            result = self.invoke("run", "--project", "one")
            self.assertEqual(result["reason"], "busy")
            self.assertTrue(result["busy"])
            self.assertEqual(pr.read_tasks_jsonl(self.context.tasks_file)[0]["status"], "running")
        finally:
            lock.close()


class EndToEndTests(ProjectCase):
    def test_two_external_projects_run_with_shared_library_and_absolute_outputs(self):
        self.task("a")
        self.task("b")
        second_workspace = self.base / "second"
        second_workspace.mkdir()
        second_inbox = self.base / "second-inbox"
        (second_inbox / "task-1").mkdir(parents=True)
        second_source = second_inbox / "task-1/task.md"
        second_source.write_text("# second")
        self.register("two", second_workspace, second_inbox)
        for name in ("one", "two"):
            result = self.invoke("run", "--project", name, "--sync", "--max-tasks", "3")
            self.assertEqual(result["failed"], 0)
            self.assertGreater(result["completed"], 0)
            self.assertEqual(result["reason"], "queue_empty")
            context = config.resolve_context(name)
            for task in pr.read_tasks_jsonl(context.tasks_file):
                self.assertEqual(task["status"], "done")
                self.assertEqual(len(task["outputs"]), 3)
                for value in task["outputs"].values():
                    self.assertTrue(Path(value).is_relative_to(context.artifacts_dir))
                    self.assertTrue(Path(value).exists())
        self.assertEqual(sorted(p.name for p in (self.inbox / "a").iterdir()), ["task.md"])
        self.assertEqual(sorted(p.name for p in second_source.parent.iterdir()), ["task.md"])
        calls = [
            json.loads(line) for line in (self.workspace / "calls.jsonl").read_text().splitlines()
        ]
        self.assertEqual(len(calls), 6)
        self.assertEqual(
            [c["args"][c["args"].index("--agent") + 1] for c in calls[:3]], self.names[:3]
        )
        self.assertEqual(
            calls[0]["args"][calls[0]["args"].index("--model") + 1], "deepseek/deepseek-flash"
        )
        self.assertFalse((self.workspace / ".opencode").exists())

    def test_task_workflow_custom_steps_and_resume(self):
        self.workflow("custom", 4, "custom")
        self.task()
        discovery.sync(self.context)
        row = pr.read_tasks_jsonl(self.context.tasks_file)[0]
        storage.update_task(
            self.context.tasks_file,
            row["id"],
            {"workflow": "custom", "agents": {"s2": "repair"}, "run_steps": ["s0"]},
        )
        self.invoke("run", "--project", "one", "--task-id", row["id"])
        storage.update_task(
            self.context.tasks_file,
            row["id"],
            {"status": "failed", "stage_id": "s1", "session_id": "ses-interrupted"},
            remove=("run_steps",),
        )
        result = self.invoke("run", "--project", "one", "--task-id", row["id"])
        self.assertEqual(result["completed"], 1)
        calls = [json.loads(s) for s in (self.workspace / "calls.jsonl").read_text().splitlines()][
            1:
        ]
        self.assertEqual(len(calls), 3)
        self.assertIn("--session", calls[0]["args"])
        self.assertEqual(
            calls[0]["args"][calls[0]["args"].index("--session") + 1], "ses-interrupted"
        )
        self.assertTrue(all("--session" not in c["args"] for c in calls[1:]))
        self.assertIn("repair", calls[1]["args"])
        self.assertEqual(len(self.context.steps()), 3)

    def test_json_empty_failed_completed_and_month_gated(self):
        self.invoke("sync", "--project", "one")
        self.assertEqual(self.invoke("run", "--project", "one")["reason"], "queue_empty")
        self.task()
        discovery.sync(self.context)
        (self.workspace / "fail").touch()
        result = self.invoke("run", "--project", "one", expected=1)
        self.assertEqual(result["reason"], "stop_on_failure")
        self.assertEqual(result["failed"], 1)
        (self.workspace / "fail").unlink()
        task_id = pr.read_tasks_jsonl(self.context.tasks_file)[0]["id"]
        self.assertEqual(
            self.invoke("run", "--project", "one", "--task-id", task_id)["reason"], "completed"
        )
        source = self.task("future")
        queue = self.base / "month.jsonl"
        pr.write_tasks_jsonl(queue, [{"id": "f999-d1", "task_file": str(source), "status": "todo"}])
        self.register("month", self.workspace, tasks_file=queue, month_gate=True)
        self.assertEqual(self.invoke("run", "--project", "month")["reason"], "month_gated")

    def test_status_correlates_project_not_matching_task_ids(self):
        from flowforge_status import session_prefix, status
        from tests.support.opencode_db import add_session, make_db

        self.task()
        discovery.sync(self.context)
        row = pr.read_tasks_jsonl(self.context.tasks_file)[0]
        storage.update_task(self.context.tasks_file, row["id"], {"status": "running"})
        path = self.base / "sessions.db"
        db = make_db(path)
        now = int(time.time() * 1000)
        add_session(db, "unrelated", title=row["id"] + ": task.md", updated=now)
        db.commit()
        db.close()
        self.assertIsNone(status(self.context, path)["tasks"][0]["session"])
        db = sqlite3.connect(path)
        add_session(
            db, "own", title=session_prefix(self.context) + row["id"] + ": task.md", updated=now
        )
        db.commit()
        db.close()
        self.assertEqual(status(self.context, path)["tasks"][0]["session"]["id"], "own")

    def test_recovery_only_touches_selected_queue(self):
        self.task()
        discovery.sync(self.context)
        row = pr.read_tasks_jsonl(self.context.tasks_file)[0]
        storage.update_task(self.context.tasks_file, row["id"], {"status": "running"})
        other = self.base / "other.jsonl"
        pr.write_tasks_jsonl(other, [{"id": "other", "status": "running"}])
        self.invoke("run", "--project", "one")
        self.assertEqual(pr.read_tasks_jsonl(other)[0]["status"], "running")
        self.assertEqual(pr.read_tasks_jsonl(self.context.tasks_file)[0]["status"], "failed")


if __name__ == "__main__":
    unittest.main()


class AdditionalContracts(ProjectCase):
    def test_legacy_entrypoints_share_new_execution_locks(self):
        self.task()
        discovery.sync(self.context)
        lock = storage.acquire_execution(self.context)
        try:
            result = subprocess.run(
                [sys.executable, str(ROOT / "run-task.py"), "--project", "one", "--json"],
                capture_output=True,
                text=True,
                cwd=self.base,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout)["reason"], "busy")
        finally:
            lock.close()

    def test_stdout_is_one_json_document_in_subprocess(self):
        self.task()
        result = subprocess.run(
            [
                sys.executable,
                str(ROOT / "flowforge"),
                "run",
                "--project",
                "one",
                "--sync",
                "--json",
            ],
            capture_output=True,
            text=True,
            cwd=self.base,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(result.stdout)
        self.assertEqual(data["completed"], 1)
        self.assertTrue(data["outcomes"][0]["attempt_id"])
        self.assertTrue(data["outcomes"][0]["session_id"])
        self.assertIn("Stage started", result.stderr)

    def test_source_swap_to_symlink_is_refused_after_sync(self):
        source = self.task()
        discovery.sync(self.context)
        row = pr.read_tasks_jsonl(self.context.tasks_file)[0]
        outside = self.base / "outside.md"
        outside.write_text("# A task")
        source.unlink()
        source.symlink_to(outside)
        with self.assertRaises(ValueError):
            pr.run_selected_task(row["id"], context=self.context)

    def test_explicit_run_steps_wins_over_resume_in_new_mode(self):
        self.task()
        discovery.sync(self.context)
        row = pr.read_tasks_jsonl(self.context.tasks_file)[0]
        artifact = self.context.artifacts_dir / discovery.source_id("a")
        artifact.mkdir(parents=True)
        (artifact / "grounded-plan.md").write_text("input")
        storage.update_task(
            self.context.tasks_file,
            row["id"],
            {"status": "failed", "run_steps": ["execution"], "session_id": "resume"},
        )
        self.invoke("run", "--project", "one", "--task-id", row["id"])
        calls = [
            json.loads(line) for line in (self.workspace / "calls.jsonl").read_text().splitlines()
        ]
        self.assertEqual(len(calls), 1)
        self.assertIn("execution-plan", calls[0]["args"])

    def test_explicit_path_mapping_defers_project_document_until_preflight(self):
        agent = self.source / "custom.md"
        agent.write_text(agent.read_text() + "\nRead docs/RULES.md\n")
        library = self.root / "mapped-library"
        report = agents.import_library(
            self.source,
            library,
            apply=True,
            path_maps={"docs/RULES.md": "{{workspace}}/docs/RULES.md"},
        )
        self.assertTrue(report["ready"])
        context = replace(self.context, agents_dir=library)
        with self.assertRaises(ValueError):
            agents.validate_agents(context, ["custom"])
        rules = self.workspace / "docs/RULES.md"
        rules.parent.mkdir()
        rules.write_text("Rules")
        self.assertEqual(agents.validate_agents(context, ["custom"])["custom"]["issues"], [])
        shutil.rmtree(self.source.parent)
        snapshot = self.base / "snapshot"
        agents.prepare_opencode(context, snapshot)
        self.assertIn(str(rules), (snapshot / "agents/custom.md").read_text())

    def test_nested_dependencies_are_reported_before_import(self):
        prompts = self.source.parent / "prompts"
        prompts.mkdir()
        support = prompts / "support.md"
        support.write_text("Read {file:missing.md}")
        report = agents.import_library(
            self.source, self.root / "different", {str(prompts): "prompts"}
        )
        self.assertFalse(report["ready"])
        self.assertTrue(any("nested dependency" in issue for issue in report["issues"]))

    def test_project_json_agents_preserve_configuration_and_model_origin(self):
        (self.workspace / "opencode.jsonc").write_text("""{
          // Local project settings remain available.
          "agent": {"json-review": {
            "description": "JSON agent", "mode": "primary", "model": "project/model",
            "prompt": "Preserve literal comma ,} text", "permission": {"edit": "deny"},
          },},
        }""")
        context = replace(self.context, project_agents=True)
        item = agents.validate_agents(context, ["json-review"])["json-review"]
        self.assertEqual(item["origin"], "project_json")
        self.assertEqual(item["model"], "project/model")
        snapshot = self.base / "json-snapshot"
        agents.prepare_opencode(context, snapshot)
        definition = json.loads((snapshot / "opencode.json").read_text())["agent"]["json-review"]
        self.assertEqual(definition["permission"], {"edit": "deny"})
        self.assertEqual(definition["prompt"], "Preserve literal comma ,} text")

    def test_later_opencode_content_cannot_silently_override_selected_agent(self):
        with mock.patch.dict(
            os.environ,
            {
                "OPENCODE_CONFIG_CONTENT": json.dumps(
                    {"agent": {"custom": {"model": "other/model"}}}
                )
            },
        ):
            with self.assertRaises(ValueError):
                agents.validate_agents(self.context, ["custom"])

    def test_new_mode_notifications_include_project_and_failures_are_safe(self):
        from notifications import SafeNotifier
        from notifications.telegram import TelegramNotifier
        from tests.support.notifiers import BreakingNotifier, RecordingNotifier

        self.task()
        discovery.sync(self.context)
        recorder = RecordingNotifier()
        outcome = hr.run_batch(hr.BatchConfig(), recorder, context=self.context, quiet=True)
        self.assertEqual(outcome.completed, 1)
        self.assertEqual(recorder.events[0][1]["project"], "one")
        self.assertEqual(recorder.events[-1][1]["project"], "one")
        messages = []
        notifier = TelegramNotifier("123456:" + "s" * 35, "987654", transport=messages.append)
        notifier.task_started(recorder.events[0][1])
        notifier.run_completed(recorder.events[-1][1])
        self.assertIn("[one]", messages[0])
        self.assertIn("Project: one", messages[-1])
        self.task("b")
        discovery.sync(self.context)
        outcome = hr.run_batch(
            hr.BatchConfig(), SafeNotifier(BreakingNotifier()), context=self.context, quiet=True
        )
        self.assertEqual(outcome.completed, 1)

    def test_invalid_agents_report_errors_without_running_open_code(self):
        target = self.library / "agents/custom.md"
        target.write_text("---\ndescription: bad\nmode: impossible\n---\nbody")
        self.workflow("bad-agent", agent="custom")
        self.task()
        discovery.sync(self.context)
        result = self.invoke("run", "--project", "one", "--workflow", "bad-agent", expected=2)
        self.assertEqual(result["reason"], "configuration_error")
        self.assertFalse((self.workspace / "calls.jsonl").exists())

    def test_alias_workspace_busy_does_not_make_selected_stale_queue_active(self):
        from flowforge_status import status

        self.task()
        discovery.sync(self.context)
        row = pr.read_tasks_jsonl(self.context.tasks_file)[0]
        storage.update_task(self.context.tasks_file, row["id"], {"status": "running"})
        alias = replace(
            self.context,
            tasks_file=self.base / "other-queue.jsonl",
            runs_dir=self.base / "other-runs",
        )
        lock = storage.acquire_execution(alias)
        try:
            result = status(self.context, self.base / "no.db")
            self.assertTrue(result["busy"])
            self.assertEqual(result["running"], [])
            self.assertEqual(result["stale_running"], [row["id"]])
        finally:
            lock.close()


class AgentMigrationReferences(ProjectCase):
    def test_examples_outputs_and_permission_destinations_are_not_dependencies(self):
        text = """Write <task-folder>/concept-plan.md and <task-folder>/.state.json.
Example: GET /assignments/search. Each file(s)/area(s) and docs/comments.
".opencode/tasks/*/grounded-plan.md": allow
Example .opencode/tasks/example/task.md
Read docs/SERENA-RULES.md and {file:../prompts/support.txt}.
"""
        self.assertEqual(
            agents.references(text), ["../prompts/support.txt", "docs/SERENA-RULES.md"]
        )

    def test_internal_agent_references_relocate_and_globs_resolve(self):
        source = self.source / "custom.md"
        source.write_text(source.read_text() + "\nRead agents/review.md and agents/grounded*.md\n")
        library = self.root / "relocated"
        report = agents.import_library(self.source, library, apply=True)
        self.assertTrue(report["ready"])
        context = replace(self.context, agents_dir=library)
        shutil.rmtree(self.source.parent)
        self.assertEqual(agents.validate_agents(context, ["custom"])["custom"]["issues"], [])
        snapshot = self.base / "snapshot"
        agents.prepare_opencode(context, snapshot)
        text = (snapshot / "agents/custom.md").read_text()
        self.assertIn(str(snapshot / "agents/review.md"), text)
        self.assertIn(str(snapshot / "agents/grounded*.md"), text)

    def test_metadata_corrections_preserve_authoritative_original_bytes(self):
        source = self.source / "custom.md"
        source.write_text(
            source.read_text().replace("mode: primary", "mode: primary\ndisbled: true")
        )
        before = source.read_bytes()
        library = self.root / "corrected"
        report = agents.import_library(
            self.source, library, apply=True, path_maps={"disbled: true": "disable: true"}
        )
        self.assertTrue(report["ready"])
        self.assertEqual((library / "agents/custom.md").read_bytes(), before)
        context = replace(self.context, agents_dir=library)
        entry = next(x for x in agents.catalog(context) if x["id"] == "custom")
        self.assertEqual(entry["issues"], ["Agent is disabled"])

    def test_identical_project_backup_does_not_override_central_origin(self):
        project = self.workspace / ".opencode/agents"
        project.mkdir(parents=True)
        shutil.copyfile(self.library / "agents/custom.md", project / "custom.md")
        entry = agents.validate_agents(self.context, ["custom"])["custom"]
        self.assertEqual(entry["origin"], "central")
        self.assertEqual(entry["path"], str(self.library / "agents/custom.md"))
