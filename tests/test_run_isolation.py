"""FP-07 with temporary Git projects and a real offline namespace."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock
from uuid import uuid4

from tests import _bootstrap as _bootstrap

# isort: split

from flowforge_config import RuntimeContext, add_project, resolve_context
from flowforge_execution import Execution
from flowforge_opencode import RunControl
from flowforge_pool_identity import identity_path, plan_binding
from flowforge_run_workspace import IsolatedRunSpec, WorkspaceError
from flowforge_storage import atomic_json, read_tasks_jsonl, write_tasks_jsonl


class IsolatedRunTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="flowforge-run-isolation-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        home = mock.patch("pathlib.Path.home", return_value=self.root / "home")
        home.start()
        self.addCleanup(home.stop)
        env = mock.patch.dict(
            os.environ,
            {
                "FLOWFORGE_CONFIG_DIR": str(self.root / "config"),
                "FLOWFORGE_STATE_DIR": str(self.root / "state"),
            },
        )
        env.start()
        self.addCleanup(env.stop)

    def git(self, workspace: Path, *args: str) -> str:
        return subprocess.run(
            ["/usr/bin/git", "-c", "core.hooksPath=/dev/null", *args],
            cwd=workspace,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()

    def register(self, name: str) -> RuntimeContext:
        workspace = self.root / name
        workspace.mkdir()
        (workspace / "task.md").write_text(f"# Fixture for {name}\n")
        self.git(workspace, "init", "-q")
        self.git(workspace, "add", "task.md")
        self.git(
            workspace,
            "-c",
            "user.name=FlowForge",
            "-c",
            "user.email=ff@localhost",
            "commit",
            "-qm",
            "Fixture base",
        )
        queue = self.root / f"{name}.jsonl"
        write_tasks_jsonl(queue, [{"id": "same", "status": "todo", "task_file": "task.md"}])
        add_project(name, {"workspace": workspace, "tasks_file": queue})
        context = resolve_context(name)
        atomic_json(identity_path(context), plan_binding(context).to_json())
        return context

    def history(self, context):
        return read_tasks_jsonl(context.tasks_file)[0]["history"]

    @unittest.skipUnless(shutil.which("/usr/bin/bwrap"), "Bubblewrap is required")
    def test_scoped_results_and_replay_in_two_projects(self):
        one, two = self.register("one"), self.register("two")
        untouched_queue = two.tasks_file.read_bytes()
        untouched_base = [
            self.git(context.workspace, "rev-parse", "HEAD") for context in (one, two)
        ]
        spec = IsolatedRunSpec(
            "same",
            untouched_base[0],
            fixture_mode="neighbor",
            request_id=str(uuid4()),
            isolation_probe=two.workspace,
        )
        result = Execution.run_isolated(one, spec)
        self.assertEqual(result["outcome"], "succeeded")
        self.assertEqual(two.tasks_file.read_bytes(), untouched_queue)
        second = Execution.run_isolated(two, IsolatedRunSpec("same", untouched_base[1]))
        self.assertEqual(second["outcome"], "succeeded")
        self.assertNotEqual(result["run"]["task"], second["run"]["task"])
        self.assertNotEqual(result["session_id"], second["session_id"])
        self.assertEqual(Execution.run_isolated(one, spec), result)
        self.assertEqual(len(self.history(one)), 1)
        for context, base in zip((one, two), untouched_base, strict=True):
            self.assertEqual(self.git(context.workspace, "rev-parse", "HEAD"), base)
            self.assertEqual(self.git(context.workspace, "status", "--porcelain"), "")
            entry = self.history(context)[0]
            evidence = Path(entry["result_evidence"]["manifest"])
            patch = evidence.parent / "result.patch"
            manifest = json.loads(evidence.read_text())
            self.assertIn(b"GIT binary patch", patch.read_bytes())
            self.assertNotEqual(manifest["result_revision"], base)
            self.assertEqual(len(manifest["checks"]), 3)
            for step in entry["steps"]:
                self.assertEqual(step["session"]["workspace"], entry["run_snapshot"]["worktree"])
        patch = Path(self.history(one)[0]["result_evidence"]["manifest"]).parent / "result.patch"
        patch.chmod(0o600)
        patch.write_bytes(b"tampered")
        self.assertEqual(Execution.run_isolated(one, spec)["outcome"], "unknown")
        self.assertEqual(len(self.history(one)), 1)

    @unittest.skipUnless(shutil.which("/usr/bin/bwrap"), "Bubblewrap is required")
    def test_cancel_reaps_namespace_after_detached_child_is_ready(self):
        context = self.register("one")
        control = RunControl()
        log = []

        def observe(event):
            if event.kind == "session":
                log.append(event.ref.attempt_id)

        def stop_when_ready():
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                if log:
                    output = (
                        self.root
                        / "state"
                        / "isolated-pilot-v1"
                        / "runs"
                        / log[0]
                        / "logs"
                        / "concept.log"
                    )
                    if output.exists() and "detached-fixture-ready" in output.read_text():
                        control.request_stop()
                        return
                time.sleep(0.01)

        stop = threading.Thread(target=stop_when_ready)
        stop.start()
        try:
            result = Execution.run_isolated(
                context,
                IsolatedRunSpec("same", fixture_mode="cancel", timeout=5),
                callback=observe,
                control=control,
            )
        finally:
            stop.join()
        self.assertEqual(result["outcome"], "cancelled")
        step = self.history(context)[0]["steps"][0]
        self.assertTrue(step["result"]["cleanup_confirmed"])
        self.assertEqual(step["result"]["return_code"], 137)
        self.assertFalse(Path(f"/proc/{step['process']['pid']}").exists())
        self.assertIn("cancelled", [event["kind"] for event in step["observations"]])

    @unittest.skipUnless(shutil.which("/usr/bin/bwrap"), "Bubblewrap is required")
    def test_timeout_does_not_claim_success(self):
        context = self.register("one")
        result = Execution.run_isolated(
            context, IsolatedRunSpec("same", fixture_mode="timeout", timeout=0.3)
        )
        self.assertEqual(result["outcome"], "timed_out")
        self.assertTrue(self.history(context)[0]["steps"][0]["result"]["cleanup_confirmed"])

    def test_dirty_source_is_unchanged(self):
        context = self.register("one")
        (context.workspace / "local.md").write_text("dirty")
        with self.assertRaisesRegex(WorkspaceError, "dirty"):
            Execution.run_isolated(context, IsolatedRunSpec("same"))
        self.assertEqual((context.workspace / "local.md").read_text(), "dirty")
        self.assertNotIn("history", read_tasks_jsonl(context.tasks_file)[0])

    def test_pre_dispatch_cancel_is_persisted_without_a_spawn(self):
        context = self.register("one")
        control = RunControl()
        control.request_stop()
        spec = IsolatedRunSpec("same", request_id=str(uuid4()))
        result = Execution.run_isolated(context, spec, control=control)
        self.assertEqual(result["outcome"], "cancelled")
        self.assertTrue(self.history(context)[0]["dispatch_proven_absent"])
        self.assertEqual(self.history(context)[0]["steps"], [])
        self.assertEqual(Execution.run_isolated(context, spec), result)

    @unittest.skipUnless(shutil.which("/usr/bin/bwrap"), "Bubblewrap is required")
    def test_recover_sealed_bundle_without_replay(self):
        one, two = self.register("one"), self.register("two")
        request_id = str(uuid4())
        spec = IsolatedRunSpec("same", request_id=request_id)
        with mock.patch(
            "flowforge_isolated.finalize_attempt", side_effect=OSError("lost history write")
        ):
            with self.assertRaisesRegex(OSError, "lost history write"):
                Execution.run_isolated(one, spec)
        self.assertEqual(Execution.run_isolated(one, spec)["outcome"], "unknown")
        with self.assertRaisesRegex(WorkspaceError, "requires reconciliation"):
            Execution.run_isolated(two, IsolatedRunSpec("same"))
        events = self.history(one)[0]["steps"]
        recovered = Execution.reconcile_isolated(one, "same", request_id)
        self.assertEqual(recovered["outcome"], "succeeded")
        self.assertEqual(self.history(one)[0]["steps"], events)
        self.assertEqual(Execution.run_isolated(one, spec), recovered)
        self.assertEqual(
            Execution.run_isolated(two, IsolatedRunSpec("same"))["outcome"], "succeeded"
        )

    def test_trello_admission_remains_blocked(self):
        context = self.register("one")
        rows = read_tasks_jsonl(context.tasks_file)
        rows[0]["trello_binding"] = {}
        write_tasks_jsonl(context.tasks_file, rows)
        with self.assertRaisesRegex(ValueError, "Trello intake requires platform authorization"):
            Execution.run_isolated(context, IsolatedRunSpec("same"))
        self.assertNotIn("history", read_tasks_jsonl(context.tasks_file)[0])

    @unittest.skipUnless(shutil.which("/usr/bin/bwrap"), "Bubblewrap is required")
    def test_namespace_start_failure_closes_fixture_gate(self):
        from flowforge_fixture import _parse_namespace_pid

        context = self.register("one")
        namespace_pids = []
        spec = IsolatedRunSpec("same", fixture_mode="cancel", request_id=str(uuid4()))

        def fail_after_bwrap_started(data):
            namespace_pids.append(_parse_namespace_pid(data))
            raise ValueError("unusable namespace handshake")

        with mock.patch(
            "flowforge_fixture._parse_namespace_pid", side_effect=fail_after_bwrap_started
        ):
            with self.assertRaisesRegex(ValueError, "unusable namespace handshake"):
                Execution.run_isolated(context, spec)
        self.assertEqual(len(namespace_pids), 1)
        self.assertFalse(Path(f"/proc/{namespace_pids[0]}").exists())
        self.assertEqual(Execution.run_isolated(context, spec)["outcome"], "unknown")
