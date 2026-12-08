"""Offline runner contract and event compatibility checks."""

from __future__ import annotations

import os
import sys
import threading
import time
import unittest
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from tests import _bootstrap  # noqa: F401

# isort: split

import flowforge_opencode as oc
from flowforge_config import RuntimeContext
from flowforge_execution import Execution
from flowforge_opencode import OpenCodeRunner
from flowforge_runners import (
    ArtifactRef,
    AttemptRef,
    RunnerEvent,
    RunnerRequest,
    RunnerResult,
    SessionRef,
    StepSnapshot,
    get_runner,
    project_legacy_event,
)
from flowforge_storage import atomic_json, read_tasks_jsonl
from flowforge_sync import sync
from tests.support.projects import ProjectCase
from tests.support.runners import FakeRunner


class RunnerContractTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.workspace = Path(self.temp.name).resolve()
        self.request = RunnerRequest(
            ref=AttemptRef(
                str(self.workspace), str(self.workspace / "queue.jsonl"), "t1", "a1", None
            ),
            step_id="concept",
            workspace=self.workspace,
            message="Write the required artifact",
            inputs=(),
            outputs=(ArtifactRef("concept", self.workspace / "concept.md", None, True),),
            snapshot=StepSnapshot(
                "planner", "fake", "fixture", None, None, None, {"runner": "fixture"}, "s1"
            ),
            permission_refs=(),
            timeout=None,
            resume=None,
        )

    def test_terminal_is_stable(self) -> None:
        events: list[RunnerEvent] = []
        attempt = FakeRunner().start(self.request, events.append)
        first = attempt.wait()
        self.assertEqual(first.outcome, "succeeded")
        attempt.cancel()
        attempt.close()
        attempt.close()
        self.assertIs(attempt.wait(), first)
        self.assertEqual([event.kind for event in events].count("terminal"), 1)
        self.assertTrue(first.cleanup_confirmed)

    def test_cancel_is_idempotent(self) -> None:
        events: list[RunnerEvent] = []
        attempt = FakeRunner().start(self.request, events.append)
        attempt.cancel()
        attempt.cancel()
        self.assertEqual(attempt.wait().outcome, "cancelled")
        self.assertEqual(attempt.cancel_intents, 1)
        self.assertEqual([event.kind for event in events].count("terminal"), 1)

    def test_timeout_is_not_success(self) -> None:
        events: list[RunnerEvent] = []
        request = replace(self.request, timeout=1)
        attempt = FakeRunner(duration=2).start(request, events.append)
        result = attempt.wait()
        self.assertEqual(result.outcome, "timed_out")
        self.assertEqual(result.error_category, "timeout")
        self.assertTrue(result.cleanup_confirmed)

    def test_unknown_never_emits_success(self) -> None:
        events: list[RunnerEvent] = []
        attempt = FakeRunner(outcome="unknown").start(self.request, events.append)
        result = attempt.wait()
        self.assertEqual(result.outcome, "unknown")
        self.assertNotIn("terminal", [event.kind for event in events])
        self.assertEqual([event.kind for event in events].count("observation"), 1)
        self.assertTrue(all(project_legacy_event(event) is None for event in events))

    def test_namespace_mismatch_rejected(self) -> None:
        runner = FakeRunner()
        for session in (
            SessionRef("codex", str(self.workspace), "thread-1", None),
            SessionRef("fake", str(self.workspace / "other"), "session-1", None),
        ):
            with self.subTest(session=session), self.assertRaises(ValueError):
                runner.start(replace(self.request, resume=session), lambda event: None)
        self.assertEqual(runner.start_count, 0)
        with self.assertRaises(ValueError):
            runner.start(
                replace(self.request, snapshot=replace(self.request.snapshot, runner="codex")),
                lambda event: None,
            )
        self.assertEqual(runner.start_count, 0)

    def test_registry_rejects_unknown_runner(self) -> None:
        with self.assertRaisesRegex(ValueError, "Unknown runner"):
            get_runner("does-not-exist")

    def test_event_projection_filters_unknown_payload(self) -> None:
        for kind in ("observation", "terminal", "interaction_required", "future"):
            with self.subTest(kind=kind):
                event = RunnerEvent(
                    self.request.ref,
                    "concept",
                    1,
                    "2026-12-07T00:00:00+00:00",
                    kind,
                    {"raw": "private provider data", "ok": True},
                )
                self.assertIsNone(project_legacy_event(event))
        event = RunnerEvent(
            self.request.ref,
            "concept",
            2,
            "2026-12-07T00:00:00+00:00",
            "output",
            {"text": "safe output", "raw": "private provider data"},
        )
        self.assertEqual(project_legacy_event(event), {"kind": "line", "text": "safe output"})

    def test_snapshot_copies_provenance(self) -> None:
        provenance = {"runner": "workflow"}
        snapshot = replace(self.request.snapshot, resolved_from=provenance)
        provenance["runner"] = "mutated"
        self.assertEqual(snapshot.resolved_from["runner"], "workflow")
        with self.assertRaises(TypeError):
            snapshot.resolved_from["runner"] = "mutated"  # type: ignore[index]

    def test_events_are_scoped_ordered_and_versioned(self) -> None:
        events: list[RunnerEvent] = []
        FakeRunner().start(self.request, events.append).wait()
        self.assertEqual([event.sequence for event in events], [1])
        self.assertEqual(events[0].ref, self.request.ref)
        self.assertEqual(events[0].step_id, "concept")
        self.assertEqual(events[0].schema_version, 1)
        self.assertTrue(events[0].timestamp.endswith("+00:00"))

    def test_nested_event_and_result_payloads_are_immutable(self) -> None:
        source = {"nested": {"items": ["original"]}}
        event = RunnerEvent(
            self.request.ref, "concept", 1, "2026-12-07T00:00:00+00:00", "observation", source
        )
        result = RunnerResult("unknown", None, None, None, True, (source,))
        source["nested"]["items"].append("mutated")
        self.assertEqual(event.payload["nested"]["items"], ("original",))
        self.assertEqual(result.observations[0]["nested"]["items"], ("original",))
        with self.assertRaises(TypeError):
            event.payload["nested"]["items"] = ()

    def test_fake_delivery_failure_cannot_authorize_success(self) -> None:
        def broken(event: RunnerEvent) -> None:
            raise RuntimeError("observer unavailable")

        attempt = FakeRunner().start(self.request, broken)
        result = attempt.wait()
        self.assertEqual(result.outcome, "unknown")
        self.assertEqual(result.error_category, "observer_error")
        self.assertIs(attempt.wait(), result)

    def test_fake_unconfirmed_cleanup_is_not_terminal_success(self) -> None:
        events: list[RunnerEvent] = []
        result = FakeRunner(cleanup_confirmed=False).start(self.request, events.append).wait()
        self.assertEqual(result.outcome, "unknown")
        self.assertNotIn("terminal", [event.kind for event in events])

    def test_legacy_line_projection_preserves_safe_text_only(self) -> None:
        event = RunnerEvent(
            self.request.ref,
            "concept",
            1,
            "2026-12-07T00:00:00+00:00",
            "line",
            {"text": "hello", "raw": "private"},
        )
        self.assertEqual(project_legacy_event(event), {"kind": "line", "text": "hello"})

    def test_run_control_delivers_one_cancel_to_new_runner(self) -> None:
        for before in (False, True):
            with self.subTest(stop_requested_before_binding=before):
                control = oc.RunControl()
                cancel = mock.Mock()
                if before:
                    control.request_stop()
                control.set_adapter_cancel(cancel)
                control.request_stop()
                control.request_stop()
                control.set_adapter_cancel(None)
                control.request_stop()
                cancel.assert_called_once_with()


