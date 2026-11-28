"""Telegram provider coverage. Network requests are always mocked."""

import json
import unittest
import urllib.error
from unittest import mock

from tests import _bootstrap as _bootstrap

# isort: split

from notifications import NullNotifier, SafeNotifier, TelegramNotifier, build_notifier
from notifications.messages import format_duration

TOKEN = "123456:" + "s" * 35
SETTINGS = {
    "TELEGRAM_ENABLED": "true",
    "TELEGRAM_BOT_TOKEN": TOKEN,
    "TELEGRAM_CHAT_ID": "987654",
}


class RecordingTransport:
    def __init__(self) -> None:
        self.bodies = []

    def __call__(self, body: str) -> None:
        self.bodies.append(body)


class TelegramMessageTests(unittest.TestCase):
    def setUp(self):
        self.transport = RecordingTransport()
        self.notifier = TelegramNotifier(TOKEN, "987654", transport=self.transport)

    def sent(self):
        self.assertEqual(len(self.transport.bodies), 1)
        return self.transport.bodies[0]

    def test_task_started_message(self):
        self.notifier.task_started(
            {
                "id": "f2-d8",
                "title": "Implement refresh token rotation",
                "started_at": "2026-09-17 03:02",
            }
        )
        body = self.sent()
        self.assertIn("FlowForge task started", body)
        self.assertIn("f2-d8 — Implement refresh token rotation", body)
        self.assertIn("Started: 2026-09-17 03:02", body)

    def test_task_started_without_title(self):
        self.notifier.task_started({"id": "f2-d8"})
        self.assertIn("Task: f2-d8", self.sent())

    def test_task_completed_message(self):
        self.notifier.task_completed(
            {"id": "f2-d8", "title": "Implement refresh token rotation"},
            {"status": "done", "duration_sec": 1122.4, "log_path": "/tmp/runs/x.log"},
        )
        body = self.sent()
        self.assertIn("FlowForge task completed", body)
        self.assertIn("Duration: 18m 42s", body)
        self.assertIn("Status: done", body)

    def test_task_failed_message(self):
        self.notifier.task_failed(
            {"id": "f2-d8", "title": "Implement refresh token rotation"},
            {
                "stage": "Execution",
                "message": "OpenCode exited with code 1",
                "duration_sec": 668,
                "log_path": "/home/user/flow-forge/runs/f2-d8.log",
            },
        )
        body = self.sent()
        self.assertIn("FlowForge task failed", body)
        self.assertIn("Stage: Execution", body)
        self.assertIn("Duration: 11m 08s", body)
        self.assertIn("Error:\nOpenCode exited with code 1", body)
        self.assertIn("Log:\n/home/user/flow-forge/runs/f2-d8.log", body)

    def test_task_failed_error_truncated(self):
        self.notifier.task_failed(
            {"id": "x"},
            {"message": "E" * 5000, "duration_sec": 1},
        )
        body = self.sent()
        self.assertLess(len(body), 1000)

    def test_run_completed_message(self):
        self.notifier.run_completed(
            {
                "results": [
                    {"id": "f2-d8", "title": "Implement refresh token rotation", "ok": True},
                    {"id": "f2-d9", "title": "Add validation", "ok": True},
                    {"id": "f2-d10", "title": "Add integration tests", "ok": False},
                ],
                "completed": 2,
                "failed": 1,
                "duration_sec": 8220,
            }
        )
        body = self.sent()
        self.assertIn("FlowForge run finished", body)
        self.assertIn("✅ f2-d8 — Implement refresh token rotation", body)
        self.assertIn("✅ f2-d9 — Add validation", body)
        self.assertIn("❌ f2-d10 — Add integration tests", body)
        self.assertIn("Completed: 2", body)
        self.assertIn("Failed: 1", body)
        self.assertIn("Duration: 2h 17m", body)

    def test_run_completed_message_with_idle_month_reason(self):
        self.notifier.run_completed(
            {
                "results": [],
                "completed": 0,
                "failed": 0,
                "duration_sec": 0.5,
                "reason": "month_gated",
                "message": "No active tasks for month f9; 2 future task(s) on hold.",
            }
        )
        body = self.sent()
        self.assertIn("FlowForge run finished", body)
        self.assertIn("No active tasks for month f9", body)
        self.assertIn("Completed: 0", body)

    def test_project_identity_and_plain_text(self):
        self.notifier.task_started({"id": "one", "project": "demo", "title": "<x> *text*"})
        self.assertIn("[demo] one — <x> *text*", self.sent())

    def test_message_length_is_bounded(self):
        self.notifier.task_started({"id": "one", "title": "🔥" * 5000})
        self.assertLessEqual(len(self.sent().encode("utf-16-le")) // 2, 4096)


class TelegramConfigurationTests(unittest.TestCase):
    def test_disabled_or_unset_returns_null_notifier(self):
        for env in ({}, {"TELEGRAM_ENABLED": "false"}):
            self.assertIsInstance(build_notifier(env), NullNotifier)

    def test_enabled_returns_safe_telegram_notifier(self):
        notifier = build_notifier(SETTINGS)
        self.assertIsInstance(notifier, SafeNotifier)
        self.assertIsInstance(notifier.inner, TelegramNotifier)

    def test_incomplete_configuration_does_not_fall_back(self):
        with self.assertRaisesRegex(ValueError, "TELEGRAM_BOT_TOKEN.*TELEGRAM_CHAT_ID"):
            build_notifier({"TELEGRAM_ENABLED": "true"})

    def test_invalid_settings_fail_without_disclosing_token(self):
        for changes in (
            {"TELEGRAM_BOT_TOKEN": "invalid-secret"},
            {"TELEGRAM_CHAT_ID": "@other-chat"},
            {"TELEGRAM_BOT_ID": "222222"},
            {"TELEGRAM_TIMEOUT_SECONDS": "nan"},
            {"TELEGRAM_TIMEOUT_SECONDS": "0"},
        ):
            with self.subTest(changes=changes), self.assertRaises(ValueError) as ctx:
                build_notifier({**SETTINGS, **changes})
            self.assertNotIn(TOKEN, str(ctx.exception))


class TelegramHttpTests(unittest.TestCase):
    def setUp(self):
        self.notifier = TelegramNotifier(TOKEN, "987654", timeout_sec=3)
        self.patcher = mock.patch("notifications.telegram.urllib.request.build_opener")
        self.opener = self.patcher.start().return_value
        self.addCleanup(self.patcher.stop)
        self.opener.open.return_value.__enter__.return_value.read.return_value = b'{"ok":true}'

    def test_send_message_request(self):
        self.notifier.task_started({"id": "one", "title": "<plain>"})
        (request,), kwargs = self.opener.open.call_args
        self.assertEqual(request.full_url, f"https://api.telegram.org/bot{TOKEN}/sendMessage")
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(kwargs["timeout"], 3)
        payload = json.loads(request.data)
        self.assertEqual(payload["chat_id"], "987654")
        self.assertIn("<plain>", payload["text"])
        self.assertNotIn("parse_mode", payload)
        self.assertTrue(payload["link_preview_options"]["is_disabled"])

    def test_failure_logs_do_not_expose_token_or_destination(self):
        for error in (
            urllib.error.HTTPError(f"https://api.telegram.org/bot{TOKEN}", 403, TOKEN, {}, None),
            urllib.error.URLError(f"secret URL {TOKEN}"),
            TimeoutError(TOKEN),
        ):
            with self.subTest(error=type(error).__name__):
                self.opener.open.side_effect = error
                with self.assertLogs("flowforge.notifications", level="ERROR") as logs:
                    SafeNotifier(self.notifier).task_started({"id": "one"})
                self.assertNotIn(TOKEN, "\n".join(logs.output))
                self.assertNotIn("987654", "\n".join(logs.output))
                self.assertEqual(self.opener.open.call_count, 1)
                self.opener.open.reset_mock()

    def test_rejected_and_malformed_responses_are_failures(self):
        for body in (b'{"ok":false,"description":"secret"}', b"not-json", b"[]"):
            self.opener.open.return_value.__enter__.return_value.read.return_value = body
            with self.subTest(body=body), self.assertRaises(RuntimeError):
                self.notifier.task_started({"id": "one"})

    def test_redirect_is_refused(self):
        from notifications.telegram import _NoRedirect

        self.assertIsNone(_NoRedirect().redirect_request(None, None, 302, "", {}, "https://other"))


class FormatDurationTests(unittest.TestCase):
    def test_examples(self):
        self.assertEqual(format_duration(0), "0s")
        self.assertEqual(format_duration(45), "45s")
        self.assertEqual(format_duration(1122), "18m 42s")
        self.assertEqual(format_duration(668), "11m 08s")
        self.assertEqual(format_duration(3600), "1h 00m")
        self.assertEqual(format_duration(8220), "2h 17m")
