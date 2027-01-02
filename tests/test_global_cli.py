"""Global command and current-directory registration invariants."""

import concurrent.futures
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import flowforge_cli as cli
import flowforge_config as config
from flowforge_navigation import inspect_project

LAUNCHER = Path(__file__).resolve().parents[1] / "flowforge"


class GlobalCLI(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        base = Path(temporary.name).resolve()
        self.workspace = base / "Sample project"
        self.workspace.mkdir()
        self.state = base / "state"
        self.root = base / "cfg"
        self.env = {
            **os.environ,
            "HOME": str(base),
            "FLOWFORGE_CONFIG_DIR": str(self.root),
            "FLOWFORGE_STATE_DIR": str(self.state),
        }

    def invoke(self, *args, cwd=None):
        proc = subprocess.run(
            [sys.executable, str(LAUNCHER), *args, "--json"],
            cwd=cwd or self.workspace,
            env=self.env,
            capture_output=True,
            text=True,
            timeout=10,
        )
        return proc.returncode, json.loads(proc.stdout)

    def test_no_arguments_is_explicit_project_menu(self):
        with mock.patch.object(cli, "_launch_ui", return_value=0) as menu:
            self.assertEqual(cli.main([]), 0)
            self.assertEqual(cli.main(["ui"]), 0)
        self.assertEqual(menu.call_args_list[0], menu.call_args_list[1])
        self.assertTrue(menu.call_args.kwargs["menu"])

    def test_current_directory_ready_to_browse_discover_and_sync(self):
        # A non-text local .env would fail decoding if add loaded it.
        (self.workspace / ".env").write_bytes(b"\xff")
        code, result = self.invoke("add")
        self.assertEqual(code, 0, result)
        self.assertEqual(result["project"], "Sample-project")
        with mock.patch.dict(os.environ, self.env):
            ctx = config.resolve_context("Sample-project")
        self.assertEqual(ctx.workspace, self.workspace)
        self.assertEqual(ctx.tasks_dir, self.state / "Sample-project/tasks")
        self.assertEqual(inspect_project(ctx), (0, None))
        self.assertEqual(sorted(p.name for p in self.workspace.iterdir()), [".env"])
        (ctx.tasks_dir / "demo").mkdir()
        (ctx.tasks_dir / "demo/task.md").write_text("# Test")
        code, result = self.invoke("sync", "--project", "Sample-project", cwd=self.root)
        self.assertEqual(code, 0, result)
        self.assertEqual(inspect_project(ctx), (1, None))
        self.assertFalse(ctx.runs_dir.exists())

    def test_custom_source_exact_cwd_and_existing_registration(self):
        project = self.workspace / "child"
        inbox = self.workspace / "inbox"
        project.mkdir()
        inbox.mkdir()
        code, result = self.invoke("add", "--name", "named", "--tasks-dir", "../inbox", cwd=project)
        self.assertEqual(code, 0, result)
        raw = json.loads(Path(result["config_file"]).read_text())
        self.assertEqual(raw["workspace"], str(project))
        self.assertEqual(raw["tasks_dir"], str(inbox))
        alias = self.workspace / "alias"
        alias.symlink_to(project, target_is_directory=True)
        self.assertNotEqual(self.invoke("add", "--name", "other", cwd=alias)[0], 0)
        self.assertNotEqual(self.invoke("add", "--name", "named")[0], 0)
        self.assertFalse(self.state.exists())
        self.assertEqual(raw, json.loads(Path(result["config_file"]).read_text()))

    def test_failure_does_not_replace_existing_state_or_write_workspace(self):
        (self.state / "Sample-project").mkdir(parents=True)
        queue = self.state / "Sample-project/tasks.jsonl"
        queue.write_text("existing")
        self.assertNotEqual(self.invoke("add")[0], 0)
        self.assertEqual(queue.read_text(), "existing")
        for options in (("--name", "../bad"), ("--tasks-dir", "missing")):
            self.assertNotEqual(self.invoke("add", *options)[0], 0)
        self.assertFalse(list((self.root / "projects").glob("*.json")))
        self.assertFalse(list(self.workspace.iterdir()))

    def test_simultaneous_aliases_register_only_once(self):
        ids = ("one", "two")
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as workers:
            results = list(workers.map(lambda name: self.invoke("add", "--name", name), ids))
        self.assertEqual(sorted(r[0] for r in results), [0, 2])
        self.assertEqual(len(list((self.root / "projects").glob("*.json"))), 1)
        self.assertEqual(len(list(self.state.iterdir())), 1)

    def test_registry_and_lock_symlinks_do_not_write_workspace(self):
        self.root.mkdir()
        registry = self.root / "projects"
        registry.symlink_to(self.workspace, target_is_directory=True)
        self.assertNotEqual(self.invoke("add")[0], 0)
        self.assertFalse(list(self.workspace.iterdir()))
        self.assertFalse(self.state.exists())
        registry.unlink()
        registry.mkdir()
        for filename in (".registry.mutation.lock", "Sample-project.json.mutation.lock"):
            lock = registry / filename
            lock.symlink_to(self.workspace / "victim")
            self.assertNotEqual(self.invoke("add")[0], 0)
            self.assertFalse(list(self.workspace.iterdir()))
            self.assertFalse(list(registry.glob("*.json")))
            self.assertFalse((self.state / "Sample-project").exists())
            lock.unlink()

    def test_dangling_registration_never_overwritten(self):
        registry = self.root / "projects"
        registry.mkdir(parents=True)
        link = registry / "Sample-project.json"
        link.symlink_to(self.workspace / "victim")
        self.assertNotEqual(self.invoke("add")[0], 0)
        self.assertTrue(link.is_symlink())
        self.assertFalse(list(self.workspace.iterdir()))
        self.assertFalse(self.state.exists())

    def test_published_registration_survives_post_replace_error(self):
        from flowforge_storage import atomic_json

        def publish_and_raise(path, data):
            atomic_json(path, data)
            raise OSError("directory fsync failed")

        old = Path.cwd()
        try:
            os.chdir(self.workspace)
            with mock.patch.dict(os.environ, self.env):
                with mock.patch("flowforge_storage.atomic_json", side_effect=publish_and_raise):
                    with self.assertRaises(OSError):
                        config.add_current_project(None, None)
                ctx = config.resolve_context("Sample-project")
                self.assertEqual(inspect_project(ctx), (0, None))
        finally:
            os.chdir(old)

    def test_nonregular_registration_fails_closed(self):
        registry = self.root / "projects"
        registry.mkdir(parents=True)
        fifo = registry / "unexpected.json"
        os.mkfifo(fifo)
        code, result = self.invoke("add")
        self.assertNotEqual(code, 0)
        self.assertIn(fifo.name, result["error"])
        self.assertFalse(self.state.exists())
        self.assertFalse(list(self.workspace.iterdir()))

    def test_unreadable_registry_fails_closed(self):
        registry = self.root / "projects"
        registry.mkdir(parents=True)
        old = Path.cwd()
        try:
            os.chdir(self.workspace)
            with mock.patch.dict(os.environ, self.env):
                with mock.patch.object(Path, "iterdir", side_effect=PermissionError("denied")):
                    with self.assertRaises(PermissionError):
                        config.add_current_project(None, None)
        finally:
            os.chdir(old)
        self.assertFalse(list(registry.glob("*.json")))
        self.assertFalse(self.state.exists())
        self.assertFalse(list(self.workspace.iterdir()))
