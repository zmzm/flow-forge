"""Safe, bounded tool diagnostics must never decide step success."""

import json
import os
import sys
from datetime import datetime
from unittest import mock

from tests import _bootstrap as _bootstrap

# isort: split

import flowforge_opencode as oc
import pipeline_runner as pr
from notifications.messages import LifecycleNotifier
from tests.test_pipeline import FAKE_FAIL, FAKE_HANG, FAKE_OK, PipelineIntegrationTestCase


def tool_event(error=oc.PERMISSION_REJECTION, tool="bash", **extra):
    return {
        "type": "tool_use",
        "sessionID": "ses-safe",
        "part": {"tool": tool, "state": {"status": "error", "error": error}, **extra},
    }


def event_script(events):
    return (
        "#!/usr/bin/env python3\n"
        + "\n".join("print(" + repr(json.dumps(event)) + ", flush=True)" for event in events)
        + "\n"
    )


class ToolFailureTests(PipelineIntegrationTestCase):
    def stream(self, events):
        # Large synthetic events can exceed the OS limit for a single argument.
        script = self.tmp / "tool-events.py"
        script.write_text(event_script(events), encoding="utf-8")
        return oc.run_step(
            [sys.executable, str(script)],
            cwd=self.project,
            log_path=self.tmp / "step.log",
            agent="test",
            timeout=None,
            heartbeat=None,
        )

    def test_permission_then_success_preserves_completion_and_checkpoints(self):
        self.add_task()
        script = event_script([tool_event()]) + FAKE_OK.split("\n", 1)[1]
        binary = self.make_opencode("recovered", script)
        events = []
        with mock.patch.dict(os.environ, {"OPENCODE_BIN": str(binary)}):
            result = pr.run_selected_task("t1", callback=events.append)
        self.assertTrue(result.ok)
        self.assertEqual(self.task_row()["status"], "done")
        self.assertEqual(set(self.task_row()["checkpoints"]), {"concept", "grounded", "execution"})
        self.assertFalse(any(e["kind"] == "error" for e in events))

    def run_failure(self, tail="", events=None):
        self.add_task()
        binary = self.make_opencode("failure", event_script(events or [tool_event()]) + tail)
        captured = []
        with mock.patch.dict(os.environ, {"OPENCODE_BIN": str(binary)}):
            result = pr.run_selected_task("t1", callback=captured.append)
        self.assertFalse(result.ok)
        self.assertEqual(self.task_row()["status"], "failed")
        return next(e["text"] for e in captured if e["kind"] == "error")

    def test_missing_artifact_reports_primary_reason_and_permission_context(self):
        error = self.run_failure()
        primary, context = error.split("\n\n", 1)
        self.assertEqual(
            primary,
            "Step 'Business plan' completed without creating its required output artifact.",
        )
        self.assertIn("causation not established", context)
        self.assertIn("Tool: bash; Category: permission_denied", context)
        self.assertIn("Tool execution was rejected by OpenCode permissions.", context)

    def test_non_permission_error_is_safe_and_does_not_become_provider_error(self):
        result = self.stream([tool_event("command failed: PRIVATE_TOKEN=secret")])
        self.assertEqual(result.return_code, 0)
        self.assertIsNone(oc.parse_opencode_error_from_json_events(result.events_summary))
        record = json.loads(result.events_summary.splitlines()[-1])
        self.assertEqual(record["category"], "tool_error")
        self.assertEqual(record["message"], "OpenCode reported a tool execution error.")
        self.assertNotIn("secret", result.events_summary)
        self.assertEqual(record["session_id"], "ses-safe")
        self.assertIsNotNone(datetime.fromisoformat(record["timestamp"]).tzinfo)

    def test_bounded_retention_keeps_recent_failures_and_four_field_contract(self):
        events = [tool_event(tool="read") for _ in range(100)] + [tool_event()]
        result = self.stream(events)
        rc, summary, sid, timed_out = result
        records = [json.loads(line) for line in summary.splitlines()]
        failures = [r for r in records if r.get("type") == "tool_failure"]
        self.assertEqual(len(failures), oc.MAX_TOOL_FAILURES)
        self.assertEqual(failures[-1]["tool"], "bash")
        self.assertEqual((rc, sid, timed_out), (0, "ses-safe", False))
        second = self.stream([])
        self.assertEqual(second.events_summary, "")

    def test_malformed_and_incomplete_events(self):
        for event in (
            {},
            {"type": "tool_use"},
            {"type": "tool_use", "part": []},
            {"type": "tool_use", "part": {"state": None}},
            {"type": "tool_use", "part": {"state": {"status": "completed"}}},
        ):
            self.assertIsNone(oc.tool_failure_from_event(event, None))
        incomplete = {"type": "tool_use", "part": {"state": {"status": "error"}}}
        script = "print('not json'); print('[]'); print(" + repr(json.dumps(incomplete)) + ")"
        result = oc.run_step(
            [sys.executable, "-c", script],
            cwd=self.project,
            log_path=self.tmp / "malformed.log",
            agent="test",
            timeout=None,
            heartbeat=None,
        )
        record = json.loads(result.events_summary)
        self.assertEqual(record["tool"], "unknown")
        self.assertEqual(record["category"], "tool_error")
        self.assertIsNone(record["session_id"])
        self.assertEqual(oc.format_tool_failure_context("not json\n[]\n{}"), "")

    def test_sensitive_payload_excluded_from_summary_and_notification(self):
        secret = "PRIVATE_TOKEN=do-not-publish"
        event = tool_event(secret, tool=secret, input={"command": secret, "env": secret})
        event["part"]["state"]["output"] = secret * 10000
        result = self.stream([event])
        self.assertNotIn(secret, result.events_summary)
        self.assertLess(len(result.events_summary), 500)
        error = self.run_failure(events=[event])
        self.assertNotIn(secret, error)
        self.assertIn("Tool: unknown; Category: tool_error", error)
        notifier = mock.Mock(spec=LifecycleNotifier)
        LifecycleNotifier.task_failed(notifier, {"id": "t1"}, {"message": error})
        sent = notifier._send.call_args.args[0]
        self.assertNotIn(secret, sent)
        self.assertIn("Category: tool_error", sent)
        self.assertNotIn("tool_failures", self.task_row())

    def test_provider_error_still_primary(self):
        error = self.run_failure(FAKE_FAIL.split("\n", 1)[1])
        self.assertTrue(
            error.startswith("Step 'Business plan' failed: ProviderError: rate limited")
        )
        self.assertIn("Category: permission_denied", error)

    def test_timeout_still_primary(self):
        with mock.patch.object(pr, "STEP_TIMEOUT_SEC", 1):
            error = self.run_failure(FAKE_HANG.split("\n", 1)[1])
        self.assertTrue(error.startswith("Step 'Business plan' timed out after 1s"))
        self.assertIn("Category: permission_denied", error)

    def test_exit_code_still_primary(self):
        error = self.run_failure("import sys\nsys.exit(7)\n")
        self.assertTrue(
            error.startswith("Step 'Business plan' failed: OpenCode exited with code 7")
        )
        self.assertIn("Category: permission_denied", error)

    def test_summary_renderer_does_not_trust_raw_fields(self):
        secret = "PRIVATE_TOKEN=do-not-publish"
        summary = json.dumps(
            {
                "type": "tool_failure",
                "tool": secret,
                "message": secret,
                "category": secret,
                "session_id": secret,
            }
        )
        context = oc.format_tool_failure_context(summary)
        self.assertNotIn(secret, context)
        self.assertIn("Tool: unknown; Category: tool_error", context)

    def test_permission_category_requires_known_evidence(self):
        for error in (None, {}, "permission denied", oc.PERMISSION_REJECTION + " secret"):
            record = oc.tool_failure_from_event(tool_event(error), None)
            self.assertEqual(record["category"], "tool_error")
