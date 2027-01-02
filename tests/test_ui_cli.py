"""Interactive routing stays separate from the versioned JSON commands."""

import builtins
import contextlib
import io
import json
import os
import sys
import types
from unittest import mock

from tests import _bootstrap as _bootstrap

# isort: split

import flowforge_cli as cli
from tests.support.projects import ProjectCase


class UIEntryTests(ProjectCase):
    def launch(self, argv, legacy=False):
        calls = []

        class FakeApp:
            def __init__(self, context=None, *, menu=False):
                calls.append((context, menu))

            def run(self):
                pass

        output = io.StringIO()
        before = dict(os.environ)
        module = types.SimpleNamespace(TasksUI=FakeApp)
        with mock.patch.dict(sys.modules, {"flowforge_ui": module}):
            with contextlib.redirect_stdout(output):
                code = (cli.ui_main if legacy else cli.main)(argv)
        self.assertEqual(code, 0)
        self.assertEqual(output.getvalue(), "")
        self.assertEqual(dict(os.environ), before)
        return calls[0]

    def test_new_menu_ignores_stale_legacy_env_and_empty_registry(self):
        (self.root / "projects" / "one.json").unlink()
        self.assertEqual(self.launch(["ui"]), (None, True))

    def test_selected_project_and_config_bypass_menu(self):
        for selector in (["--project", "one"], ["--project-config", str(self.context.config_file)]):
            context, menu = self.launch(["ui", *selector, "--heartbeat", "0"])
            self.assertFalse(menu)
            self.assertEqual(context.workspace, self.workspace)
            self.assertEqual(context.tasks_file, self.context.tasks_file)
            self.assertIsNone(context.heartbeat)
            self.assertFalse(context.legacy)

    def test_legacy_startup_and_overrides_keep_their_precedence(self):
        with mock.patch.dict(
            os.environ,
            {"PROJECT_DIR": str(self.workspace), "TASKS_FILE": str(self.base / "legacy.jsonl")},
        ):
            context, menu = self.launch([], legacy=True)
            self.assertTrue(context.legacy)
            self.assertFalse(menu)
            override = self.base / "override.jsonl"
            context, menu = self.launch(["--tasks-file", str(override)], legacy=True)
            self.assertEqual(context.tasks_file, override)
        context, menu = self.launch(["--project", "one"], legacy=True)
        self.assertFalse(context.legacy)

    def test_help_never_imports_ui_or_requires_legacy_context(self):
        original = builtins.__import__

        def guarded(name, *args, **kwargs):
            if name == "flowforge_ui" or name.startswith("textual"):
                raise AssertionError("UI imported for help")
            return original(name, *args, **kwargs)

        for entry, argv in [(cli.main, ["ui", "--help"]), (cli.ui_main, ["--help"])]:
            with mock.patch("builtins.__import__", guarded):
                with (
                    contextlib.redirect_stdout(io.StringIO()),
                    self.assertRaises(SystemExit) as exc,
                ):
                    entry(argv)
                self.assertEqual(exc.exception.code, 0)

    def test_invalid_selection_and_overrides_report_configuration_error(self):
        raw = json.loads(self.context.config_file.read_text())
        raw["workspace"] = "~flowforge-test-account-does-not-exist/repo"
        (self.root / "projects" / "bad-home.json").write_text(json.dumps(raw))
        for argv in (
            ["ui", "--project", "missing"],
            ["ui", "--runs-dir", "/unused"],
            ["ui", "--project", "bad-home"],
        ):
            errors = io.StringIO()
            with contextlib.redirect_stderr(errors), contextlib.redirect_stdout(io.StringIO()):
                code = cli.main(argv)
            self.assertEqual(code, 2)
            self.assertTrue(errors.getvalue())

    def test_ui_rejects_json_and_bare_cli_opens_projects(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as exc:
            cli.main(["ui", "--json"])
        self.assertEqual(exc.exception.code, 2)
        self.assertEqual(self.launch([]), (None, True))
        result = self.invoke("project", "list")
        self.assertEqual(result["command"], "project")
        self.assertEqual(result["projects"][0]["id"], "one")
