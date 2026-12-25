"""Keyboard checks against disposable pool registrations and coordinator state."""

import os
import threading
import unittest
from dataclasses import replace
from unittest.mock import patch
from uuid import uuid4

from tests import _bootstrap as _bootstrap

# isort: split

import flowforge_config as config
import flowforge_dispatch as dispatch
from flowforge_sections import Section
from tests.support.projects import ProjectCase

try:
    from textual.widgets import DataTable, Static
except ImportError:
    HAVE_TEXTUAL = False
else:
    HAVE_TEXTUAL = True

    from flowforge_navigation_ui import ProjectPausePanel
    from flowforge_ui import TasksUI


@unittest.skipUnless(HAVE_TEXTUAL, "Textual is optional")
class ProjectPauseTests(ProjectCase, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        os.environ["HOME"] = str(self.base)
        os.environ["XDG_CONFIG_HOME"] = str(self.base / ".config")
        self.task()
        self.import_project("one")

    def import_project(self, project):
        self.invoke("sync", "--project", project)
        self.invoke("pool", "import", "--project", project, "--apply", "--actor", "fixture")

    async def ready(self, pilot):
        for _ in range(100):
            await pilot.pause(0.02)
            if not pilot.app.projects_screen.loading:
                return
        self.fail("Projects did not load")

    async def status(self, pilot, expected):
        for _ in range(100):
            await pilot.pause(0.02)
            panel = pilot.app.screen
            if isinstance(panel, ProjectPausePanel) and expected in panel.details:
                return
        self.fail(f"Expected {expected!r}, got {getattr(panel, 'details', panel)}")

    async def test_pause_resume_selected_registration_only(self):
        workspace = self.base / "other"
        workspace.mkdir()
        inbox = self.base / "other-inbox"
        inbox.mkdir()
        (inbox / "task.md").write_text("# Another task")
        self.register("two", workspace, inbox)
        self.import_project("two")
        self.invoke("coordinator", "init")
        queues = [self.context.tasks_file, config.resolve_context("two").tasks_file]
        before = [q.read_bytes() for q in queues]
        app = TasksUI(menu=True)
        async with app.run_test(size=(60, 18)) as pilot:
            await self.ready(pilot)
            projects = app.screen
            keys = str(projects.query_one("#projects_keys", Static).render())
            self.assertIn("p Pause", keys)
            self.assertLessEqual(len(keys), 58)
            await pilot.press("down", "p")
            await self.status(pilot, "y to pause")
            self.assertFalse(dispatch.is_paused("two"))
            await pilot.press("y", "y")
            await self.status(pilot, "Coordinator paused")
            self.assertTrue(dispatch.is_paused("two"))
            self.assertFalse(dispatch.is_paused("one"))
            await pilot.press("escape")
            self.assertIs(app.screen, projects)
            self.assertEqual(projects.query_one(DataTable).cursor_row, 1)
        async with TasksUI(menu=True).run_test(size=(60, 18)) as pilot:
            await self.ready(pilot)
            await pilot.press("slash", "t", "w", "o", "enter", "p")
            await self.status(pilot, "y to resume")
            await pilot.press("y")
            await self.status(pilot, "No work started")
            self.assertFalse(dispatch.is_paused("two"))
        self.assertEqual(before, [q.read_bytes() for q in queues])
        for path in (self.workspace, workspace):
            self.assertFalse((path / "calls.jsonl").exists())

    async def test_single_project_missing_state_is_unavailable_without_init(self):
        async with TasksUI(menu=True).run_test(size=(60, 18)) as pilot:
            await self.ready(pilot)
            await pilot.press("p")
            await self.status(pilot, "unavailable")
            await pilot.press("y", "escape")
            self.assertFalse((self.state / "coordinator-v1").exists())

    async def test_recheck_external_change_and_removed_registration(self):
        dispatch.initialize()
        with patch.object(dispatch, "set_paused", wraps=dispatch.set_paused) as save:
            async with TasksUI(menu=True).run_test() as pilot:
                await self.ready(pilot)
                await pilot.press("p")
                await self.status(pilot, "y to pause")
                dispatch.set_paused("one", True)
                await pilot.press("y")
                await self.status(pilot, "Coordinator paused")
                await pilot.press("escape", "p")
                await self.status(pilot, "y to resume")
                (self.root / "projects" / "one.json").unlink()
                await pilot.press("y")
                await self.status(pilot, "unconfirmed")
                save.assert_called_once_with("one", True)

    async def test_delayed_read_can_be_dismissed_without_writing(self):
        release = threading.Event()
        dispatch.initialize()
        read = dispatch.pause_snapshot

        def delayed(project):
            release.wait(5)
            return read(project)

        with patch.object(dispatch, "pause_snapshot", side_effect=delayed):
            async with TasksUI(menu=True).run_test() as pilot:
                await self.ready(pilot)
                projects = pilot.app.screen
                try:
                    await pilot.press("p", "y", "escape")
                    self.assertIs(pilot.app.screen, projects)
                finally:
                    release.set()
        self.assertFalse(dispatch.is_paused("one"))

    async def test_pending_save_survives_escape_and_blocks_duplicate_action(self):
        dispatch.initialize()
        release = threading.Event()
        save = dispatch.confirm_pause

        def delayed(snapshot):
            if release.wait(5):
                return save(snapshot)

        with patch.object(dispatch, "confirm_pause", side_effect=delayed) as calls:
            async with TasksUI(menu=True).run_test() as pilot:
                await self.ready(pilot)
                projects = pilot.app.screen
                try:
                    await pilot.press("p")
                    await self.status(pilot, "y to pause")
                    await pilot.press("y", "escape", "p")
                    self.assertIs(pilot.app.screen, projects)
                finally:
                    release.set()
                await pilot.app.workers.wait_for_complete()
                calls.assert_called_once()
                self.assertEqual(calls.call_args.args[0].registration, "one")
                self.assertTrue(dispatch.is_paused("one"))

    async def test_confirmation_rejects_replaced_pool_identity_at_same_paths(self):
        dispatch.initialize()
        view = dispatch.read_registration_views()[0]
        assert view.binding is not None
        async with TasksUI(menu=True).run_test() as pilot:
            await self.ready(pilot)
            for changed in (
                replace(view.binding, project_id=uuid4()),
                replace(view.binding, queue_id=uuid4()),
                replace(view.binding, workspace_id=uuid4()),
            ):
                with self.subTest(binding=changed):
                    await pilot.press("p")
                    await self.status(pilot, "y to pause")
                    replacement = replace(view, binding=changed)
                    with patch.object(
                        dispatch, "read_registration_views", return_value=(replacement,)
                    ):
                        await pilot.press("y")
                        await self.status(pilot, "unconfirmed")
                        self.assertFalse(dispatch.is_paused("one"))
                    self.assertFalse(dispatch.is_paused("one"))
                    await pilot.press("escape")

    async def test_attention_footer_renders_final_hints(self):
        self.register("two", self.base, tasks_file=self.base / "other.jsonl")
        with patch(
            "flowforge_navigation_ui.load_attention", return_value=Section((), "", incomplete=True)
        ):
            async with TasksUI(menu=True).run_test(size=(80, 24)) as pilot:
                await self.ready(pilot)
                await pilot.app.workers.wait_for_complete()
                screen = pilot.app.screen
                footer = screen.query_one("#projects_keys", Static)
                self.assertTrue(screen.query_one("#projects_attention").display)
                for size in ((80, 24), (60, 24), (60, 18)):
                    await pilot.resize_terminal(*size)
                    line = footer.render_line(0).text.rstrip()
                    self.assertIn("p Pause", line)
                    self.assertIn("? Help", line)
                    self.assertTrue(line.endswith("q Quit"), (size, line))
