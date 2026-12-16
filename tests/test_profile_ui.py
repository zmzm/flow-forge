"""Keyboard-level checks for the manual workflow picker."""

import unittest
from unittest import mock

from tests import _bootstrap as _bootstrap

# isort: split

import flowforge_sync as discovery
from tests.support.projects import ProjectCase

try:
    from textual.widgets import Static
except ImportError:
    Static = None

if Static is not None:
    import flowforge_ui as ui


@unittest.skipIf(Static is None, "Textual is optional")
class ProfileUITests(ProjectCase, unittest.IsolatedAsyncioTestCase):
    async def test_preview_cancel_save_and_inherit_without_running(self):
        self.task()
        discovery.sync(self.context)
        app = ui.TasksUI(self.context)
        with mock.patch.object(ui.ProjectTasksScreen, "_start_task_run") as start:
            async with app.run_test(size=(100, 34)) as pilot:
                screen = app.screen
                original = self.context.tasks_file.read_bytes()
                await pilot.press("p", "down", "down")
                preview = str(app.screen.query_one("#profile_preview", Static).render())
                self.assertIn("quick-fix → review", preview)
                self.assertIn("model:", preview)
                await pilot.press("escape")
                self.assertIs(app.screen, screen)
                self.assertEqual(self.context.tasks_file.read_bytes(), original)
                await pilot.press("w", "down", "escape")
                self.assertEqual(screen.context, self.context)
                await pilot.press("w", "down", "down", "enter")
                self.assertIs(app.screen, screen)
                details = screen.query_one("#details", Static)
                self.assertIn("Effective: standard (project)", str(details.render()))
                await pilot.press("p", "down", "down", "down", "down", "enter")
                self.assertIn("Effective: full (task)", str(details.render()))
                self.assertIn("Project: standard", str(details.render()))
                await pilot.press("p", "home", "enter")
                self.assertIn("Effective: standard (project)", str(details.render()))
                self.assertIn("Override: inherit", str(details.render()))
                self.assertIn("offline_fixture", str(details.render()))
                await pilot.press("r")
                self.assertIn("offline pilot", screen.status_text)
                start.assert_not_called()

    async def test_busy_or_stale_selection_never_silently_overwrites(self):
        self.task()
        discovery.sync(self.context)
        app = ui.TasksUI(self.context)
        async with app.run_test() as pilot:
            screen = app.screen
            screen.runner_active = True
            await pilot.press("w", "p")
            self.assertIs(app.screen, screen)
            self.assertIn("Run active", screen.status_text)
            screen.runner_active = False
            await pilot.press("p", "down")
            with mock.patch.object(
                ui.profiles, "set_task_profile", side_effect=ValueError("changed")
            ) as save:
                await pilot.press("enter")
                save.assert_called_once_with(
                    self.context, screen.tasks[0]["id"], "legacy", expected_profile=None
                )
            self.assertIn("changed", str(app.screen.query_one("#profile_error", Static).render()))
            await pilot.press("escape")
            self.assertIs(app.screen, screen)
