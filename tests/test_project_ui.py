"""Optional Textual pilot checks; the headless suite does not require Textual."""

import hashlib
import json
import threading
import unittest
from dataclasses import replace
from unittest import mock
from uuid import uuid4

from tests import _bootstrap as _bootstrap

# isort: split

import flowforge_cli as cli
import flowforge_config as config
import flowforge_pool_migration as migration
import flowforge_pool_models as models
import flowforge_service as service
import flowforge_storage as storage
import flowforge_sync as discovery
import pipeline_runner as pr
from flowforge_pool_identity import read_valid_identity
from tests.support.attempts import cancelled_attempt
from tests.support.projects import ROOT, ProjectCase

try:
    from textual.widgets import Input
except ImportError:
    Input = None

if Input is not None:
    from textual.widgets import DataTable, RichLog, Static, TextArea

    import flowforge_navigation_ui as navigation_ui
    import flowforge_sections as sections
    import flowforge_ui as ui


@unittest.skipIf(Input is None, "Textual is optional; run with the UI virtual environment")
class ProjectUITests(ProjectCase, unittest.IsolatedAsyncioTestCase):
    def mixed_workflow_context(self):
        steps = self.workflow("mixed")
        steps.append(
            {
                "id": "codex-step",
                "label": "[bold]Codex fixture[/bold]",
                "runner": "codex",
                "role": "planner",
                "native_binding": "runtime",
                "model": "[red]fixture/model[/red]",
            }
        )
        storage.atomic_json(self.root / "workflows" / "mixed.json", {"steps": steps})
        return replace(self.context, workflow="mixed")

    def dependency_row(self):
        self.task()
        discovery.sync(self.context)
        import flowforge_pool_migration as migration

        migration.apply_import(self.context, actor="test")
        rows = pr.read_tasks_jsonl(self.context.tasks_file)
        task_ref = models.TaskRef.from_json(rows[0]["platform_task_ref"])
        policy = rows[0]["platform_policy"]["pool"]
        policy["dependencies"] = [
            models.Dependency(
                task_ref,
                models.DependencySelector.exact(1, "0" * 64),
            ).to_json()
        ]
        storage.write_tasks_jsonl(self.context.tasks_file, rows)
        return rows[0]["id"]

    async def test_pool_dependency_guard_blocks_cli_tui_and_api2_spawn(self):
        task_id = self.dependency_row()
        successful = pr.RunResult(True, task_id, None, None, "must not run")

        with mock.patch.object(cli.Execution, "run_task", return_value=successful) as cli_run:
            response = self.invoke("run", "--project", "one", "--task-id", task_id, expected=2)
        cli_run.assert_not_called()
        self.assertEqual(response["reason"], "configuration_error")

        app = ui.TasksUI(self.context)
        async with app.run_test() as pilot:
            screen = app.screen
            with mock.patch.object(ui.Execution, "run_task", return_value=successful) as ui_run:
                screen._start_task_run(task_id)
                await pilot.pause(0.2)
            ui_run.assert_not_called()
            self.assertFalse(screen.runner_active)

        api = service.ExecutionAPI(self.base / "requests", {"one"})
        self.addCleanup(api.close)
        payload = {
            "workflow": "task-execution",
            "request_id": str(uuid4()),
            "input": {
                "project": "one",
                "task_id": task_id,
                "task_sha256": hashlib.sha256(self.task().read_bytes()).hexdigest(),
            },
        }
        record_path = api.state / ("execution-" + payload["request_id"] + ".json")
        with (
            mock.patch.object(
                service.subprocess,
                "Popen",
                side_effect=AssertionError("API 2 spawned a blocked task"),
            ) as spawn,
            self.assertRaises(service.Failure),
        ):
            api.submit(payload)
        spawn.assert_not_called()
        self.assertFalse(record_path.exists())

    async def test_task_editor_preserves_policy_and_rejects_import_fence(self):
        self.task()
        discovery.sync(self.context)
        import flowforge_pool_migration as migration

        migration.apply_import(self.context, actor="test")
        row = pr.read_tasks_jsonl(self.context.tasks_file)[0]
        policy = row["platform_policy"]
        app = ui.TasksUI(self.context)
        async with app.run_test():
            app.screen._save_edit_result(
                {"id": row["id"], "agents": {"s0": "review"}, "run_steps": ["s0"]}
            )
        updated = pr.read_tasks_jsonl(self.context.tasks_file)[0]
        self.assertEqual(updated["platform_policy"], policy)

        fresh_workspace = self.base / "fresh-workspace"
        fresh_workspace.mkdir()
        fresh_inbox = self.base / "fresh-inbox"
        fresh_inbox.mkdir()
        self.register("two", fresh_workspace, fresh_inbox)
        fresh_context = config.resolve_context("two")
        fresh_task = fresh_inbox / "a" / "task.md"
        fresh_task.parent.mkdir(parents=True, exist_ok=True)
        fresh_task.write_text("# Fresh task")
        discovery.sync(fresh_context)
        fresh_row = pr.read_tasks_jsonl(fresh_context.tasks_file)[0]
        with mock.patch.object(
            migration,
            "_publish_fence",
            side_effect=self.crash_after_fence(),
        ):
            with self.assertRaisesRegex(RuntimeError, "crash after durable intent"):
                migration.apply_import(fresh_context, actor="tester")
        fenced = fresh_context.tasks_file.read_bytes()
        app = ui.TasksUI(fresh_context)
        async with app.run_test():
            with self.assertRaises(storage.QueueFenceError):
                app.screen._save_edit_result({"id": fresh_row["id"], "agents": {"s0": "review"}})
        self.assertEqual(fresh_context.tasks_file.read_bytes(), fenced)

    def crash_after_fence(self):
        import flowforge_pool_migration as migration

        original = migration._publish_fence

        def crashing(context, manifest):
            original(context, manifest)
            raise RuntimeError("crash after durable intent")

        return crashing

    async def test_codex_agent_picker_does_not_assign_opencode_agent(self):
        self.task()
        discovery.sync(self.context)
        task = pr.read_tasks_jsonl(self.context.tasks_file)[0]
        app = ui.TasksUI(self.context)
        async with app.run_test() as pilot:
            results = []
            screen = ui.EditTaskScreen(task, self.mixed_workflow_context())
            app.push_screen(screen, results.append)
            await pilot.pause()
            self.assertEqual(screen.query_one("#agents", Input).value, "review")
            screen._save()
            await pilot.pause()
            self.assertEqual(results[0]["agents"], {"s0": "review"})

    async def test_task_details_escape_runner_metadata(self):
        self.task()
        discovery.sync(self.context)
        task = pr.read_tasks_jsonl(self.context.tasks_file)[0]
        app = ui.TasksUI(self.context)
        async with app.run_test():
            screen = app.screen
            screen.context = self.mixed_workflow_context()
            details = screen.query_one("#details", Static)
            with mock.patch.object(details, "update") as update:
                screen._render_details(task)
            markup = update.call_args.args[0]
            self.assertIn(r"\[bold]Codex fixture\[/bold]", markup)
            self.assertIn(r"\[red]fixture/model\[/red]", markup)
            self.assertIn("observed unknown", markup)

    async def test_codex_workflow_edit_preserves_fields(self):
        context = self.mixed_workflow_context()
        original = context.steps()
        app = ui.TasksUI(self.context)
        async with app.run_test() as pilot:
            results = []
            screen = ui.EditStepsConfigScreen(context)
            app.push_screen(screen, results.append)
            await pilot.pause()
            editor = screen.query_one("#steps_editor", TextArea)
            rebound = [dict(step) for step in original]
            rebound[1]["role"] = "implementer"
            editor.text = json.dumps({"steps": rebound})
            screen._save()
            await pilot.pause()
            self.assertEqual(results, [])
            self.assertIs(app.screen, screen)
            original[1]["label"] = "New label"
            editor.text = json.dumps({"steps": original})
            screen._save()
            await pilot.pause()
            self.assertEqual(results[0], original)

    async def test_back_is_blocked_until_run_finalizes(self):
        self.task()
        discovery.sync(self.context)
        started = threading.Event()
        late = threading.Event()
        release = threading.Event()
        self.addCleanup(release.set)
        context = self.context

        class FakeLease:
            closed = 0

            def recover(self):
                pass

            def run_task(self, task_id, callback, control):
                started.set()
                while not control.stop_requested:
                    release.wait(0.01)
                callback({"kind": "session", "session_id": "late-original-project"})
                late.set()
                release.wait(5)
                return pr.RunResult(False, task_id, None, None, "Stopped")

            def close(self):
                self.closed += 1

        lease = FakeLease()
        app = ui.TasksUI(context)
        with mock.patch.object(ui.Execution, "open", return_value=lease):
            async with app.run_test() as pilot:
                tasks = app.screen
                self.assertIsInstance(tasks, ui.ProjectTasksScreen)
                tasks._start_task_run("task-ca978112ca1bbdcafac2")
                await pilot.pause(0.05)
                self.assertTrue(started.is_set())
                await pilot.press("escape")
                self.assertIs(app.screen, tasks)
                self.assertIs(tasks.context, context)
                self.assertIn("active", tasks.status_text.lower())
                self.assertTrue(tasks.navigation_block_reason())
                await pilot.press("q")
                for _ in range(50):
                    await pilot.pause(0.02)
                    if late.is_set():
                        break
                self.assertTrue(tasks.runner_active)
                self.assertEqual(tasks.current_session, "late-original-project")
                self.assertEqual(lease.closed, 0)
                self.assertIs(tasks.context, context)
                release.set()
                for _ in range(50):
                    await pilot.pause(0.02)
                    if not tasks.runner_active:
                        break
                self.assertFalse(tasks.runner_active)
                self.assertEqual(lease.closed, 1)

    async def test_quit_waits_for_attempt_finalization(self):
        from flowforge_storage import busy

        self.task()
        discovery.sync(self.context)
        task_id = pr.read_tasks_jsonl(self.context.tasks_file)[0]["id"]
        (self.workspace / "pause").touch()
        app = ui.TasksUI(self.context)
        async with app.run_test() as pilot:
            tasks = app.screen
            tasks._start_task_run(task_id)
            for _ in range(50):
                await pilot.pause(0.05)
                if tasks.current_session == "ses-live":
                    break
            self.assertEqual(tasks.current_session, "ses-live")
            await pilot.press("q")
            for _ in range(50):
                await pilot.pause(0.05)
                if not tasks.runner_active:
                    break
            self.assertFalse(tasks.runner_active)
        row = pr.read_tasks_jsonl(self.context.tasks_file)[0]
        self.assertEqual(row["status"], "failed")
        self.assertEqual(len(row["history"]), 1)
        self.assertFalse(row["history"][0]["ok"])
        self.assertFalse(busy(self.context))

    async def test_any_catalog_agent_can_override_a_step_without_allowlist_edit(self):
        self.task()
        discovery.sync(self.context)
        task = pr.read_tasks_jsonl(self.context.tasks_file)[0]
        task["agents"] = {"concept": "custom"}
        app = ui.TasksUI(self.context)
        async with app.run_test() as pilot:
            results = []
            screen = ui.EditTaskScreen(task, self.context)
            app.push_screen(screen, results.append)
            await pilot.pause()
            self.assertTrue(screen.query_one("#agents", Input).value.startswith("custom"))
            self.assertIn("custom", screen._catalog_hint())
            screen.query_one("#agents", Input).value = "custom, repair, review"
            screen._save()
            await pilot.pause()
            self.assertEqual(
                results[0]["agents"],
                {"concept": "custom", "grounded": "repair", "execution": "review"},
            )
        self.assertEqual(self.context.steps(), pr.read_step_configs(ROOT / "steps.json"))

    async def test_task_workflow_can_have_arbitrary_step_count_and_repeat_agent(self):
        self.task()
        discovery.sync(self.context)
        task = pr.read_tasks_jsonl(self.context.tasks_file)[0]
        self.workflow("five", 5, "custom")
        app = ui.TasksUI(self.context)
        async with app.run_test() as pilot:
            results = []
            screen = ui.EditTaskScreen(task, self.context)
            app.push_screen(screen, results.append)
            await pilot.pause()
            screen.query_one("#workflow", Input).value = "five"
            await pilot.pause()
            self.assertEqual(len(screen.step_configs), 5)
            self.assertEqual(screen.query_one("#agents", Input).value, ", ".join(["custom"] * 5))
            screen._save()
            await pilot.pause()
            self.assertEqual(results[0]["workflow"], "five")
            self.assertEqual(list(results[0]["agents"].values()), ["custom"] * 5)

    async def test_tui_execution_uses_selected_context_and_shared_locks(self):
        self.task()
        discovery.sync(self.context)
        task_id = pr.read_tasks_jsonl(self.context.tasks_file)[0]["id"]
        app = ui.TasksUI(self.context)
        async with app.run_test() as pilot:
            tasks = app.screen
            tasks._start_task_run(task_id)
            for _ in range(50):
                await pilot.pause(0.05)
                if not tasks.runner_active:
                    break
            self.assertFalse(tasks.runner_active)
            row = pr.read_tasks_jsonl(self.context.tasks_file)[0]
            self.assertEqual(row["status"], "done")
            self.assertEqual(len(row["history"]), 1)
            self.assertTrue(row["history"][0]["ok"])
            self.assertEqual(row["history"][0]["attempt_id"], row["attempt_id"])
            self.assertIsNone(tasks.run_lock)


