"""Offline Codex App Server adapter tests using pinned 0.174.0 fixtures."""

from __future__ import annotations

import hashlib
import json
import sys
import time
import unittest
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock

from tests import _bootstrap  # noqa: F401

# isort: split

from flowforge_codex import (
    CodexRunner,
    SubprocessCodexProcessFactory,
    classify_server_request,
    decode_message,
    encode_message,
)
from flowforge_runners import (
    ArtifactRef,
    AttemptRef,
    RunnerEvent,
    RunnerRequest,
    SessionRef,
    StepSnapshot,
)
from tests.support.runners import FakeCodexProcess, FakeCodexProcessFactory, load_codex_fixture

FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures" / "codex" / "0.174.0"
CODEX_HOME = Path("/tmp/flowforge-codex-home")


def fixture_runner(
    name: str,
    *,
    request_stages: Mapping[int, tuple[int, ...]] | None = None,
    runner_kwargs: Mapping[str, Any] | None = None,
    **kwargs: Any,
) -> tuple[CodexRunner, FakeCodexProcessFactory]:
    transcript = load_codex_fixture(FIXTURE_DIR / f"{name}.jsonl", WORKSPACE, CODEX_HOME)
    factory = FakeCodexProcessFactory(transcript, request_stages=request_stages, **kwargs)
    context = SimpleNamespace(codex="/fixture/codex", codex_home=CODEX_HOME)
    values = dict(runner_kwargs or {})
    values.setdefault("interrupt_grace_seconds", 0.01)
    return CodexRunner(context=context, process_factory=factory, **values), factory


