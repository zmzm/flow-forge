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

    async def test_brand_groups_with_filter_and_adapts_without_losing_selection(self):
        app = ui.TasksUI(menu=True)
        async with app.run_test(size=(110, 31)) as pilot:
            screen = await self.loaded(pilot)
            tab = screen.query_one(DataTable)
            brand = screen.query_one("#projects_brand", Static)
            field = screen.query_one(Input)
            keys = screen.query_one("#projects_keys", Static)
            self.assertEqual(brand.region.height, 3)
            text = str(brand.render())
            self.assertIn("╭────●", text)
            self.assertIn("├──●  FlowForge", text)
            self.assertEqual(text.splitlines()[-1].strip(), "●")
            self.assertFalse(screen.query("#projects_heading"))
            self.assertFalse(screen.query("#projects_eyebrow"))
            self.assertIn(
                "Projects", str(screen.query_one("#projects_breadcrumb", Static).render())
            )
            self.assertEqual(field.region.y - brand.region.bottom, 1)
            self.assertEqual(field.region.x, brand.region.x)
            self.assertEqual(field.region.width, brand.region.width)
            self.assertGreaterEqual(brand.region.width / 110, 0.67)
            self.assertLessEqual(brand.region.width / 110, 0.71)
            await pilot.resize_terminal(110, 40)
            center = screen.query_one("#project_center")
            group = screen.query_one("#project_switcher")
            self.assertLess(
                group.region.y + group.region.height / 2, center.region.y + center.region.height / 2
            )
            self.assertEqual(brand.region.y, 7)
            await pilot.resize_terminal(110, 31)
            self.assertFalse(screen.query_one("#projects_rule").display)
            self.assertIn("─", str(tab.get_row("one")[0]))
            await pilot.press("down", "slash", "s", "a", "n")
            self.assertEqual(field.value, "san")
            self.assertEqual(tab.row_count, 1)
            self.assertTrue(tab.display)
            self.assertTrue(field.display)
            self.assertFalse(screen.query_one("#projects-single").display)
            await pilot.resize_terminal(60, 18)
            self.assertIs(app.focused, field)
            self.assertEqual(field.value, "san")
            self.assertEqual(brand.region.height, 1)
            self.assertEqual(str(brand.render()), "╭──●  FlowForge")
            self.assertEqual(field.region.y, brand.region.bottom)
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

    async def test_attention_callback_tolerates_footer_already_removed(self):
        app = ui.TasksUI(menu=True)
        async with app.run_test(size=(80, 24)) as pilot:
            screen = await self.loaded(pilot)
            badge = screen.query_one("#projects_attention", Static)
            footer = screen.query_one("#projects_keys", Static)
            # Match the teardown order seen in CI: the badge still exists while the
            # independent footer has unmounted when the worker callback arrives.
            await footer.remove()
            self.assertFalse(list(screen.query("#projects_keys")))
            screen._apply_attention(Section((), "Could not check attention.", incomplete=True))
            self.assertTrue(badge.display)
            self.assertIn("could not check", str(badge.render()))
            self.assertFalse(screen._attention_pending)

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
                    brand = screen.query_one("#projects_brand", Static)
                    self.assertEqual(brand.region.height, 1 if size[1] < 24 else 3)
                await pilot.press("?")
                self.assertIsInstance(app.screen, navigation.NavigationHelp)
                await pilot.press("escape")
                self.assertIs(app.screen, screen)

    async def test_attention_remains_visible_with_a_long_project_list(self):
        for index in range(12):
            name = f"project-{index:02}"
            directory = self.base / name
            directory.mkdir()
            queue = directory / "tasks.jsonl"
            queue.write_text("")
            self.register(name, directory, tasks_file=queue)
        items = tuple(
            Item(("one", None, "task", status), "one", "task", status, "Fixture")
            for status in ("Decision pending", "active", "failed")
        )
        with mock.patch.object(navigation, "load_attention", return_value=Section(items, "")):
            app = ui.TasksUI(menu=True)
            async with app.run_test(size=(110, 28)) as pilot:
                screen = await self.loaded(pilot)
                badge = screen.query_one("#projects_attention", Static)
                for _ in range(100):
                    if badge.display:
                        break
                    await pilot.pause(0.02)
                table = screen.query_one(DataTable)
                for size in ((110, 28), (110, 34), (110, 40), (60, 18)):
                    await pilot.resize_terminal(*size)
                    self.assertGreater(badge.region.height, 0)
                    self.assertLessEqual(
                        badge.region.bottom, screen.query_one("#projects_keys").region.y
                    )
                    self.assertLessEqual(
                        badge.region.bottom, screen.query_one("#project_center").region.bottom
                    )
                    self.assertIn("1 decision pending", str(badge.render()))
                    self.assertIn("1 active records", str(badge.render()))
                    self.assertIn("1 failed attempt", str(badge.render()))
                    self.assertEqual(table.max_scroll_x, 0)

    def assert_centered_horizontally(self, widget, anchor):
        left = 2 * widget.region.x + widget.region.width
        right = 2 * anchor.region.x + anchor.region.width
        self.assertLessEqual(abs(left - right), 2)

    async def test_empty_registry_opens_setup_help_without_writing(self):
        registry = self.root / "projects"
        for path in registry.glob("*.json"):
            path.unlink()
        app = ui.TasksUI(menu=True)
        with mock.patch.object(ui.Execution, "open", side_effect=AssertionError("ran")):
            async with app.run_test(size=(60, 18)) as pilot:
                screen = await self.loaded(pilot)
                welcome = screen.query_one("#projects-welcome")
                setup = screen.query_one("#projects-add-first")
                self.assertTrue(welcome.display)
                self.assertFalse(screen.query_one("#projects-single").display)
                self.assertFalse(screen.query_one(Input).display)
                self.assertFalse(screen.query_one(DataTable).display)
                self.assertFalse(screen.query_one("#projects_attention").display)
                self.assertIs(app.focused, setup)
                self.assert_centered_horizontally(welcome, screen.query_one("#projects_brand"))
                self.assert_centered_horizontally(setup, welcome)
                self.assertLessEqual(
                    setup.region.bottom, screen.query_one("#projects_keys").region.y
                )
                await pilot.press("enter")
                self.assertIsInstance(app.screen, navigation.FirstProjectSetup)
                text = " ".join(str(widget.render()) for widget in app.screen.query(Static))
                self.assertIn("flowforge project add", text)
                await pilot.press("escape")
                self.assertIs(app.screen, screen)
                self.assertIs(app.focused, setup)
        self.assertEqual(list(registry.glob("*.json")), [])

    async def test_single_readable_project_opens_from_card_and_returns(self):
        (self.root / "projects" / "sandbox.json").unlink()
        before = self.context.tasks_file.read_bytes()
        app = ui.TasksUI(menu=True)
        with mock.patch.object(ui.Execution, "open", side_effect=AssertionError("ran")):
            async with app.run_test(size=(110, 31)) as pilot:
                screen = await self.loaded(pilot)
                card = screen.query_one("#projects-single")
                open_project = screen.query_one("#projects-open-single")
                self.assertTrue(card.display)
                self.assertFalse(screen.query_one("#projects-welcome").display)
                self.assertFalse(screen.query_one(Input).display)
                self.assertFalse(screen.query_one(DataTable).display)
                self.assertIn(
                    "one", str(screen.query_one("#projects-single-name", Static).render())
                )
                summary = str(screen.query_one("#projects-single-summary", Static).render())
                self.assertIn("1 task", summary)
                self.assertIn("readable", summary.casefold())
                self.assert_centered_horizontally(card, screen.query_one("#projects_brand"))
                self.assert_centered_horizontally(open_project, card)
                await pilot.resize_terminal(60, 18)
                self.assert_centered_horizontally(card, screen.query_one("#projects_brand"))
                self.assert_centered_horizontally(open_project, card)
                self.assertLessEqual(
                    open_project.region.bottom, screen.query_one("#projects_keys").region.y
                )
                await pilot.press("slash")
                self.assertIs(app.focused, open_project)
                await pilot.press("enter")
                for _ in range(100):
                    if isinstance(app.screen, ui.ProjectTasksScreen):
                        break
                    await pilot.pause(0.02)
                self.assertEqual(app.screen.context.project_id, "one")
                await pilot.press("escape")
                self.assertIs(app.screen, screen)
                self.assertTrue(card.display)
                self.assertIs(app.focused, open_project)
        self.assertEqual(self.context.tasks_file.read_bytes(), before)

    async def test_single_bad_registration_remains_diagnostic_not_welcome(self):
        registry = self.root / "projects"
        (registry / "sandbox.json").unlink()
        (registry / "one.json").write_text("bad config")
        app = ui.TasksUI(menu=True)
        async with app.run_test(size=(60, 18)) as pilot:
            screen = await self.loaded(pilot)
            self.assertFalse(screen.query_one("#projects-welcome").display)
            self.assertFalse(screen.query_one("#projects-single").display)
            table = screen.query_one(DataTable)
            self.assertTrue(table.display)
            self.assertIn("Bad config", str(table.get_row("one")[2]))
            await pilot.press("enter")
            await self.loaded(pilot)
            self.assertIs(app.screen, screen)

    async def test_single_queue_lost_after_open_is_revalidated_then_reported(self):
        (self.root / "projects" / "sandbox.json").unlink()
        app = ui.TasksUI(menu=True)
        async with app.run_test(size=(60, 18)) as pilot:
            screen = await self.loaded(pilot)
            self.assertTrue(screen.query_one("#projects-single").display)
            self.context.tasks_file.unlink()
            await pilot.press("enter")
            await self.loaded(pilot)
            self.assertIs(app.screen, screen)
            self.assertIn("not synchronized", str(screen.query_one("#projects_status").render()))
            await pilot.press("u")
            screen = await self.loaded(pilot)
            self.assertFalse(screen.query_one("#projects-welcome").display)
            self.assertFalse(screen.query_one("#projects-single").display)
            table = screen.query_one(DataTable)
            self.assertTrue(table.display)
            self.assertIn("Not synced", str(table.get_row("one")[2]))

    async def test_registry_read_error_does_not_offer_first_project_setup(self):
        registry = self.root / "projects"
        registry.rename(self.root / "projects-saved")
        registry.write_text("not a directory")
        app = ui.TasksUI(menu=True)
        async with app.run_test(size=(60, 18)) as pilot:
            screen = await self.loaded(pilot)
            self.assertTrue(screen.listing.error)
            self.assertFalse(screen.query_one("#projects-welcome").display)
            self.assertFalse(screen.query_one("#projects-single").display)
            self.assertTrue(screen.query_one("#projects_status").display)
            await pilot.press("enter")
            self.assertIs(app.screen, screen)
