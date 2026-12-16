"""Automatic live selection leaves offline work queued and runs eligible legacy tasks."""

from dataclasses import replace

from tests import _bootstrap as _bootstrap

# isort: split

import headless_runner
import pipeline_runner
from flowforge_config import RuntimeContext
from flowforge_execution import preflight
from tests.support.notifiers import RecordingNotifier
from tests.test_headless import (
    HeadlessTestCase,
    make_task,
    ok_result,
    stateful_run_task,
    write_tasks,
)


def profile_task(task_id, name):
    return {
        **make_task(task_id),
        "platform_policy": {
            "schema_version": 1,
            "overrides": {"profile": {"name": name, "epoch": 1}},
        },
    }


class ProfileQueueTests(HeadlessTestCase):
    def context(self):
        from flowforge_config import INSTALL_DIR

        return RuntimeContext(
            "test",
            self.project_dir,
            pipeline_runner.TASKS_FILE,
            self.project_dir / "runs",
            self.project_dir,
            workflow_file=INSTALL_DIR / "steps.json",
        )

    def test_batch_selects_next_legacy_task_without_dispatching_offline_one(self):
        context = self.context()
        write_tasks([profile_task("local-only", "small-fix"), make_task("runnable")])
        outcome = headless_runner.run_batch(
            headless_runner.BatchConfig(max_tasks=2),
            RecordingNotifier(),
            context=context,
            run_task=stateful_run_task(ok_result),
            quiet=True,
        )
        self.assertEqual([task.task_id for task in outcome.outcomes], ["runnable"])
        self.assertEqual(outcome.reason, "offline_profiles")
        self.assertEqual(pipeline_runner.read_tasks_jsonl(context.tasks_file)[0]["status"], "todo")

    def test_preflight_honors_project_profile_and_explicit_legacy_override(self):
        context = replace(self.context(), workflow_profile="full")
        task_file = self.project_dir / "task.md"
        task_file.write_text("test")
        offline = {**make_task("offline"), "task_file": str(task_file)}
        explicit_legacy = {
            **profile_task("legacy", "legacy"),
            "task_file": str(task_file),
        }
        write_tasks([offline, explicit_legacy])
        result = pipeline_runner.select_automatic_legacy_todo(
            [offline, explicit_legacy], context.tasks_file, context=context
        )
        self.assertEqual(result.task_index, 1)
        self.assertEqual(result.offline_profile_ids, ("offline",))
        self.assertIn(
            "requires the isolated offline pilot", str(preflight(context, "offline", False))
        )
        self.assertNotIn(
            "requires the isolated offline pilot", str(preflight(context, comprehensive=False))
        )
