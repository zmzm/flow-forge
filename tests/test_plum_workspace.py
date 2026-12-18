"""Workspace navigation pilots using deterministic local task data."""

import unittest
from unittest import mock

from tests import _bootstrap as _bootstrap

# isort: split

import flowforge_storage as storage
import flowforge_sync as discovery
from tests.support.projects import ProjectCase

try:
    from textual.widgets import DataTable, Input, RichLog, Static
except ImportError:
    DataTable = None

if DataTable is not None:
    from rich.cells import cell_len

    import flowforge_ui as ui


@unittest.skipIf(DataTable is None, "Textual is optional")
class PlumWorkspaceTests(ProjectCase, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.task()
        discovery.sync(self.context)
        row = storage.read_tasks_jsonl(self.context.tasks_file)[0]
        storage.write_tasks_jsonl(
            self.context.tasks_file,
            [
                {**row, "id": "FF-01", "title": "Collect notice templates", "status": "todo"},
                {
                    **row,
                    "id": "FF-02",
                    "source_key": "two",
                    "title": "Validate retry policy [red]",
                    "status": "failed",
                },
            ],
        )

    async def test_wide_geometry_keyboard_panes_title_and_event_feed_are_read_only(self):
        before = self.context.tasks_file.read_bytes()
        app = ui.TasksUI(self.context)
        with mock.patch.object(ui.Execution, "open", side_effect=AssertionError("ran")):
            async with app.run_test(size=(110, 31)) as pilot:
                tasks = app.screen
                table = tasks.query_one(DataTable)
                details = tasks.query_one("#details_panel")
                self.assertEqual(
                    app.theme,
                    ui.theme_for_terminal(app.console.color_system, no_color=app.no_color).name,
                )
                filter_hint = tasks.query_one("#task_filter_hint")
                self.assertGreaterEqual(table.region.y, filter_hint.region.bottom + 1)
                self.assertEqual(details.region.y, tasks.query_one("#table_panel").region.y)
                normal_row = str(table.get_cell_at(ui.Coordinate(1, 0)))
                self.assertIn("─", normal_row)
                self.assertIn("× FAILED", normal_row)
                self.assertLess(table.region.width, details.region.width)
                self.assertIs(app.focused, table)
                await pilot.press("down")
                content = str(tasks.query_one("#details", Static).render())
                self.assertIn("Validate retry policy [red]", content)
                self.assertIn("LATEST RECORDED ATTEMPT", content)
                self.assertIn("Not recorded", content)
                self.assertIn("No verified result", content)
                headers = [
                    "TASK DETAIL",
                    "Overview",
                    "WORKFLOW",
                    "LATEST RECORDED ATTEMPT",
                    "RESULT",
                ]
                offsets = [content.index(header) for header in headers]
                self.assertEqual(offsets, sorted(offsets))
                for start, end in zip(offsets[1:-1], offsets[2:], strict=True):
                    self.assertIn("─", content[start:end])
                await pilot.resize_terminal(60, 18)
                self.assertNotIn("─", str(table.get_cell_at(ui.Coordinate(0, 0))))
                await pilot.resize_terminal(110, 31)
                self.assertEqual(table.cursor_row, 1)
                await pilot.press("tab")
                self.assertIs(app.focused, details)
                await pilot.press("l")
                feed = tasks.query_one(RichLog)
                self.assertIs(app.focused, feed)
                self.assertTrue(tasks.has_class("show-logs"))
                tasks._handle_runner_event_ui({"kind": "line", "text": "test scoped feed"})
                await pilot.press("escape")
                self.assertFalse(tasks.has_class("show-logs"))
                self.assertEqual(table.cursor_row, 1)
        self.assertEqual(self.context.tasks_file.read_bytes(), before)

    async def test_task_titles_ellipsize_at_the_current_pane_edge_in_terminal_cells(self):
        rows = storage.read_tasks_jsonl(self.context.tasks_file)
        ascii_title = "Verify webhook request signatures across retries"
        wide_title = "確認任務在執行失敗後能夠重新整理狀態" * 4
        rows[0]["title"] = ascii_title
        rows[1]["title"] = wide_title
        rows += [
            {**rows[0], "id": f"other-{index}", "source_key": f"other-{index}"}
            for index in range(142)
        ]
        storage.write_tasks_jsonl(self.context.tasks_file, rows)
        app = ui.TasksUI(self.context)
        async with app.run_test(size=(200, 36)) as pilot:
            tasks = app.screen
            table = tasks.query_one(DataTable)
            table.scroll_to(y=0, animate=False)
            await pilot.pause()
            self.assertEqual(table.row_count, 144)
            self.assertIn(ascii_title, table.render_line(1).text)
            self.assertNotIn("▎", table.render_line(0).text)
            self.assertIn("›", table.render_line(1).text)
            self.assertEqual(table.virtual_size.width, table.scrollable_content_region.width)
            self.assertEqual(table.max_scroll_x, 0)
            self.assertFalse(table.show_horizontal_scrollbar)
            with (
                mock.patch.object(table, "clear", wraps=table.clear) as clear,
                mock.patch.object(table, "update_cell_at", wraps=table.update_cell_at) as update,
            ):
                await pilot.press("down")
                clear.assert_not_called()
                self.assertEqual(update.call_count, 2)
            line = table.render_line(5).text.rstrip()
            self.assertIn(wide_title[:12], line)
            self.assertTrue(line.endswith("…"))
            self.assertLessEqual(cell_len(line), table.scrollable_content_region.width)
            self.assertGreaterEqual(cell_len(line), table.scrollable_content_region.width - 3)
            self.assertIn("FAILED", table.render_line(6).text)
            await pilot.resize_terminal(110, 31)
            await pilot.pause()
            less_wide = table.render_line(5).text.rstrip()
            self.assertTrue(less_wide.endswith("…"))
            self.assertLess(cell_len(less_wide), cell_len(line))
            self.assertEqual(table.cursor_row, 1)
            await pilot.resize_terminal(60, 18)
            await pilot.pause()
            compact = table.render_line(3).text.rstrip()
            self.assertTrue(compact.endswith("…"))
            self.assertLessEqual(cell_len(compact), table.scrollable_content_region.width)
            self.assertEqual(table.cursor_row, 1)
            self.assertFalse(table.show_horizontal_scrollbar)
            self.assertEqual(table.max_scroll_x, 0)
            await pilot.resize_terminal(200, 36)
            await pilot.pause()
            self.assertEqual(table.cursor_row, 1)
            self.assertEqual(table.render_line(5).text.rstrip(), line)

    async def test_text_filter_uses_local_title_and_does_not_dispatch_hotkeys(self):
        before = self.context.tasks_file.read_bytes()
        app = ui.TasksUI(self.context)
        with mock.patch.object(ui.Execution, "open", side_effect=AssertionError("ran")):
            async with app.run_test(size=(90, 24)) as pilot:
                tasks = app.screen
                await pilot.press("slash", "q", "r", "s", "h", "i")
                self.assertIsInstance(app.screen, ui.TaskSearchScreen)
                field = app.screen.query_one(Input)
                self.assertEqual(field.value, "qrshi")
                field.value = "retry"
                await pilot.press("enter")
                self.assertIs(app.screen, tasks)
                self.assertEqual([row["id"] for row in tasks.visible_tasks], ["FF-02"])
                await pilot.press("slash")
                app.screen.query_one(Input).value = ""
                await pilot.press("enter")
                self.assertEqual(len(tasks.visible_tasks), 2)
        self.assertEqual(self.context.tasks_file.read_bytes(), before)

    async def test_compact_enter_opens_overview_and_escape_returns_exact_row(self):
        app = ui.TasksUI(self.context)
        async with app.run_test(size=(60, 18)) as pilot:
            tasks = app.screen
            table = tasks.query_one(DataTable)
            await pilot.press("down", "enter")
            self.assertTrue(tasks.has_class("full-overview"))
            self.assertFalse(tasks.query_one("#table_panel").display)
            self.assertIn("FF-02", str(tasks.query_one("#details", Static).render()))
            details = tasks.query_one("#details_panel")
            self.assertGreater(details.region.height, 5)
            await pilot.press("h")
            for _ in range(50):
                if not app.screen.loading:
                    break
                await pilot.pause(0.02)
            await pilot.press("escape")
            self.assertIs(app.screen, tasks)
            self.assertIs(app.focused, details)
            await pilot.press("l", "escape")
            self.assertIs(app.focused, details)
            await pilot.press("escape")
            self.assertTrue(tasks.query_one("#table_panel").display)
            self.assertEqual(table.cursor_row, 1)
            await pilot.press("h")
            for _ in range(50):
                if not app.screen.loading:
                    break
                await pilot.pause(0.02)
            self.assertEqual(app.screen.section, "Task runs")
            await pilot.press("escape")
            self.assertIs(app.screen, tasks)
            self.assertEqual(table.cursor_row, 1)
