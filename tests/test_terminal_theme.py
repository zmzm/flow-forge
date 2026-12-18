"""Palette selection follows the terminal's negotiated color capability."""

import os
import unittest
from unittest import mock

try:
    from textual.filter import NoColor
except ImportError:
    NoColor = None

if NoColor is not None:
    from rich.segment import Segment
    from rich.style import Style

    from flowforge_theme import (
        MIDNIGHT_PLUM,
        PLUM_256,
        PLUM_LOW_COLOR,
    )
    from flowforge_ui import TasksUI


@unittest.skipIf(NoColor is None, "Textual is optional")
class TerminalThemeTests(unittest.TestCase):
    def make_app(self, term, colorterm=None, *, no_color=False):
        env = {"TERM": term}
        if colorterm is not None:
            env["COLORTERM"] = colorterm
        if no_color:
            env["NO_COLOR"] = "1"
        with (
            mock.patch.dict(os.environ, env, clear=True),
            mock.patch("textual.constants.COLOR_SYSTEM", "auto"),
        ):
            return TasksUI(menu=True)

    def test_auto_256_uses_only_neutral_backgrounds(self):
        app = self.make_app("xterm-256color")
        self.assertEqual(app.console.color_system, "256")
        self.assertEqual(app.current_theme, PLUM_256)
        for bg in (
            PLUM_256.background,
            PLUM_256.surface,
            PLUM_256.panel,
            PLUM_256.variables["plum-selection"],
        ):
            with self.subTest(bg=bg):
                rendered = Style(bgcolor=bg).render(
                    "sample", color_system=app.console._color_system
                )
                self.assertRegex(rendered, r"48;5;23[2-9]m")
        self.assertNotEqual(PLUM_256.panel, PLUM_256.variables["plum-selection"])

    def test_truecolor_stays_plum_and_plain_terminal_uses_black_surfaces(self):
        full = self.make_app("xterm-256color", "truecolor")
        self.assertEqual(full.console.color_system, "truecolor")
        self.assertEqual(full.current_theme, MIDNIGHT_PLUM)
        self.assertNotEqual(full.current_theme.panel, full.current_theme.background)
        ansi = self.make_app("xterm")
        self.assertEqual(ansi.console.color_system, "standard")
        self.assertEqual(ansi.current_theme, PLUM_LOW_COLOR)
        colors = {
            ansi.current_theme.background,
            ansi.current_theme.surface,
            ansi.current_theme.panel,
        }
        self.assertEqual(colors, {"#000000"})

    def test_no_color_strips_colors_without_removing_selection_content(self):
        app = self.make_app("xterm-256color", "truecolor", no_color=True)
        self.assertTrue(app.no_color)
        self.assertEqual(app.current_theme, PLUM_LOW_COLOR)
        filt = next(filt for filt in app._filters if isinstance(filt, NoColor))
        segment = Segment("› FAILED", Style(bold=True, color="#C5A9FF", bgcolor="#352B49"))
        output = filt.apply([segment], app.current_theme.to_color_system().background)
        self.assertEqual(output[0].text, segment.text)
        self.assertTrue(output[0].style.bold)
        self.assertTrue(output[0].style.color.is_default)
        self.assertTrue(output[0].style.bgcolor.is_default)
