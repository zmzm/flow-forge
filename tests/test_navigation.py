"""Read-only project overview and scoped navigation identity."""

import dataclasses
import json
from pathlib import Path
from unittest import mock

from tests import _bootstrap as _bootstrap

# isort: split

import flowforge_navigation as nav
import flowforge_storage as storage
import flowforge_sync as discovery
from tests.support.projects import ProjectCase


class NavigationTests(ProjectCase):
    def test_overview_isolates_bad_project(self):
        self.task()
        discovery.sync(self.context)
        self.register("three", self.workspace, tasks_file=self.base / "third.jsonl")
        (self.base / "third.jsonl").write_text("")
        (self.root / "projects" / "two.json").write_text("invalid JSON")
        with mock.patch.object(storage, "write_tasks_jsonl", side_effect=AssertionError("write")):
            listing = nav.load_project_overview()
        self.assertIsNone(listing.error)
        self.assertEqual([p.project_id for p in listing.projects], ["one", "three", "two"])
        a, c, b = listing.projects
        self.assertEqual((a.task_count, c.task_count, b.task_count), (1, 0, None))
        self.assertIsNotNone(a.context)
        self.assertIsNone(b.context)
        self.assertTrue(b.error)
        self.assertFalse(c.context.runs_dir.exists())

    def test_empty_and_unreadable_registry(self):
        listing = nav.load_project_overview(self.base / "missing")
        self.assertEqual(listing.projects, ())
        self.assertIsNone(listing.error)
        original = Path.iterdir

        def guarded(path):
            if path == self.root / "projects":
                raise PermissionError("fixture registry denied")
            return original(path)

        with mock.patch.object(Path, "iterdir", guarded):
            listing = nav.load_project_overview()
        self.assertTrue(listing.error)
        self.assertEqual(listing.projects, ())

    def test_unknown_count_is_not_zero(self):
        row = nav.load_project_overview().projects[0]
        self.assertIsNone(row.task_count)
        self.assertIn("sync", row.error.lower())
        self.assertFalse(self.context.tasks_file.exists())
        self.assertIsNotNone(row.context)
        self.task()
        discovery.sync(self.context)
        original = Path.read_text

        def guarded(path, *args, **kwargs):
            if path == self.context.tasks_file:
                raise PermissionError("fixture queue denied")
            return original(path, *args, **kwargs)

        with mock.patch.object(Path, "read_text", guarded):
            row = nav.load_project_overview().projects[0]
        self.assertIsNone(row.task_count)
        self.assertIn("denied", row.error)

    def test_missing_source_workspace_and_malformed_queue(self):
        self.task()
        discovery.sync(self.context)
        self.context.tasks_file.write_text("[]\n")
        self.assertIn("JSON object", nav.load_project_overview().projects[0].error)
        self.context.tasks_file.write_text("")
        context = dataclasses.replace(self.context, workspace=self.base / "missing")
        with mock.patch.object(nav, "resolve_context", return_value=context):
            self.assertTrue(nav.load_project_overview().projects[0].error)
        context = dataclasses.replace(self.context, tasks_dir=self.base / "missing-source")
        with mock.patch.object(nav, "resolve_context", return_value=context):
            self.assertTrue(nav.load_project_overview().projects[0].error)

    def test_scope_distinguishes_same_local_ids(self):
        other = dataclasses.replace(self.context, tasks_file=self.base / "other.jsonl")
        self.assertNotEqual(nav.project_scope(self.context), nav.project_scope(other))
        other = dataclasses.replace(self.context, runs_dir=self.base / "other-runs")
        self.assertNotEqual(nav.project_scope(self.context), nav.project_scope(other))
        alias = self.base / "workspace-alias"
        alias.symlink_to(self.workspace, target_is_directory=True)
        other = dataclasses.replace(self.context, workspace=alias)
        self.assertEqual(nav.project_scope(self.context), nav.project_scope(other))

    def test_paths_with_unicode_and_markup_are_raw_data(self):
        workspace = self.base / "Проект [red]"
        workspace.mkdir()
        self.register("unicode", workspace, tasks_file=self.base / "empty.jsonl")
        (self.base / "empty.jsonl").write_text("")
        row = nav.load_project_overview().projects[1]
        self.assertEqual(row.context.workspace, workspace)
        self.assertIsNone(row.error)

    def test_bad_home_expansion_is_isolated_to_one_project(self):
        raw = json.loads(self.context.config_file.read_text())
        raw["workspace"] = "~flowforge-test-account-does-not-exist/repo"
        (self.root / "projects" / "bad.json").write_text(json.dumps(raw))
        listing = nav.load_project_overview()
        self.assertIsNone(listing.error)
        self.assertEqual(len(listing.projects), 2)
        self.assertTrue(listing.projects[0].error)
        self.assertIsNotNone(listing.projects[1].context)

    def test_duplicate_task_ids_are_an_unavailable_queue(self):
        self.task()
        discovery.sync(self.context)
        row = storage.read_tasks_jsonl(self.context.tasks_file)[0]
        storage.write_tasks_jsonl(self.context.tasks_file, [row, row])
        overview = nav.load_project_overview().projects[0]
        self.assertIsNone(overview.task_count)
        self.assertIn("duplicate", overview.error)
