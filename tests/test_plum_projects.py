"""Actual layout and keyboard regressions for the Projects switcher."""

import unittest
from unittest import mock

from tests import _bootstrap as _bootstrap

# isort: split

import flowforge_sync as discovery
from tests.support.projects import ProjectCase

try:
    from textual.widgets import DataTable, Input, Static
except ImportError:
    DataTable = None

if DataTable is not None:
    import flowforge_navigation_ui as navigation
    import flowforge_ui as ui
    from flowforge_sections import Item, Section


@unittest.skipIf(DataTable is None, "Textual is optional")
class PlumProjectsTests(ProjectCase, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.task()
        discovery.sync(self.context)
        directory = self.base / "sandbox"
        directory.mkdir()
        (directory / "empty.jsonl").write_text("")
        self.register("sandbox", directory, tasks_file=directory / "empty.jsonl")

    async def loaded(self, pilot):
        for _ in range(100):
            screen = pilot.app.screen
            if isinstance(screen, navigation.ProjectsScreen) and not screen.loading:
                return screen
            await pilot.pause(0.02)
        self.fail("Projects did not load")

    async def test_heading_groups_with_filter_and_spaced_rows_can_collapse(self):
        app = ui.TasksUI(menu=True)
        async with app.run_test(size=(110, 31)) as pilot:
            screen = await self.loaded(pilot)
            tab = screen.query_one(DataTable)
            heading = screen.query_one("#projects_heading", Static)
            field = screen.query_one(Input)
            keys = screen.query_one("#projects_keys", Static)
            self.assertEqual(heading.region.height, 1)
            self.assertEqual(str(heading.render()), "Projects")
            self.assertIn(
                "Projects", str(screen.query_one("#projects_breadcrumb", Static).render())
            )
            self.assertEqual(field.region.y - heading.region.bottom, 1)
            self.assertEqual(field.region.x, heading.region.x)
            self.assertEqual(field.region.width, heading.region.width)
            self.assertFalse(screen.query("#projects_eyebrow"))
            self.assertFalse(screen.query("#projects_intro"))
            await pilot.resize_terminal(110, 40)
            center = screen.query_one("#project_center")
            group = screen.query_one("#project_switcher")
            self.assertLess(
                group.region.y + group.region.height / 2, center.region.y + center.region.height / 2
            )
            await pilot.resize_terminal(110, 31)
            self.assertFalse(screen.query_one("#projects_rule").display)
            self.assertIn("─", str(tab.get_row("one")[0]))
            await pilot.press("down", "slash", "s", "a", "n")
            self.assertEqual(field.value, "san")
            self.assertEqual(tab.row_count, 1)
            await pilot.resize_terminal(60, 18)
            self.assertIs(app.focused, field)
            self.assertEqual(field.value, "san")
            self.assertEqual(heading.region.height, 1)
            self.assertEqual(str(heading.render()), "Projects")
            self.assertEqual(field.region.y, heading.region.bottom)
            self.assertTrue(screen.query_one("#projects_rule").display)
            self.assertNotIn("─", str(tab.get_row("sandbox")[0]))
            self.assertIn("›", str(tab.get_row("sandbox")[0]))
            self.assertLess(tab.region.bottom, keys.region.y)
            await pilot.press("enter", "enter")
            for _ in range(100):
                if isinstance(app.screen, ui.ProjectTasksScreen):
                    break
                await pilot.pause(0.02)
            self.assertEqual(app.screen.context.project_id, "sandbox")
            await pilot.press("escape")
            self.assertIs(app.screen, screen)
            self.assertEqual(field.value, "san")
            self.assertIn("›", str(tab.get_row("sandbox")[0]))
            await pilot.resize_terminal(110, 31)
            self.assertEqual(field.value, "san")
            self.assertIn("─", str(tab.get_row("sandbox")[0]))

    async def test_compact_attention_and_keyboard_help_are_not_clipped(self):
        ref = ("one", None, "task", "attempt")
        summary = Section((Item(ref, "one", "task", "failed", "Recorded attempt"),), "Not live")
        with mock.patch.object(navigation, "load_attention", return_value=summary):
            app = ui.TasksUI(menu=True)
            async with app.run_test(size=(60, 18)) as pilot:
                screen = await self.loaded(pilot)
                badge = screen.query_one("#projects_attention", Static)
                keys = screen.query_one("#projects_keys", Static)
                for _ in range(100):
                    if badge.display:
                        break
                    await pilot.pause(0.02)
                self.assertIn("1 failed attempt", str(badge.render()))
                self.assertGreater(badge.region.height, 0)
                self.assertGreater(keys.region.height, 0)
                self.assertLessEqual(badge.region.bottom, keys.region.y)
                for size in ((100, 19), (100, 21), (100, 24), (60, 18)):
                    await pilot.resize_terminal(*size)
                    self.assertLessEqual(badge.region.bottom, keys.region.y)
                    self.assertLess(keys.region.y, size[1])
                    heading = screen.query_one("#projects_heading", Static)
                    self.assertEqual(heading.region.height, 1)
                await pilot.press("?")
                self.assertIsInstance(app.screen, navigation.NavigationHelp)
                await pilot.press("escape")
                self.assertIs(app.screen, screen)
