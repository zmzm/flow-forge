"""Keyboard and layout checks for the compact Projects switcher."""

import unittest
from unittest import mock

from tests import _bootstrap as _bootstrap

# isort: split

from tests.support.projects import ProjectCase

try:
    from textual.widgets import DataTable, Input, Static
except ImportError:
    Input = None

if Input is not None:
    import flowforge_navigation_ui as navigation_ui
    import flowforge_sections as sections
    import flowforge_sync as discovery
    import flowforge_ui as ui


@unittest.skipIf(Input is None, "Textual is optional; run with the UI virtual environment")
class ProjectsSwitcherTests(ProjectCase, unittest.IsolatedAsyncioTestCase):
    async def loaded(self, pilot):
        for _ in range(100):
            await pilot.pause(0.02)
            screen = pilot.app.screen
            if isinstance(screen, navigation_ui.ProjectsScreen) and not screen.loading:
                return screen
        self.fail("Projects did not finish loading")

    def two_projects(self):
        self.task()
        discovery.sync(self.context)
        workspace = self.base / "second"
        workspace.mkdir()
        queue = workspace / "tasks.jsonl"
        queue.write_text("")
        self.register("qa", workspace, tasks_file=queue)

    async def test_filter_eats_shortcuts_and_escape_keeps_choice(self):
        self.two_projects()
        app = ui.TasksUI(menu=True)
        summary = sections.Section((), "", incomplete=True)
        with mock.patch.object(navigation_ui, "load_attention", return_value=summary):
            async with app.run_test(size=(60, 18)) as pilot:
                screen = await self.loaded(pilot)
                table = screen.query_one(DataTable)
                field = screen.query_one(Input)
                self.assertEqual(table.row_count, 2)
                await pilot.press("slash", "q", "a", "question_mark", "u")
                self.assertIs(app.screen, screen)
                self.assertIs(screen.focused, field)
                self.assertEqual(field.value, "qa?u")
                self.assertEqual(table.row_count, 0)
                self.assertIn(
                    "No projects match", str(screen.query_one("#projects_status").render())
                )
                await pilot.press("backspace", "backspace", "escape")
                self.assertIs(screen.focused, table)
                self.assertEqual(field.value, "qa")
                self.assertEqual(table.row_count, 1)
                self.assertEqual(
                    [str(cell) for cell in table.get_row("qa")[1:]], ["0", "+ Readable"]
                )
                self.assertIn("› qa", str(table.get_cell("qa", "project")))
                await pilot.press("enter")
                for _ in range(100):
                    if app.screen is not screen:
                        break
                    await pilot.pause(0.02)
                self.assertEqual(app.screen.context.project_id, "qa")
                await pilot.press("escape")
                screen = await self.loaded(pilot)
                self.assertEqual(screen.query_one(Input).value, "qa")
                self.assertEqual(screen.query_one(DataTable).row_count, 1)

    async def test_readability_and_attention_remain_honest_on_resize(self):
        self.two_projects()
        (self.root / "projects" / "broken.json").write_text("bad config")
        app = ui.TasksUI(menu=True)
        summary = sections.Section((), "", incomplete=True)
        with mock.patch.object(navigation_ui, "load_attention", return_value=summary):
            async with app.run_test(size=(60, 18)) as pilot:
                screen = await self.loaded(pilot)
                table = screen.query_one(DataTable)
                badge = screen.query_one("#projects_attention", Static)
                self.assertEqual(
                    [str(cell) for cell in table.get_row("broken")[1:]], ["unknown", "x Bad config"]
                )
                for width, height in ((60, 18), (110, 30)):
                    await pilot.resize_terminal(width, height)
                    await pilot.pause(0.02)
                    self.assertGreater(table.region.height, 1)
                    self.assertLessEqual(table.region.right, width)
                    self.assertTrue(badge.display)
                    self.assertLessEqual(badge.region.bottom, height)
                    self.assertIn("could not check", str(badge.render()))
                await pilot.press("d")
                self.assertIsInstance(app.screen, navigation_ui.SectionDetails)
                await pilot.press("escape")
                self.assertIs(app.screen, screen)