class CodexAdapterTests(unittest.TestCase):
    def setUp(self) -> None:
        global WORKSPACE
        WORKSPACE = Path(self.id().replace(".", "-") + "-workspace").resolve()
        WORKSPACE.mkdir(exist_ok=True)
        self.addCleanup(WORKSPACE.rmdir)
        global CODEX_HOME
        CODEX_HOME = WORKSPACE / "codex-home"
        CODEX_HOME.mkdir(exist_ok=True)
        self.addCleanup(CODEX_HOME.rmdir)
        self.workspace = WORKSPACE
        self.request = self.make_request()

    def make_request(self, **changes: Any) -> RunnerRequest:
        values: dict[str, Any] = {
            "ref": AttemptRef(
                str(self.workspace), str(self.workspace / "queue.jsonl"), "t1", "a1", None
            ),
            "step_id": "concept",
            "workspace": self.workspace,
            "message": "Write the required artifact",
            "inputs": (),
            "outputs": (ArtifactRef("concept", self.workspace / "concept.md", None, True),),
            "snapshot": StepSnapshot(
                "planner", "codex", "runtime", None, None, None, {"runner": "codex"}, "s1"
            ),
            "permission_refs": (),
            "timeout": 2,
            "resume": None,
        }
        values.update(changes)
        return RunnerRequest(**values)

    def test_initialize_before_thread(self) -> None:
        runner, factory = fixture_runner("success")
        events: list[RunnerEvent] = []
        result = runner.start(self.request, events.append).wait()
        process = factory.processes[0]
        methods = [message["method"] for message in process.sent if "method" in message]
        self.assertEqual(result.outcome, "succeeded")
        self.assertEqual(process.argv, ["/fixture/codex", "app-server", "--stdio"])
        self.assertLess(methods.index("initialize"), methods.index("thread/start"))
        self.assertLess(methods.index("thread/start"), methods.index("turn/start"))
        self.assertEqual(methods.count("thread/start"), 1)
        self.assertEqual(methods.count("turn/start"), 1)
        self.assertIn("initialized", methods)

    def test_turn_input_carries_pipeline_artifact_path(self) -> None:
        source = self.workspace / 'previous "plan".md'
        source.write_text("private fixture content")
        self.addCleanup(source.unlink)
        request = replace(self.request, inputs=(ArtifactRef("plan", source, None, True),))
        runner, factory = fixture_runner("success")
        self.assertEqual(runner.start(request, lambda _: None).wait().outcome, "succeeded")
        turn = next(
            item for item in factory.processes[0].sent if item.get("method") == "turn/start"
        )
        self.assertIn(json.dumps(str(source)), turn["params"]["input"][0]["text"])
        self.assertNotIn("private fixture content", repr(turn))

    def test_correlated_out_of_order_responses(self) -> None:
        transcript = load_codex_fixture(FIXTURE_DIR / "success.jsonl", WORKSPACE, CODEX_HOME)
        unrelated = {"id": 99, "result": {"unexpected": True}}
        transcript.insert(3, unrelated)
        factory = FakeCodexProcessFactory(transcript, request_stages={3: (3, 2, 4, 5)})
        runner = CodexRunner(
            context=SimpleNamespace(codex="/fixture/codex", codex_home=CODEX_HOME),
            process_factory=factory,
        )
        result = runner.start(self.request, lambda _: None).wait()
        self.assertEqual(result.outcome, "succeeded")
        self.assertEqual(result.session, SessionRef("codex", str(WORKSPACE), "thread-1", "turn-1"))

    def test_early_turn_events_wait_for_correlated_response(self) -> None:
        runner, _ = fixture_runner("success", request_stages={3: (3, 4, 2)})
        events: list[RunnerEvent] = []
        result = runner.start(self.request, events.append).wait()
        self.assertEqual(result.outcome, "succeeded")
        self.assertIn("output", [event.kind for event in events])

    def test_invalid_turn_response_cannot_authorize_success(self) -> None:
        for invalid in ({"id": 3.0}, {"error": {"code": -1, "message": "invalid"}}):
            with self.subTest(invalid=invalid):
                transcript = load_codex_fixture(
                    FIXTURE_DIR / "success.jsonl", WORKSPACE, CODEX_HOME
                )
                transcript[2] = {**transcript[2], **invalid}
                factory = FakeCodexProcessFactory(transcript)
                runner = CodexRunner(
                    context=SimpleNamespace(codex="/fixture/codex", codex_home=CODEX_HOME),
                    process_factory=factory,
                )
                result = runner.start(self.request, lambda _: None).wait()
                self.assertEqual(result.outcome, "unknown")
                self.assertEqual(result.error_category, "protocol_error")

    def test_full_access_sandbox_stops_before_turn(self) -> None:
        transcript = load_codex_fixture(FIXTURE_DIR / "success.jsonl", WORKSPACE, CODEX_HOME)
        transcript[1]["result"]["sandbox"] = {"type": "dangerFullAccess"}
        factory = FakeCodexProcessFactory(transcript)
        runner = CodexRunner(
            context=SimpleNamespace(codex="/fixture/codex", codex_home=CODEX_HOME),
            process_factory=factory,
        )
        result = runner.start(self.request, lambda _: None).wait()
        self.assertEqual(result.error_category, "protocol_unverified")
        self.assertNotIn("turn/start", [entry.get("method") for entry in factory.processes[0].sent])

    def test_session_saved_before_turn_output(self) -> None:
        runner, _ = fixture_runner("success")
        events: list[RunnerEvent] = []
        result = runner.start(self.request, events.append).wait()
        self.assertEqual(result.outcome, "succeeded")
        self.assertLess(
            [e.kind for e in events].index("session"), [e.kind for e in events].index("output")
        )
        sessions = [event for event in events if event.kind == "session"]
        self.assertEqual([e.payload.get("session_id") for e in sessions], ["thread-1", "thread-1"])
        self.assertEqual(sessions[-1].payload.get("turn_id"), "turn-1")

    def test_unknown_notification_is_ignored_safely(self) -> None:
        transcript = load_codex_fixture(FIXTURE_DIR / "success.jsonl", WORKSPACE, CODEX_HOME)
        transcript.insert(3, {"method": "future/notification", "params": {"opaque": "value"}})
        factory = FakeCodexProcessFactory(transcript, request_stages={3: (3, 2, 4, 5)})
        runner = CodexRunner(
            context=SimpleNamespace(codex="/fixture/codex", codex_home=CODEX_HOME),
            process_factory=factory,
        )
        events: list[RunnerEvent] = []
        result = runner.start(self.request, events.append).wait()
        self.assertEqual(result.outcome, "succeeded")
        self.assertNotIn("opaque", [event.payload for event in events])

    def test_malformed_json_fails_closed(self) -> None:
        factory = FakeCodexProcessFactory(["not-json"], request_stages={1: (0,)})
        runner = CodexRunner(
            context=SimpleNamespace(codex="/fixture/codex", codex_home=CODEX_HOME),
            process_factory=factory,
        )
        result = runner.start(self.request, lambda _: None).wait()
        self.assertEqual(result.outcome, "failed")
        self.assertEqual(result.error_category, "protocol_error")
        self.assertTrue(result.cleanup_confirmed)

    def test_partial_line_and_stderr_do_not_deadlock(self) -> None:
        transcript = load_codex_fixture(FIXTURE_DIR / "success.jsonl", WORKSPACE, CODEX_HOME)

        class PartialProcess(FakeCodexProcess):
            def __init__(self) -> None:
                super().__init__(transcript, request_stages={3: (2,)})
                self.reads = 0

            def read_line(self, timeout: float) -> str | None:
                self.reads += 1
                if self.reads == 1:
                    return "partial without newline"
                return None

        class PartialFactory:
            processes: list[PartialProcess] = []

            def spawn(self, argv: list[str], cwd: Path, env: Mapping[str, str]) -> PartialProcess:
                process = PartialProcess()
                process.argv = list(argv)
                process.cwd = str(cwd)
                process.env = dict(env)
                self.processes.append(process)
                return process

        factory = PartialFactory()
        runner = CodexRunner(
            context=SimpleNamespace(codex="/fixture/codex", codex_home=CODEX_HOME),
            process_factory=factory,
        )
        result = runner.start(self.request, lambda _: None).wait()
        self.assertEqual(result.outcome, "failed")
        self.assertEqual(result.error_category, "protocol_error")
        self.assertTrue(result.cleanup_confirmed)
        self.assertEqual(factory.processes[0].closed, True)

    def test_auth_failure_maps_to_failed(self) -> None:
        transcript = load_codex_fixture(FIXTURE_DIR / "success.jsonl", WORKSPACE, CODEX_HOME)
        auth_error = {
            "method": "error",
            "params": {
                "error": {"message": "secret-detail", "codexErrorInfo": "unauthorized"},
                "threadId": "thread-1",
                "turnId": "turn-1",
                "willRetry": False,
            },
        }
        factory = FakeCodexProcessFactory(transcript + [auth_error], request_stages={3: (2, 5)})
        runner = CodexRunner(
            context=SimpleNamespace(codex="/fixture/codex", codex_home=CODEX_HOME),
            process_factory=factory,
        )
        events: list[RunnerEvent] = []
        result = runner.start(self.request, events.append).wait()
        self.assertEqual(result.outcome, "failed")
        self.assertEqual(result.error_category, "auth_failure")
        self.assertNotIn("secret-detail", repr((events, result.observations)))

    def test_lost_terminal_is_unknown_without_second_start(self) -> None:
        transcript = load_codex_fixture(FIXTURE_DIR / "success.jsonl", WORKSPACE, CODEX_HOME)
        transcript.append(None)
        factory = FakeCodexProcessFactory(transcript, request_stages={3: (2, 5)})
        runner = CodexRunner(
            context=SimpleNamespace(codex="/fixture/codex", codex_home=CODEX_HOME),
            process_factory=factory,
        )
        request = self.make_request(timeout=0.05)
        result = runner.start(request, lambda _: None).wait()
        methods = [m["method"] for m in factory.processes[0].sent if "method" in m]
        self.assertEqual(result.outcome, "unknown")
        self.assertEqual(result.error_category, "lost_terminal")
        self.assertEqual(methods.count("thread/start"), 1)
        self.assertEqual(methods.count("turn/start"), 1)

    def test_interrupt_escalates_and_reaps(self) -> None:
        runner, factory = fixture_runner(
            "interrupt", request_stages={3: (2,)}, resist_terminate=True
        )
        attempt = runner.start(self.request, lambda _: None)
        deadline = time.monotonic() + 1
        while time.monotonic() < deadline and not any(
            message.get("method") == "turn/start" for message in factory.processes[0].sent
        ):
            time.sleep(0.005)
        attempt.cancel()
        result = attempt.wait()
        process = factory.processes[0]
        self.assertEqual(result.outcome, "unknown")
        self.assertEqual(result.error_category, "lost_terminal")
        self.assertGreaterEqual(process.terminated, 1)
        self.assertGreaterEqual(process.killed, 1)
        self.assertIsNotNone(process.exited)
        methods = [message["method"] for message in process.sent if "method" in message]
        self.assertEqual(methods.count("turn/start"), 1)
        self.assertIn("turn/interrupt", methods)

    def test_callback_error_cleans_up(self) -> None:
        runner, _ = fixture_runner("success")

        def broken_sink(event: RunnerEvent) -> None:
            raise RuntimeError("observer failed")

        result = runner.start(self.request, broken_sink).wait()
        self.assertEqual(result.outcome, "unknown")
        self.assertEqual(result.error_category, "observer_error")
        self.assertTrue(result.cleanup_confirmed)

    def test_terminal_callback_error_never_returns_success(self) -> None:
        runner, _ = fixture_runner("success")

        def sink(event: RunnerEvent) -> None:
            if event.kind == "terminal":
                raise RuntimeError("terminal event was not accepted")

        result = runner.start(self.request, sink).wait()
        self.assertEqual(result.outcome, "unknown")
        self.assertEqual(result.error_category, "observer_error")

    def test_unhandled_request_never_approves(self) -> None:
        runner, factory = fixture_runner("requests", request_stages={3: (2, 3)})
        events: list[RunnerEvent] = []
        result = runner.start(self.request, events.append).wait()
        process = factory.processes[0]
        responses = [m for m in process.sent if m.get("id") == "request-1"]
        self.assertEqual(result.outcome, "unknown")
        self.assertEqual(result.error_category, "interaction_unavailable")
        self.assertEqual(len(responses), 1)
        self.assertNotIn("error", responses[0])
        self.assertEqual(responses[0]["result"], {"decision": "decline"})
        self.assertIn("interaction_required", [event.kind for event in events])

    def test_unknown_server_request_returns_protocol_error(self) -> None:
        transcript = load_codex_fixture(FIXTURE_DIR / "requests.jsonl", WORKSPACE, CODEX_HOME)
        transcript[-1] = {"id": "request-1", "method": "future/operation"}
        factory = FakeCodexProcessFactory(transcript, request_stages={3: (2, 3)})
        runner = CodexRunner(
            context=SimpleNamespace(codex="/fixture/codex", codex_home=CODEX_HOME),
            process_factory=factory,
        )
        result = runner.start(self.request, lambda _: None).wait()
        self.assertEqual(result.error_category, "protocol_error")
        responses = [m for m in factory.processes[0].sent if m.get("id") == "request-1"]
        self.assertEqual(len(responses), 1)
        self.assertEqual(responses[0]["error"]["code"], -32601)

    def test_mismatched_protocol_version_stops_before_thread_start(self) -> None:
        transcript = load_codex_fixture(FIXTURE_DIR / "success.jsonl", WORKSPACE, CODEX_HOME)
        transcript[0]["result"]["userAgent"] = "codex-cli/0.173.0 fixture"
        factory = FakeCodexProcessFactory(transcript)
        runner = CodexRunner(
            context=SimpleNamespace(codex="/fixture/codex", codex_home=CODEX_HOME),
            process_factory=factory,
        )
        result = runner.start(self.request, lambda _: None).wait()
        self.assertEqual(result.error_category, "protocol_unverified")
        methods = [entry.get("method") for entry in factory.processes[0].sent]
        self.assertNotIn("thread/start", methods)

    def test_timeout_is_bounded_and_cleaned_up(self) -> None:
        runner, factory = fixture_runner("success", request_stages={1: ()})
        request = self.make_request(timeout=0.05)
        result = runner.start(request, lambda _: None).wait()
        self.assertEqual(result.outcome, "timed_out")
        self.assertEqual(result.error_category, "timeout")
        self.assertTrue(result.cleanup_confirmed)
        self.assertTrue(factory.processes[0].closed)

    def test_deadline_after_turn_dispatch_preserves_unknown_outcome(self) -> None:
        runner, factory = fixture_runner("success", request_stages={3: (2,)})
        result = runner.start(self.make_request(timeout=0.05), lambda _: None).wait()
        self.assertEqual(result.outcome, "unknown")
        self.assertTrue(result.cleanup_confirmed)
        methods = [entry.get("method") for entry in factory.processes[0].sent]
        self.assertEqual(methods.count("turn/start"), 1)
        self.assertIn("turn/interrupt", methods)

    def test_stdio_write_deadline_reaps_nonreading_child(self) -> None:
        process = SubprocessCodexProcessFactory(close_grace_seconds=0.1).spawn(
            [sys.executable, "-c", "import time; time.sleep(20)"], self.workspace, {}
        )
        try:
            started = time.monotonic()
            with self.assertRaisesRegex(TimeoutError, "stdio write timed out"):
                process.send({"id": 1, "params": {"text": "x" * (512 * 1024)}})
            self.assertLess(time.monotonic() - started, 5)
        finally:
            process.close()
        self.assertIsNotNone(process.wait(0))

    def test_unverified_native_config_blocks_real_dispatch(self) -> None:
        runner = CodexRunner(context=SimpleNamespace(codex=sys.executable, codex_home=CODEX_HOME))
        report = runner.preflight(self.request)
        self.assertFalse(report.available)
        self.assertIn("unverified", " ".join(report.reasons))
        with self.assertRaisesRegex(RuntimeError, "unverified"):
            runner.start(self.request, lambda _: None)

    def test_static_probe_availability_is_distinct_from_verified_preflight(self) -> None:
        context: Any = SimpleNamespace(codex=sys.executable, codex_home=CODEX_HOME)
        runner = CodexRunner(context=context)
        verified_snapshot = replace(
            self.request.snapshot,
            model="fixture-model",
            instructions_digest="instructions-digest",
            config_digest="config-digest",
            resolved_from={
                "model": "native_verified",
                "instructions_digest": "native_verified",
                "config_digest": "native_verified",
            },
        )
        with mock.patch.object(
            SubprocessCodexProcessFactory,
            "spawn",
            side_effect=AssertionError("process started during preflight"),
        ):
            static_report = runner.probe(context)
            unverified_report = runner.preflight(self.request)
            verified_report = runner.preflight(replace(self.request, snapshot=verified_snapshot))

        self.assertTrue(static_report.available)
        self.assertEqual(static_report.capabilities["codex_home"].state, "supported")
        for name in ("model", "instructions", "config"):
            self.assertEqual(static_report.capabilities[name].state, "unverified")
            self.assertIn("static probe", static_report.capabilities[name].evidence)
        self.assertFalse(unverified_report.available)
        self.assertIn("unverified", " ".join(unverified_report.reasons))
        self.assertTrue(verified_report.available)
        for name in ("model", "instructions", "config"):
            self.assertEqual(verified_report.capabilities[name].state, "supported")
            self.assertIn("verified step snapshot", verified_report.capabilities[name].evidence)

    def test_injected_fixture_preflight_reports_fixture_evidence(self) -> None:
        runner, _ = fixture_runner("success")

        report = runner.preflight(self.request)

        self.assertTrue(report.available)
        for name in ("model", "instructions", "config"):
            capability = report.capabilities[name]
            self.assertEqual(capability.state, "supported")
            self.assertIn("offline", capability.evidence)
            self.assertIn("fixture", capability.evidence)
            self.assertIn("native unverified", capability.evidence)
        self.assertEqual(report.capabilities["codex_home"].state, "supported")

    def test_native_config_drift_blocks_thread_start(self) -> None:
        transcript = load_codex_fixture(FIXTURE_DIR / "success.jsonl", WORKSPACE, CODEX_HOME)
        transcript[1] = {
            "id": 2,
            "result": {"config": {"model": "changed-model"}, "origins": {}},
        }
        factory = FakeCodexProcessFactory(transcript, request_stages={1: (0,), 2: (1,)})
        runner = CodexRunner(
            context=SimpleNamespace(codex="/fixture/codex", codex_home=CODEX_HOME),
            process_factory=factory,
        )
        snapshot = replace(
            self.request.snapshot,
            config_digest="previous-digest",
            resolved_from={"config_digest": "native_verified"},
        )
        result = runner.start(replace(self.request, snapshot=snapshot), lambda _: None).wait()
        self.assertEqual(result.error_category, "native_config_drift")
        methods = [entry.get("method") for entry in factory.processes[0].sent]
        self.assertEqual(methods, ["initialize", "initialized", "config/read"])

    def test_instruction_source_drift_blocks_turn_start(self) -> None:
        source = self.workspace / "instructions.md"
        source.write_text("changed instructions")
        self.addCleanup(source.unlink)
        transcript = load_codex_fixture(FIXTURE_DIR / "success.jsonl", WORKSPACE, CODEX_HOME)
        transcript[1]["result"]["instructionSources"] = [str(source)]
        factory = FakeCodexProcessFactory(transcript)
        runner = CodexRunner(
            context=SimpleNamespace(codex="/fixture/codex", codex_home=CODEX_HOME),
            process_factory=factory,
        )
        snapshot = replace(
            self.request.snapshot,
            instructions_digest="previous-digest",
            resolved_from={"instructions_digest": "native_verified"},
        )
        result = runner.start(replace(self.request, snapshot=snapshot), lambda _: None).wait()
        self.assertEqual(result.error_category, "native_instructions_drift")
        self.assertNotIn("turn/start", [entry.get("method") for entry in factory.processes[0].sent])

    def test_native_config_inspection_is_bounded_and_safe(self) -> None:
        transcript = [
            {
                "id": 1,
                "result": {
                    "codexHome": str(CODEX_HOME),
                    "platformFamily": "unix",
                    "platformOs": "linux",
                    "userAgent": "codex-cli/0.174.0 fixture",
                },
            },
            {
                "id": 2,
                "result": {
                    "config": {"model": "fixture-model"},
                    "origins": {"model": {"source": "user"}},
                },
            },
        ]
        factory = FakeCodexProcessFactory(transcript, request_stages={1: (0,), 2: (1,)})
        runner = CodexRunner(
            context=SimpleNamespace(codex="/fixture/codex", codex_home=CODEX_HOME),
            process_factory=factory,
        )
        evidence = runner.read_native_config(timeout=0.5)
        methods = [m["method"] for m in factory.processes[0].sent if "method" in m]
        self.assertIn("initialize", methods)
        self.assertIn("config/read", methods)
        self.assertNotIn("thread/start", methods)
        self.assertNotIn("turn/start", methods)
        self.assertEqual(evidence["reported_model"], "fixture-model")
        self.assertIsNone(evidence["observed_provider_model"])
        self.assertFalse(evidence["instruction_sources_complete"])
        self.assertTrue(factory.processes[0].closed)

    def test_capability_report_separates_fixture_and_native_evidence(self) -> None:
        runner, _ = fixture_runner("success")
        report = runner.probe(SimpleNamespace(codex="/fixture/codex", codex_home=CODEX_HOME))
        self.assertTrue(report.available)
        self.assertEqual(report.version, "0.174.0")
        self.assertEqual(report.capabilities["streaming"].state, "supported")
        self.assertEqual(report.capabilities["cancel"].state, "supported")
        self.assertEqual(report.capabilities["codex_home"].state, "supported")
        for name in ("model", "instructions", "config"):
            self.assertEqual(report.capabilities[name].state, "unverified")
            self.assertIn("static probe", report.capabilities[name].evidence)
        for name in ("auth", "native_roles", "subagents", "skills", "tools", "usage"):
            self.assertEqual(report.capabilities[name].state, "unverified")

    def test_protocol_helpers_and_classification(self) -> None:
        message = {"id": 1, "method": "initialize", "params": {"clientInfo": {"name": "x"}}}
        self.assertEqual(decode_message(encode_message(message)), message)
        with self.assertRaises(ValueError):
            decode_message("[]")
        with self.assertRaises(ValueError):
            decode_message('{"id":1,"id":2}')
        self.assertEqual(
            classify_server_request("item/commandExecution/requestApproval"), "approval"
        )
        self.assertEqual(classify_server_request("item/tool/requestUserInput"), "question")
        self.assertEqual(classify_server_request("future/request"), "unknown")

    def test_manifest_matches_fixture_transcripts(self) -> None:
        manifest = json.loads((FIXTURE_DIR / "protocol-manifest.json").read_text(encoding="utf-8"))
        for name in manifest["fixtures"]:
            content = (FIXTURE_DIR / name).read_bytes()
            self.assertEqual(
                hashlib.sha256(content).hexdigest(), manifest["fixtures"][name]["sha256"]
            )


WORKSPACE = Path("/tmp/flowforge-codex-default-workspace")