class OpenCodePipelineEventsTests(ProjectCase):
    def test_typed_pipeline_projects_safe_events_to_legacy_callback(self):
        steps = self.workflow("typed")
        steps[0]["requires"] = ["streaming"]
        atomic_json(self.root / "workflows" / "typed.json", {"steps": steps})
        context = replace(self.context, workflow="typed")
        with self.binary.open("a", encoding="utf-8") as script:
            script.write(
                "print(json.dumps({'type': 'text', 'text': 'Visible fixture progress'}))\n"
                "print(json.dumps({'type': 'tool_use', "
                "'part': {'state': {'input': {'path': 'fixture-tool-argument'}}}}))\n"
            )
        self.task()
        sync(context)
        task_id = read_tasks_jsonl(context.tasks_file)[0]["id"]
        execution = Execution.open(context)
        assert execution is not None
        events = []
        with execution, mock.patch.object(Path, "home", return_value=self.base):
            result = execution.run_task(task_id, callback=events.append)

        self.assertTrue(result.ok, result.message)
        self.assertIn({"kind": "line", "text": "Visible fixture progress"}, events)
        self.assertIn({"kind": "session", "session_id": "ses-review"}, events)
        self.assertEqual(read_tasks_jsonl(context.tasks_file)[0]["session_id"], "ses-review")
        self.assertNotIn("fixture-tool-argument", repr(events))
        self.assertNotIn("opencode_event", [event["kind"] for event in events])


class OpenCodeAdapterTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        (self.workspace / "input.md").write_text("task input\n", encoding="utf-8")
        self.log_path = self.root / "run.log"
        self.ref = AttemptRef(
            str(self.workspace),
            str(self.workspace / "queue.jsonl"),
            "t1",
            "a1",
            None,
        )
        self.request = RunnerRequest(
            ref=self.ref,
            step_id="concept",
            workspace=self.workspace,
            message="Write the required artifact",
            inputs=(ArtifactRef("input", self.workspace / "input.md", None, True),),
            outputs=(ArtifactRef("concept", self.workspace / "concept.md", None, True),),
            snapshot=StepSnapshot(
                "planner",
                "opencode",
                "planner",
                None,
                None,
                None,
                {"runner": "fixture"},
                "s1",
            ),
            permission_refs=(),
            timeout=None,
            resume=None,
        )

    def make_child(self, name: str, body: str) -> Path:
        path = self.root / name
        path.write_text(body, encoding="utf-8")
        return path

    def test_process_evidence_precedes_session_without_changing_legacy_events(self) -> None:
        body = 'print(\'{"type": "text", "sessionID": "ses-evidence", "text": "hello"}\')\n'
        events: list[RunnerEvent] = []
        legacy: list[dict] = []
        attempt, _ = self.start_adapter(body, events, legacy=legacy)
        self.assertEqual(attempt.wait().outcome, "succeeded")

        kinds = [event.kind for event in events]
        self.assertLess(kinds.index("process"), kinds.index("session"))
        process = events[kinds.index("process")]
        self.assertIsInstance(process.payload["pid"], int)
        self.assertRegex(str(process.payload["identity"]), r"^[0-9a-f-]{36}:\d+$")
        self.assertNotIn("process", [event["kind"] for event in legacy])

    def start_adapter(
        self,
        body: str,
        typed: list[RunnerEvent],
        *,
        legacy: list[dict] | None = None,
        timeout: float | None = None,
        heartbeat: int | None = None,
        sink=None,
    ) -> tuple[object, Path]:
        child = self.make_child("fake-open-code.py", body)
        request = self.request if timeout is None else replace(self.request, timeout=timeout)
        runner = OpenCodeRunner(
            log_path=self.log_path,
            heartbeat=heartbeat,
            legacy_callback=legacy.append if legacy is not None else None,
            command_factory=lambda _request, _executable: [
                sys.executable,
                "-u",
                str(child),
            ],
        )
        callback = sink or typed.append
        return runner.start(request, callback), child

    def wait_for_file(self, path: Path) -> None:
        deadline = time.monotonic() + 5
        while not path.exists():
            if time.monotonic() >= deadline:
                self.fail(f"timed out waiting for {path}")
            time.sleep(0.05)

    def assert_pid_gone(self, pid: int) -> None:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            time.sleep(0.05)
        self.fail(f"process {pid} survived cleanup")

    def test_opencode_adapter_preserves_legacy_events(self) -> None:
        body = r"""
import json
print(json.dumps({"type": "text", "text": "hello typed", "sessionID": "ses-legacy"}), flush=True)
print("plain legacy", flush=True)
print(json.dumps({"type": "event", "sessionID": "ses-legacy", "part": {"id": "p1"}}), flush=True)
"""
        typed: list[RunnerEvent] = []
        legacy: list[dict] = []
        attempt, _ = self.start_adapter(body, typed, legacy=legacy)

        result = attempt.wait()

        self.assertEqual(result.outcome, "succeeded")
        self.assertEqual(result.return_code, 0)
        self.assertTrue(result.cleanup_confirmed)
        self.assertEqual(result.session.runner, "opencode")
        self.assertEqual(result.session.native_id, "ses-legacy")
        legacy_kinds = [event["kind"] for event in legacy]
        self.assertIn("command", legacy_kinds)
        self.assertIn("session", legacy_kinds)
        self.assertIn("line", legacy_kinds)
        self.assertIn("opencode_event", legacy_kinds)
        self.assertEqual(legacy[legacy_kinds.index("session")]["session_id"], "ses-legacy")
        self.assertEqual(legacy[legacy_kinds.index("line")]["text"], "plain legacy")
        raw_events = [event for event in legacy if event["kind"] == "opencode_event"]
        self.assertEqual(raw_events[0]["event"]["type"], "text")
        self.assertTrue(
            any(
                event.kind == "output" and event.payload.get("text") == "hello typed"
                for event in typed
            )
        )
        self.assertFalse(any("event" in event.payload for event in typed))
        self.assertEqual([event.kind for event in typed].count("terminal"), 1)

    def test_opencode_error_event_beats_zero_exit(self) -> None:
        body = r"""
import json
print(json.dumps({"type": "error", "error": {"name": "ProviderError", "data": {"message": "rate limited"}}}), flush=True)
"""
        typed: list[RunnerEvent] = []
        attempt, _ = self.start_adapter(body, typed)

        result = attempt.wait()

        self.assertEqual(result.outcome, "failed")
        self.assertEqual(result.error_category, "provider_error")
        self.assertEqual(result.return_code, 0)
        self.assertTrue(result.cleanup_confirmed)
        self.assertTrue(
            any(
                event.kind == "error" and "provider error" in str(event.payload.get("text"))
                for event in typed
            )
        )
        self.assertEqual([event.kind for event in typed].count("terminal"), 1)

    def test_opencode_cancel_reaps_group(self) -> None:
        pid_file = self.root / "pids.txt"
        body = f"""import json, os, subprocess, sys, time
from pathlib import Path
pid = os.getpid()
grandchild = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
Path({str(pid_file)!r}).write_text(str(pid) + " " + str(grandchild.pid))
print(json.dumps({{"type": "event", "sessionID": "ses-cancel"}}), flush=True)
time.sleep(60)
"""
        typed: list[RunnerEvent] = []
        observed = threading.Event()

        def session_observer(event: RunnerEvent) -> None:
            typed.append(event)
            if event.kind == "session":
                observed.set()

        attempt, _ = self.start_adapter(body, typed, sink=session_observer)
        self.addCleanup(attempt.close)
        self.assertTrue(observed.wait(5))

        attempt.cancel()
        attempt.cancel()
        result = attempt.wait()

        self.assertEqual(result.outcome, "cancelled")
        self.assertTrue(result.cleanup_confirmed)
        self.assertEqual(result.session.native_id, "ses-cancel")
        parent_pid, grandchild_pid = (int(value) for value in pid_file.read_text().split())
        self.assert_pid_gone(parent_pid)
        self.assert_pid_gone(grandchild_pid)
        self.assertEqual([event.kind for event in typed].count("terminal"), 1)

    def test_opencode_timeout_keeps_reason(self) -> None:
        pid_file = self.root / "timeout-pid.txt"
        body = f"""import json, os, time
from pathlib import Path
Path({str(pid_file)!r}).write_text(str(os.getpid()))
print(json.dumps({{"type": "event", "sessionID": "ses-timeout"}}), flush=True)
time.sleep(60)
"""
        typed: list[RunnerEvent] = []
        attempt, _ = self.start_adapter(body, typed, timeout=1)

        result = attempt.wait()

        self.assertEqual(result.outcome, "timed_out")
        self.assertEqual(result.error_category, "timeout")
        self.assertTrue(result.cleanup_confirmed)
        self.assertNotEqual(result.return_code, 0)
        self.assertEqual(result.session.native_id, "ses-timeout")
        self.assert_pid_gone(int(pid_file.read_text()))
        self.assertEqual([event.kind for event in typed].count("terminal"), 1)

    def test_callback_error_cleans_up(self) -> None:
        pid_file = self.root / "callback-pid.txt"
        body = f"""import json, os, time
from pathlib import Path
Path({str(pid_file)!r}).write_text(str(os.getpid()))
print(json.dumps({{"type": "event", "sessionID": "ses-callback"}}), flush=True)
time.sleep(60)
"""
        typed: list[RunnerEvent] = []

        def failing_sink(event: RunnerEvent) -> None:
            typed.append(event)
            if event.kind == "observation":
                raise RuntimeError("observer unavailable")

        attempt, _ = self.start_adapter(body, typed, sink=failing_sink)
        self.wait_for_file(pid_file)

        result = attempt.wait()

        self.assertEqual(result.outcome, "unknown")
        self.assertEqual(result.error_category, "observer_error")
        self.assertTrue(result.cleanup_confirmed)
        self.assert_pid_gone(int(pid_file.read_text()))
        self.assertNotIn("terminal", [event.kind for event in typed])

    def test_terminal_callback_error_is_isolated(self) -> None:
        body = r"""
import json
print(json.dumps({"type": "event", "sessionID": "ses-terminal"}), flush=True)
"""
        typed: list[RunnerEvent] = []

        def terminal_sink(event: RunnerEvent) -> None:
            if event.kind == "terminal":
                raise RuntimeError("terminal observer unavailable")
            typed.append(event)

        attempt, _ = self.start_adapter(body, typed, sink=terminal_sink)

        result = attempt.wait()

        self.assertEqual(result.outcome, "unknown")
        self.assertEqual(result.error_category, "observer_error")
        self.assertTrue(result.cleanup_confirmed)
        self.assertEqual(result.session.native_id, "ses-terminal")
        self.assertNotIn("terminal", [event.kind for event in typed])

    def test_heartbeat_callback_error_cleans_up(self) -> None:
        pid_file = self.root / "heartbeat-callback-pid.txt"
        body = f"""import json, os, time
from pathlib import Path
Path({str(pid_file)!r}).write_text(str(os.getpid()))
print(json.dumps({{"type": "event", "sessionID": "ses-heartbeat"}}), flush=True)
time.sleep(60)
"""
        typed: list[RunnerEvent] = []

        def failing_heartbeat_sink(event: RunnerEvent) -> None:
            typed.append(event)
            if event.kind == "diagnostic":
                raise RuntimeError("heartbeat observer unavailable")

        attempt, _ = self.start_adapter(body, typed, heartbeat=1, sink=failing_heartbeat_sink)
        self.wait_for_file(pid_file)

        result = attempt.wait()

        self.assertEqual(result.outcome, "unknown")
        self.assertEqual(result.error_category, "observer_error")
        self.assertTrue(result.cleanup_confirmed)
        self.assert_pid_gone(int(pid_file.read_text()))
        self.assertNotIn("terminal", [event.kind for event in typed])

    def test_late_cancel_and_close_are_idempotent(self) -> None:
        body = r"""
import json
print(json.dumps({"type": "event", "sessionID": "ses-done"}), flush=True)
"""
        typed: list[RunnerEvent] = []
        attempt, _ = self.start_adapter(body, typed)

        first = attempt.wait()
        attempt.cancel()
        attempt.close()
        attempt.close()

        self.assertIs(attempt.wait(), first)
        self.assertEqual(first.outcome, "succeeded")
        self.assertEqual([event.kind for event in typed].count("terminal"), 1)

    def test_fractional_timeout_is_not_rounded_up(self) -> None:
        events: list[RunnerEvent] = []
        attempt, _ = self.start_adapter("import time; time.sleep(0.3)", events, timeout=0.1)
        self.assertEqual(attempt.wait().outcome, "timed_out")

    def test_zero_exit_after_cancel_is_not_success(self) -> None:
        ready = threading.Event()
        events: list[RunnerEvent] = []

        def observe(event: RunnerEvent) -> None:
            events.append(event)
            if event.kind == "session":
                ready.set()

        attempt, _ = self.start_adapter(
            "import json, signal, sys, time\n"
            "signal.signal(signal.SIGTERM, lambda *args: sys.exit(0))\n"
            "print(json.dumps({'type':'event','sessionID':'ses-ready'}), flush=True)\n"
            "time.sleep(60)\n",
            events,
            sink=observe,
        )
        self.addCleanup(attempt.close)
        self.assertTrue(ready.wait(5))
        attempt.cancel()
        result = attempt.wait()
        self.assertEqual(result.return_code, 0)
        self.assertEqual(result.outcome, "cancelled")

    def test_late_cancel_does_not_replace_natural_failure(self) -> None:
        ready = threading.Event()
        release = threading.Event()
        events: list[RunnerEvent] = []

        def observe(event: RunnerEvent) -> None:
            events.append(event)
            if event.kind == "session":
                ready.set()
                release.wait(5)

        attempt, _ = self.start_adapter(
            "import json, sys\n"
            "print(json.dumps({'type':'event','sessionID':'ses-exited'}), flush=True)\n"
            "sys.exit(7)\n",
            events,
            sink=observe,
        )
        self.addCleanup(attempt.close)
        self.addCleanup(release.set)
        self.assertTrue(ready.wait(5))
        deadline = time.monotonic() + 5
        while attempt._control.process_running() and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertFalse(attempt._control.process_running())
        attempt.cancel()
        release.set()
        result = attempt.wait()
        self.assertEqual(result.outcome, "failed")
        self.assertEqual(result.return_code, 7)

    def test_timeout_after_native_exit_does_not_replace_success(self) -> None:
        ready = threading.Event()
        release = threading.Event()
        events: list[RunnerEvent] = []

        def observe(event: RunnerEvent) -> None:
            events.append(event)
            if event.kind == "session":
                ready.set()
                release.wait(5)

        attempt, _ = self.start_adapter(
            "import json\nprint(json.dumps({'type':'event','sessionID':'ses-exited'}), flush=True)\n",
            events,
            sink=observe,
            timeout=0.2,
        )
        self.addCleanup(attempt.close)
        self.addCleanup(release.set)
        self.assertTrue(ready.wait(5))
        time.sleep(0.3)
        release.set()
        self.assertEqual(attempt.wait().outcome, "succeeded")

    def test_unknown_cleanup_is_an_observation(self) -> None:
        events: list[RunnerEvent] = []
        with mock.patch.object(oc.RunControl, "cleanup_confirmed", return_value=False):
            attempt, _ = self.start_adapter("print('finished')", events)
            result = attempt.wait()
        self.assertEqual(result.outcome, "unknown")
        self.assertNotIn("terminal", [event.kind for event in events])

    def test_typed_lane_and_default_log_withhold_untrusted_metadata(self) -> None:
        events: list[RunnerEvent] = []
        legacy: list[dict] = []
        self.request = replace(self.request, message="PRIVATE_PROMPT_SENTINEL")
        body = (
            "import json\nprint('PRIVATE_STDOUT_SENTINEL')\n"
            "print(json.dumps({'type':'PRIVATE_TYPE_SENTINEL','sessionID':'PRIVATE_SESSION_SENTINEL'}))\n"
            "print(json.dumps({'type':'error','error':{'message':'PRIVATE_PROVIDER_SENTINEL'}}))\n"
        )
        attempt, _ = self.start_adapter(body, events, legacy=legacy)
        result = attempt.wait()
        typed = repr([(event.kind, dict(event.payload)) for event in events]) + repr(result)
        log = self.log_path.read_text()
        for sentinel in ("STDOUT", "TYPE", "SESSION", "PROVIDER", "PROMPT"):
            secret = f"PRIVATE_{sentinel}_SENTINEL"
            self.assertNotIn(secret, typed)
            self.assertNotIn(secret, log)
        self.assertIn("PRIVATE_STDOUT_SENTINEL", repr(legacy))
        self.assertIn("PRIVATE_PROVIDER_SENTINEL", repr(legacy))
        self.assertEqual(result.outcome, "failed")

    def test_callback_exception_text_is_withheld(self) -> None:
        events: list[RunnerEvent] = []

        def broken(event: RunnerEvent) -> None:
            events.append(event)
            if event.kind == "session":
                raise RuntimeError("PRIVATE_CALLBACK_SENTINEL")

        attempt, _ = self.start_adapter(
            "import json\nprint(json.dumps({'type':'event','sessionID':'ses-safe'}))",
            events,
            sink=broken,
        )
        self.assertNotIn("PRIVATE_CALLBACK_SENTINEL", repr(attempt.wait()))

    def test_native_part_text_is_projected(self) -> None:
        events: list[RunnerEvent] = []
        attempt, _ = self.start_adapter(
            "import json\nprint(json.dumps({'type':'text','part':{'text':'native reply'}}))",
            events,
        )
        self.assertEqual(attempt.wait().outcome, "succeeded")
        self.assertTrue(
            any(
                event.kind == "output" and event.payload.get("text") == "native reply"
                for event in events
            )
        )

    def test_heartbeat_base_exception_cleans_up(self) -> None:
        events: list[RunnerEvent] = []

        def broken(event: RunnerEvent) -> None:
            if event.kind == "diagnostic":
                raise SystemExit("observer exited")
            events.append(event)

        attempt, _ = self.start_adapter(
            "import time; time.sleep(1.2)", events, heartbeat=1, sink=broken
        )
        self.addCleanup(attempt.close)
        result = attempt.wait()
        self.assertEqual(result.outcome, "unknown")
        self.assertEqual(result.error_category, "observer_error")
        self.assertTrue(result.cleanup_confirmed)

    def test_slow_heartbeat_observer_settles_before_wait(self) -> None:
        events: list[RunnerEvent] = []
        entered = threading.Event()
        release = threading.Event()
        returned = threading.Event()
        results = []

        def broken(event: RunnerEvent) -> None:
            events.append(event)
            if event.kind == "diagnostic":
                entered.set()
                release.wait(5)
                raise RuntimeError("heartbeat unavailable")

        attempt, _ = self.start_adapter(
            "import time; time.sleep(1.2)", events, heartbeat=1, sink=broken
        )
        self.addCleanup(attempt.close)
        self.addCleanup(release.set)
        self.assertTrue(entered.wait(5))

        def wait() -> None:
            results.append(attempt.wait())
            returned.set()

        waiter = threading.Thread(target=wait)
        waiter.start()
        self.assertFalse(returned.wait(1.5), "wait returned with an unsettled observer")
        release.set()
        waiter.join(5)
        self.assertTrue(returned.is_set())
        self.assertEqual(results[0].outcome, "unknown")

    def test_context_rejects_foreign_workspace_and_queue(self) -> None:
        context = RuntimeContext(
            "p", self.workspace, Path(self.ref.queue), self.root / "runs", self.root / "config"
        )
        runner = OpenCodeRunner(context, log_path=self.log_path)
        for ref in (
            replace(self.ref, workspace=str(self.root)),
            replace(self.ref, queue=str(self.root / "other.jsonl")),
        ):
            with self.subTest(ref=ref), self.assertRaises(ValueError):
                runner.preflight(replace(self.request, ref=ref, workspace=Path(ref.workspace)))
        self.assertFalse((self.root / "runs").exists())
        for session in (
            SessionRef("codex", self.ref.workspace, "thread1", None),
            SessionRef("opencode", self.ref.workspace, "PRIVATE_SESSION", None),
        ):
            with self.subTest(session=session), self.assertRaises(ValueError):
                runner.inspect(self.ref, session)

    def test_command_titles_are_scoped_by_workspace_and_queue(self) -> None:
        first = oc.build_opencode_command(self.request, "opencode")
        other = replace(self.request, ref=replace(self.ref, queue=str(self.root / "other.jsonl")))
        second = oc.build_opencode_command(other, "opencode")
        title = first[first.index("--title") + 1]
        self.assertTrue(title.startswith("flowforge:"))
        self.assertNotEqual(title, second[second.index("--title") + 1])

    def test_registry_binds_selected_context_without_mutating_probe(self) -> None:
        binary = self.make_child("native-fixture", "#!/usr/bin/env python3\nprint('done')\n")
        binary.chmod(0o700)
        context = RuntimeContext(
            "p",
            self.workspace,
            Path(self.ref.queue),
            self.root / "runs",
            self.root / "config",
            opencode=str(binary),
        )
        runner = get_runner("opencode", context=context)
        self.assertTrue(runner.probe(context).available)
        self.assertTrue(runner.preflight(self.request).available)
        attempt = runner.start(self.request, lambda event: None)
        self.addCleanup(attempt.close)
        self.assertEqual(attempt.wait().outcome, "succeeded")

    def test_failed_spawn_confirms_no_child_and_safe_reason(self) -> None:
        events: list[RunnerEvent] = []
        with mock.patch.object(oc.subprocess, "Popen", side_effect=OSError("PRIVATE_SPAWN")):
            attempt, _ = self.start_adapter("pass", events)
            result = attempt.wait()
        self.assertTrue(result.cleanup_confirmed)
        self.assertEqual(result.outcome, "failed")
        self.assertEqual(result.error_category, "spawn_error")
        self.assertNotIn("PRIVATE_SPAWN", repr(result))

    def test_detaching_control_does_not_fabricate_reap_evidence(self) -> None:
        control = oc.RunControl()
        proc = mock.Mock()
        proc.pid = 123
        proc.poll.return_value = None
        control.set_active_proc(proc)
        control.set_active_proc(None)
        self.assertFalse(control.cleanup_confirmed())

    def test_timeout_cleans_descendants_after_native_parent_exits(self) -> None:
        events: list[RunnerEvent] = []
        pid_file = self.root / "orphan.pid"
        body = (
            "import subprocess, sys\n"
            "from pathlib import Path\n"
            "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(1)'])\n"
            f"Path({str(pid_file)!r}).write_text(str(child.pid))\n"
        )
        attempt, _ = self.start_adapter(body, events, timeout=0.1)
        self.addCleanup(attempt.close)
        result = attempt.wait()
        self.assertEqual(result.outcome, "timed_out")
        self.assertTrue(result.cleanup_confirmed)
        self.assert_pid_gone(int(pid_file.read_text()))

    def test_wait_failure_does_not_confirm_cleanup(self) -> None:
        events: list[RunnerEvent] = []
        real_popen = oc.subprocess.Popen

        def spawn(*args, **kwargs):
            proc = real_popen(*args, **kwargs)
            original_wait = proc.wait
            self.addCleanup(lambda: original_wait(timeout=5))
            proc.wait = mock.Mock(side_effect=OSError("wait unavailable"))
            return proc

        with mock.patch.object(oc.subprocess, "Popen", side_effect=spawn):
            attempt, _ = self.start_adapter("print('done')", events)
            result = attempt.wait()
        self.assertFalse(result.cleanup_confirmed)
        self.assertEqual(result.outcome, "unknown")
        self.assertNotIn("terminal", [event.kind for event in events])

    def test_concurrent_sink_delivery_remains_in_sequence(self) -> None:
        entered = threading.Event()
        release = threading.Event()
        attempted = threading.Event()
        delivered = threading.Event()
        events: list[RunnerEvent] = []
        original_emit = oc.OpenCodeAttempt._emit

        def note_emit(owner, kind, payload):
            if kind == "diagnostic":
                attempted.set()
            return original_emit(owner, kind, payload)

        def observer(event: RunnerEvent) -> None:
            if event.kind == "session":
                entered.set()
                release.wait(5)
            if event.kind == "diagnostic":
                delivered.set()
            events.append(event)

        with mock.patch.object(oc.OpenCodeAttempt, "_emit", new=note_emit):
            attempt, _ = self.start_adapter(
                "import json, time\n"
                "print(json.dumps({'type':'event','sessionID':'ses-ordered'}), flush=True)\n"
                "time.sleep(3)\n",
                events,
                sink=observer,
                heartbeat=1,
            )
            self.addCleanup(attempt.close)
            self.addCleanup(release.set)
            self.assertTrue(entered.wait(5))
            self.assertTrue(attempted.wait(5))
            self.assertFalse(delivered.wait(0.1), "concurrent event overtook an earlier delivery")
            release.set()
            self.assertEqual(attempt.wait().outcome, "succeeded")
        sequences = [event.sequence for event in events]
        self.assertEqual(sequences, sorted(sequences))
        self.assertIn("diagnostic", [event.kind for event in events])


if __name__ == "__main__":
    unittest.main()