@unittest.skipIf(Input is None, "Textual is optional; run with the UI virtual environment")
class ProjectNavigationUITests(ProjectCase, unittest.IsolatedAsyncioTestCase):
    async def loaded(self, pilot):
        for _ in range(100):
            await pilot.pause(0.02)
            if isinstance(pilot.app.screen, navigation_ui.ProjectsScreen):
                if not pilot.app.screen.loading:
                    return pilot.app.screen
        self.fail("Projects did not finish loading")

    def two_projects(self):
        self.task()
        discovery.sync(self.context)
        rows = pr.read_tasks_jsonl(self.context.tasks_file)
        rows[0]["title"] = "A original task"
        rows[0]["last_run_log"] = "A-original.log"
        pr.write_tasks_jsonl(self.context.tasks_file, rows)
        second = self.base / "Второй [red] project with a very long name"
        second.mkdir()
        queue = self.base / "second.jsonl"
        b_rows = [{**rows[0], "title": "B other task", "last_run_log": "B-other.log"}]
        pr.write_tasks_jsonl(queue, b_rows)
        self.register("two", second, tasks_file=queue)
        return config.resolve_context("two")

    async def test_keyboard_round_trip_keeps_task_log_filter_and_selection_scoped(self):
        other = self.two_projects()
        before = {p: p.read_bytes() for p in (self.context.tasks_file, other.tasks_file)}
        app = ui.TasksUI(menu=True)
        with mock.patch.object(ui.Execution, "open", side_effect=AssertionError("navigation ran")):
            async with app.run_test(size=(80, 24)) as pilot:
                projects = await self.loaded(pilot)
                self.assertIs(app.screen, projects)
                await pilot.press("enter")
                await pilot.pause()
                a = app.screen
                self.assertIsInstance(a, ui.ProjectTasksScreen)
                self.assertEqual(a.context.workspace, self.workspace)
                self.assertIn("A-original.log", str(a.query_one("#details", Static).render()))
                a._handle_runner_event_ui({"kind": "line", "text": "A-only event"})
                await pilot.press("f")
                self.assertEqual(a.filter_index, 1)
                await pilot.press("escape", "down", "enter")
                await pilot.pause()
                b = app.screen
                self.assertIsInstance(b, ui.ProjectTasksScreen)
                self.assertEqual(b.context.workspace, other.workspace)
                self.assertIn("B-other.log", str(b.query_one("#details", Static).render()))
                self.assertEqual(b.current_session, "-")
                self.assertEqual(b.query_one("#events_feed", RichLog).lines, [])
                await pilot.press("escape")
                self.assertIs(app.screen, projects)
                self.assertEqual(projects.query_one(DataTable).cursor_row, 1)
                await pilot.press("up", "enter")
                await pilot.pause()
                self.assertIs(app.screen, a)
                self.assertEqual(a.filter_index, 1)
                self.assertEqual(a.selected_index, 0)
                self.assertTrue(a.query_one("#events_feed", RichLog).lines)
                await pilot.press("escape", "escape")
                self.assertIs(app.screen, projects)
        self.assertEqual({p: p.read_bytes() for p in before}, before)

    async def section_loaded(self, pilot):
        for _ in range(100):
            await pilot.pause(0.02)
            screen = pilot.app.screen
            if isinstance(screen, navigation_ui.SectionScreen) and not screen.loading:
                return screen
        self.fail("Section did not finish loading")

    async def test_log_keyboard_latest_and_exact_older_attempt_are_distinct(self):
        other = self.two_projects()
        migration.apply_import(other, actor="tester")
        rows = pr.read_tasks_jsonl(other.tasks_file)
        row = rows[0]
        task_id = row["id"]
        binding = read_valid_identity(other)
        other.runs_dir.mkdir(parents=True, exist_ok=True)
        history = []
        for digit, marker in (("a", "older only"), ("b", "latest only")):
            entry = cancelled_attempt(other, binding, self.state, task_id)
            entry.pop("run_snapshot")
            entry.pop("dispatch_proven_absent")
            entry["phase"] = "prepared"
            entry.pop("outcome")
            entry["steps"] = [
                {
                    "step_id": "build",
                    "phase": "prepared",
                    "outputs": [],
                    "permission_refs": [],
                    "observations": [],
                    "last_sequence": 0,
                    "snapshot": {
                        "role": "builder",
                        "runner": "opencode",
                        "native_binding": "build",
                        "digest": "fixture",
                        "model": None,
                        "instructions_digest": None,
                        "config_digest": None,
                        "resolved_from": {},
                    },
                }
            ]
            attempt = f"20261218_142001_{digit * 32}_{task_id}"
            entry["attempt_id"] = entry["ref"]["attempt_id"] = attempt
            path = other.runs_dir / f"{attempt}.log"
            entry["log_path"] = str(path)
            path.write_text(f"Task {task_id}, attempt {attempt}\n{marker}\n")
            history.append(entry)
        row.update(history=history, attempt_id=attempt, last_run_log=str(path))
        storage.write_tasks_jsonl(other.tasks_file, rows)
        before = other.tasks_file.read_bytes()
        app = ui.TasksUI(menu=True)

        async def open_and_assert(pilot, key, expected, unexpected):
            await pilot.press(key)
            panel = app.screen
            self.assertIsInstance(panel, navigation_ui.SectionDetails)
            for _ in range(100):
                if expected in panel.details:
                    break
                await pilot.pause(0.01)
            self.assertIn(expected, panel.details)
            self.assertNotIn(unexpected, panel.details)
            await pilot.press("escape")

        with mock.patch.object(ui.Execution, "open", side_effect=AssertionError("dispatched")):
            async with app.run_test(size=(80, 24)) as pilot:
                await self.loaded(pilot)
                await pilot.press("down", "enter", "l")
                taskview = app.screen
                self.assertTrue(taskview.has_class("show-logs"))
                await open_and_assert(pilot, "a", "latest only", "older only")
                self.assertIs(app.focused, taskview.query_one(RichLog))
                await pilot.press("escape", "h")
                history_view = await self.section_loaded(pilot)
                await pilot.press("down")
                await open_and_assert(pilot, "l", "older only", "latest only")
                self.assertIs(app.screen, history_view)
                self.assertEqual(history_view.query_one(DataTable).cursor_row, 1)
        self.assertEqual(before, other.tasks_file.read_bytes())

    async def test_history_enter_opens_selected_attempt_and_esc_retraces_project(self):
        other = self.two_projects()
        migration.apply_import(other, actor="tester")
        rows = pr.read_tasks_jsonl(other.tasks_file)
        task_id = rows[0]["id"]
        binding = read_valid_identity(other)
        old, latest = (cancelled_attempt(other, binding, self.state, task_id) for _ in range(2))
        rows[0]["history"] = [old, latest]
        storage.write_tasks_jsonl(other.tasks_file, rows)
        before = other.tasks_file.read_bytes()
        app = ui.TasksUI(menu=True)
        with mock.patch.object(ui.Execution, "open", side_effect=AssertionError("dispatched")):
            async with app.run_test(size=(80, 24)) as pilot:
                projects = await self.loaded(pilot)
                await pilot.press("down", "enter", "h")
                history = await self.section_loaded(pilot)
                self.assertEqual(len(history.snapshot.items), 2)
                await pilot.press("down", "enter")
                panel = app.screen
                self.assertIsInstance(panel, navigation_ui.SectionDetails)
                for _ in range(100):
                    if old["attempt_id"] in panel.details:
                        break
                    await pilot.pause(0.02)
                self.assertIn(old["attempt_id"], panel.details)
                self.assertIn("Project: two", panel.details)
                self.assertNotIn(latest["attempt_id"], panel.details)
                self.assertIn("No verified result", panel.details)
                await pilot.press("escape")
                self.assertIs(app.screen, history)
                self.assertEqual(history.query_one(DataTable).cursor_row, 1)
                await pilot.press("escape")
                self.assertEqual(app.screen._selected_task()["id"], task_id)
                self.assertEqual(app.screen.context.workspace, other.workspace)
                await pilot.press("escape")
                self.assertIs(app.screen, projects)
                self.assertEqual(projects.query_one(DataTable).cursor_row, 1)
        self.assertEqual(before, other.tasks_file.read_bytes())

    async def test_dismissed_result_read_is_single_flight_and_late_delivery_is_ignored(self):
        other = self.two_projects()
        migration.apply_import(other, actor="tester")
        rows = pr.read_tasks_jsonl(other.tasks_file)
        binding = read_valid_identity(other)
        rows[0]["history"] = [cancelled_attempt(other, binding, self.state, rows[0]["id"])]
        storage.write_tasks_jsonl(other.tasks_file, rows)
        release = threading.Event()
        started = threading.Event()

        def slow_read(*args):
            started.set()
            release.wait(5)
            return "sensitive old value"

        app = ui.TasksUI(menu=True)
        with mock.patch.object(ui, "load_run_details", side_effect=slow_read) as reader:
            try:
                async with app.run_test(size=(80, 24)) as pilot:
                    await self.loaded(pilot)
                    await pilot.press("down", "enter", "h")
                    history = await self.section_loaded(pilot)
                    with mock.patch.object(navigation_ui, "SECTION_READ_TIMEOUT", 0.03):
                        await pilot.press("enter")
                        panel = app.screen
                        for _ in range(100):
                            if "timed out" in panel.details:
                                break
                            await pilot.pause(0.01)
                        self.assertTrue(started.is_set())
                        self.assertIn("timed out", panel.details)
                        await pilot.press("escape", "enter")
                        self.assertIs(app.screen, history)
                        self.assertTrue(history.read_pending)
                        reader.assert_called_once()
                        release.set()
                        for _ in range(100):
                            if not history.read_pending:
                                break
                            await pilot.pause(0.01)
                        self.assertFalse(history.read_pending)
                        self.assertIn("timed out", panel.details)
                        self.assertIs(app.screen, history)
            finally:
                release.set()

    async def test_keyboard_project_views_are_scoped_and_preserve_task_selection(self):
        other = self.two_projects()
        row = pr.read_tasks_jsonl(other.tasks_file)[0]
        before = {p: p.read_bytes() for p in (self.context.tasks_file, other.tasks_file)}
        app = ui.TasksUI(menu=True)
        load = ui.load_project_section
        with mock.patch.object(ui, "load_project_section", wraps=load) as loader:
            with mock.patch.object(
                ui.Execution, "open", side_effect=AssertionError("navigation ran")
            ):
                async with app.run_test(size=(80, 24)) as pilot:
                    projects = await self.loaded(pilot)
                    self.assertFalse(projects.query_one("#projects_attention", Static).display)
                    await pilot.press("down", "enter")
                    await pilot.pause(0.1)
                    tasks = app.screen
                    self.assertEqual(tasks.context.workspace, other.workspace)
                    await pilot.press("h")
                    runs = await self.section_loaded(pilot)
                    self.assertIn("No native attempts for this task", runs.snapshot.message)
                    loader.assert_called_once_with("Runs", tasks.context, row["id"])
                    await pilot.press("escape", "i")
                    settings = await self.section_loaded(pilot)
                    self.assertEqual(settings.snapshot.items[0].project, "two")
                    self.assertIn(str(other.tasks_file), settings.snapshot.items[0].details)
                    self.assertNotIn(
                        str(self.context.tasks_file), settings.snapshot.items[0].details
                    )
                    await pilot.resize_terminal(48, 12)
                    self.assertIn(
                        "Resize", str(settings.query_one("#section_heading", Static).render())
                    )
                    await pilot.press("enter")
                    self.assertIsInstance(app.screen, navigation_ui.SectionDetails)
                    await pilot.press("escape", "escape")
                    self.assertIs(app.screen, tasks)
                    self.assertEqual(tasks._selected_task()["id"], row["id"])
                    await pilot.press("escape")
                    self.assertIs(app.screen, projects)
                    self.assertEqual(projects.query_one(DataTable).cursor_row, 1)
        self.assertEqual({p: p.read_bytes() for p in before}, before)

    async def test_home_attention_opens_only_its_compact_snapshot(self):
        self.two_projects()
        row = sections.Item(
            ("one", None, "task", "attempt"), "one", "task", "active", "Recorded phase: active"
        )
        summary = sections.Section((row,), "Not live")
        app = ui.TasksUI(menu=True)
        with (
            mock.patch.object(navigation_ui, "load_attention", return_value=summary),
            mock.patch.object(ui, "load_attention", return_value=summary),
        ):
            async with app.run_test(size=(80, 24)) as pilot:
                projects = await self.loaded(pilot)
                await pilot.pause(0.1)
                badge = projects.query_one("#projects_attention", Static)
                self.assertIn("1 active records", str(badge.render()))
                await pilot.press("down", "a")
                attention = await self.section_loaded(pilot)
                self.assertEqual(attention.snapshot.items, (row,))
                await pilot.press("enter")
                self.assertIsInstance(app.screen, navigation_ui.SectionDetails)
                await pilot.press("escape", "escape")
                self.assertIs(app.screen, projects)
                self.assertEqual(projects.query_one(DataTable).cursor_row, 1)

    async def test_section_applies_first_read_while_help_covers_it(self):
        self.two_projects()
        begin, release = threading.Event(), threading.Event()
        load = ui.load_project_section

        def delayed(*args):
            begin.set()
            release.wait(5)
            return load(*args)

        app = ui.TasksUI(self.context)
        async with app.run_test(size=(80, 24)) as pilot:
            with mock.patch.object(ui, "load_project_section", side_effect=delayed) as loader:
                try:
                    await pilot.press("i", "?")
                    section = next(iter(app.sections.values()))
                    self.assertTrue(begin.is_set())
                    self.assertIsInstance(app.screen, navigation_ui.NavigationHelp)
                    release.set()
                    for _ in range(100):
                        if not section.loading:
                            break
                        await pilot.pause(0.02)
                    self.assertFalse(section.loading)
                    await pilot.press("escape")
                    self.assertEqual(len(section.snapshot.items), 2)
                    loader.assert_called_once_with("Integrations", self.context, None)
                finally:
                    release.set()

    async def test_section_timeout_shows_error_without_duplicate_reads_then_allows_retry(self):
        self.two_projects()
        begin, release = threading.Event(), threading.Event()
        load = ui.load_project_section

        def delayed(*args):
            begin.set()
            release.wait(5)
            return load(*args)

        app = ui.TasksUI(self.context)
        async with app.run_test(size=(80, 24)) as pilot:
            with (
                mock.patch.object(navigation_ui, "SECTION_READ_TIMEOUT", 0.1),
                mock.patch.object(ui, "load_project_section", side_effect=delayed) as loader,
            ):
                try:
                    await pilot.press("h")
                    runs = await self.section_loaded(pilot)
                    self.assertTrue(begin.is_set())
                    status = runs.query_one("#section_status", Static)
                    self.assertIn("timed out", str(status.render()))
                    await pilot.press("u", "u")
                    self.assertIn("still pending", str(status.render()))
                    self.assertEqual(loader.call_count, 1)
                    release.set()
                    for _ in range(100):
                        if not runs._read_pending:
                            break
                        await pilot.pause(0.02)
                    self.assertFalse(runs._read_pending)
                    self.assertEqual(runs.snapshot.items, ())
                finally:
                    release.set()
            self.context.tasks_file.unlink()
            await pilot.press("u")
            await self.section_loaded(pilot)
            self.assertIn("queue is missing", runs.snapshot.message)

    async def test_scoped_run_view_reports_permission_denied_without_leaking_path(self):
        self.two_projects()
        async with ui.TasksUI(self.context).run_test(size=(80, 24)) as pilot:
            table = pilot.app.screen
            with mock.patch.object(
                sections, "read_tasks_jsonl", side_effect=PermissionError("private-path")
            ):
                await pilot.press("h")
                runs = await self.section_loaded(pilot)
                self.assertIn("Read access denied", runs.snapshot.message)
                self.assertNotIn("private-path", runs.snapshot.message)
                await pilot.press("escape")
                self.assertIs(pilot.app.screen, table)

    async def test_errors_empty_help_small_terminal_and_unavailable_sections(self):
        (self.root / "projects" / "one.json").write_text("bad config")
        app = ui.TasksUI(menu=True)
        async with app.run_test(size=(60, 18)) as pilot:
            projects = await self.loaded(pilot)
            self.assertEqual(projects.query_one(DataTable).row_count, 1)
            await pilot.press("enter")
            await pilot.pause()
            self.assertIs(app.screen, projects)
            self.assertTrue(projects.listing.projects[0].error)
            await pilot.press("?")
            self.assertIsInstance(app.screen, navigation_ui.NavigationHelp)
            await pilot.press("escape")
            self.assertIs(app.screen, projects)
            (self.root / "projects" / "one.json").unlink()
            await pilot.press("u")
            projects = await self.loaded(pilot)
            self.assertEqual(projects.query_one(DataTable).row_count, 0)
            self.assertFalse(projects.query_one(DataTable).display)
            self.assertTrue(projects.query_one("#projects-welcome").display)
            await pilot.resize_terminal(80, 24)
            self.assertGreater(projects.query_one("#projects-add-first").region.height, 0)

    async def test_open_revalidates_removed_project(self):
        self.two_projects()
        app = ui.TasksUI(menu=True)
        async with app.run_test() as pilot:
            projects = await self.loaded(pilot)
            self.context.config_file.unlink()
            await pilot.press("enter")
            await pilot.pause(0.1)
            self.assertIs(app.screen, projects)
            self.assertIn(
                "configuration",
                str(projects.query_one("#projects_status", Static).render()).lower(),
            )
            await pilot.press("down", "enter")
            await pilot.pause(0.1)
            self.assertIsInstance(app.screen, ui.ProjectTasksScreen)
            self.assertEqual(app.screen.context.project_id, "two")

    async def test_loading_retry_and_stale_refresh_results(self):
        import flowforge_navigation as nav

        started = threading.Event()
        release = threading.Event()
        self.addCleanup(release.set)
        latest = nav.ProjectListing((), "latest registry failure")
        calls = 0

        def delayed():
            nonlocal calls
            calls += 1
            if calls == 1:
                started.set()
                release.wait(5)
                return nav.ProjectListing(())
            return latest

        app = ui.TasksUI(menu=True)
        with mock.patch.object(navigation_ui, "load_project_overview", side_effect=delayed):
            async with app.run_test() as pilot:
                await pilot.pause(0.05)
                projects = app.screen
                self.assertTrue(started.is_set())
                self.assertTrue(projects.loading)
                await pilot.press("u")
                projects = await self.loaded(pilot)
                self.assertIn(
                    "latest", str(projects.query_one("#projects_status", Static).render())
                )
                release.set()
                await pilot.pause(0.1)
                self.assertEqual(projects.listing, latest)

    async def test_navigation_guard_covers_direct_routes_and_input_keeps_printable_keys(self):
        other = self.two_projects()
        app = ui.TasksUI(self.context)
        async with app.run_test() as pilot:
            tasks = app.screen
            tasks.runner_active = True
            app.open_projects()
            app.open_project(other)
            app.navigate_back()
            self.assertIs(app.screen, tasks)
            self.assertIs(tasks.context, self.context)
            tasks.runner_active = False
            task = tasks.tasks[0]
            modal = ui.EditTaskScreen(task, self.context)
            app.push_screen(modal)
            await pilot.pause()
            field = modal.query_one("#agents", Input)
            field.focus()
            old = field.value
            await pilot.press("q", "question_mark")
            self.assertIn("q", field.value)
            self.assertNotEqual(field.value, old)
            self.assertIs(app.screen, modal)

    async def test_task_selection_scroll_and_external_refresh_keep_stable_id(self):
        self.two_projects()
        rows = pr.read_tasks_jsonl(self.context.tasks_file)
        rows = [
            {**rows[0], "id": f"item-{i}", "source_key": f"item-{i}", "last_run_log": f"log-{i}"}
            for i in range(40)
        ]
        pr.write_tasks_jsonl(self.context.tasks_file, rows)
        app = ui.TasksUI(self.context)
        async with app.run_test(size=(60, 18)) as pilot:
            tasks = app.screen
            table = tasks.query_one(DataTable)
            await pilot.press(*(["down"] * 25))
            self.assertEqual(tasks.selected_index, 25)
            self.assertIn("log-25", str(tasks.query_one("#details", Static).render()))
            scroll = table.scroll_y
            self.assertGreater(scroll, 0)
            await pilot.press("escape")
            projects = await self.loaded(pilot)
            await pilot.press("enter")
            await pilot.pause()
            self.assertIs(app.screen, tasks)
            self.assertEqual(table.cursor_row, 25)
            self.assertEqual(table.scroll_y, scroll)
            pr.write_tasks_jsonl(self.context.tasks_file, list(reversed(rows)))
            await pilot.press("u")
            self.assertEqual(tasks._selected_task()["id"], "item-25")
            self.assertIn("log-25", str(tasks.query_one("#details", Static).render()))
            self.assertGreater(tasks.query_one("#status", Static).region.height, 0)
            self.assertGreater(tasks.query_one(DataTable).region.height, 0)
            self.assertGreaterEqual(tasks.query_one(DataTable).content_region.height, 2)
            rendered = "\n".join(strip.text for strip in tasks._compositor.render_strips())
            self.assertIn("item-25", rendered)
            self.assertTrue(projects.is_mounted)

    async def test_selected_project_run_updates_only_its_native_queue(self):
        other = self.two_projects()
        app = ui.TasksUI(menu=True)
        async with app.run_test() as pilot:
            await self.loaded(pilot)
            await pilot.press("down", "enter")
            await pilot.pause(0.1)
            tasks = app.screen
            self.assertIsInstance(tasks, ui.ProjectTasksScreen)
            await pilot.press("r")
            for _ in range(100):
                await pilot.pause(0.02)
                if not tasks.runner_active:
                    break
            self.assertFalse(tasks.runner_active)
            self.assertEqual(pr.read_tasks_jsonl(other.tasks_file)[0]["status"], "done")
            self.assertEqual(pr.read_tasks_jsonl(self.context.tasks_file)[0]["status"], "todo")
            self.assertTrue((other.workspace / "calls.jsonl").exists())
            self.assertFalse((self.workspace / "calls.jsonl").exists())

    async def test_config_change_invalidates_cached_screen(self):
        other = self.two_projects()
        app = ui.TasksUI(menu=True)
        async with app.run_test() as pilot:
            await self.loaded(pilot)
            await pilot.press("enter")
            await pilot.pause(0.1)
            old = app.screen
            await pilot.press("escape")
            raw = json.loads(self.context.config_file.read_text())
            raw["heartbeat"] = 5
            self.context.config_file.write_text(json.dumps(raw))
            await pilot.press("enter")
            await pilot.pause(0.1)
            self.assertIsNot(app.screen, old)
            self.assertEqual(app.screen.context.heartbeat, 5)
            self.assertEqual(app.screen.context.workspace, self.workspace)
            self.assertNotEqual(app.screen.context.workspace, other.workspace)
            self.assertFalse(old.is_attached)

    async def test_unreadable_queue_after_open_is_error_and_back_still_works(self):
        self.two_projects()
        app = ui.TasksUI(self.context)
        async with app.run_test() as pilot:
            tasks = app.screen
            self.context.tasks_file.write_text("malformed queue")
            await pilot.press("u")
            self.assertIn("Queue error", tasks.status_text)
            self.assertEqual(tasks.visible_tasks, [])
            self.context.tasks_file.unlink()
            await pilot.press("u")
            self.assertIn("Queue error", tasks.status_text)
            await pilot.press("escape")
            await self.loaded(pilot)
            self.assertIsInstance(app.screen, navigation_ui.ProjectsScreen)

    async def test_leaving_during_open_discards_late_response(self):
        self.two_projects()
        started = threading.Event()
        release = threading.Event()
        self.addCleanup(release.set)

        def delayed(context):
            started.set()
            release.wait(5)
            return 1, None

        app = ui.TasksUI(menu=True)
        async with app.run_test() as pilot:
            await self.loaded(pilot)
            with mock.patch.object(navigation_ui, "inspect_project", side_effect=delayed):
                await pilot.press("enter")
                await pilot.pause(0.05)
                self.assertTrue(started.is_set())
                await pilot.press("escape")
                self.assertIs(app.screen, app.projects_screen)
                release.set()
                await pilot.pause(0.1)
                self.assertIs(app.screen, app.projects_screen)

    async def test_same_turn_late_open_cannot_reverse_back(self):
        self.two_projects()
        app = ui.TasksUI(menu=True)
        async with app.run_test() as pilot:
            projects = await self.loaded(pilot)
            projects._opening = projects.loading = True
            generation = projects._generation
            app.navigate_back()
            projects._open_checked(generation, self.context, None)
            self.assertIs(app.screen, app.projects_screen)

    async def test_unknown_home_during_recheck_keeps_projects_available(self):
        self.two_projects()
        app = ui.TasksUI(menu=True)
        async with app.run_test() as pilot:
            projects = await self.loaded(pilot)
            raw = json.loads(self.context.config_file.read_text())
            raw["workspace"] = "~flowforge-test-account-does-not-exist/repo"
            self.context.config_file.write_text(json.dumps(raw))
            await pilot.press("enter")
            await pilot.pause(0.1)
            self.assertIs(app.screen, projects)
            self.assertIn(
                "home", str(projects.query_one("#projects_status", Static).render()).lower()
            )

    async def test_unreadable_catalog_does_not_close_task_screen(self):
        self.two_projects()
        app = ui.TasksUI(self.context)
        with mock.patch("flowforge_agents.catalog", side_effect=PermissionError("agent denied")):
            async with app.run_test() as pilot:
                tasks = app.screen
                self.assertIn("agent denied", tasks.status_text)
                await pilot.press("escape")
                await self.loaded(pilot)
                self.assertIsInstance(app.screen, navigation_ui.ProjectsScreen)

    async def test_duplicate_ids_disable_actions_and_cannot_save_stale_editor(self):
        self.two_projects()
        app = ui.TasksUI(self.context)
        async with app.run_test() as pilot:
            tasks = app.screen
            row = tasks.tasks[0]
            duplicate = [{**row, "title": "first"}, {**row, "title": "second"}]
            pr.write_tasks_jsonl(self.context.tasks_file, duplicate)
            with self.assertRaisesRegex(ValueError, "duplicate"):
                tasks._save_edit_result({"id": row["id"], "agents": {"concept": "custom"}})
            self.assertEqual(pr.read_tasks_jsonl(self.context.tasks_file), duplicate)
            await pilot.press("u", "e", "r")
            self.assertIs(app.screen, tasks)
            self.assertEqual(tasks.visible_tasks, [])
            self.assertFalse(tasks.runner_active)

    async def test_changing_scope_retires_old_screen_and_direct_replacement_is_safe(self):
        self.two_projects()
        app = ui.TasksUI(self.context)
        async with app.run_test() as pilot:
            original = app.screen
            changed = replace(self.context, heartbeat=5)
            app.open_project(changed)
            await pilot.pause()
            self.assertIsNot(app.screen, original)
            self.assertFalse(original.is_attached)
            prior = app.screen
            app.open_project(replace(changed, runs_dir=self.base / "new-runs"))
            await pilot.pause()
            self.assertFalse(prior.is_attached)
            self.assertEqual(len(app.task_screens), 1)
            self.assertEqual(app.screen.context.runs_dir, self.base / "new-runs")

    async def test_direct_project_two_returns_to_its_registry_row(self):
        other = self.two_projects()
        app = ui.TasksUI(other)
        async with app.run_test() as pilot:
            await pilot.press("escape")
            projects = await self.loaded(pilot)
            self.assertEqual(projects.query_one(DataTable).cursor_row, 1)
            await pilot.press("enter")
            await pilot.pause(0.1)
            self.assertEqual(app.screen.context.project_id, "two")
