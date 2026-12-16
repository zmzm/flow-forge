"""Contract tests for the non-dispatching coordinator preview."""

import json
import unittest
from unittest import mock
from uuid import UUID

from tests import _bootstrap as _bootstrap

# isort: split

from flowforge_coordinator import recommend
from flowforge_pool import PoolProjectError, PoolReason, PoolResult, PoolTask
from flowforge_pool_models import TaskRef
from flowforge_storage import read_tasks_jsonl
from tests.support.projects import ProjectCase


def ref(project, local_id="same"):
    return TaskRef(UUID(int=project), UUID(int=project + 10), UUID(int=project + 20), local_id)


class RecommendationTests(unittest.TestCase):
    def test_explicit_project_order_and_canonical_tie_break(self):
        first = PoolTask(ref(1), "one", "ready")
        second = PoolTask(ref(2), "two", "ready")
        tied = PoolTask(ref(2, "z"), "two", "ready")
        for rows in [(first, tied, second), (second, first, tied)]:
            self.assertEqual(
                recommend(PoolResult(rows), ("two", "one")), (second, "candidate_only")
            )

    def test_pending_review_done_and_blocked_are_not_candidates(self):
        rows = tuple(
            PoolTask(ref(1, str(index)), "one", state, (PoolReason("dependency_unaccepted"),))
            for index, state in enumerate(("blocked", "review", "pending", "done", "ready"))
        )
        self.assertEqual(recommend(PoolResult(rows), ("one",)), (None, "no_ready_task"))

    def test_outside_scope_rows_do_not_supply_a_candidate(self):
        row = PoolTask(ref(2), "two", "ready")
        self.assertEqual(recommend(PoolResult((row,)), ("one",)), (None, "no_ready_task"))

    def test_unavailable_project_or_running_task_suppresses_recommendation(self):
        ready = PoolTask(ref(1), "one", "ready")
        busy = PoolTask(ref(2), "two", "running")
        err = PoolProjectError("two", "read_error")
        self.assertEqual(
            recommend(PoolResult((ready,), project_errors=(err,)), ("one", "two")),
            (None, "scope_incomplete"),
        )
        self.assertEqual(
            recommend(PoolResult((ready, busy)), ("one", "two")), (None, "running_in_scope")
        )

    def test_duplicate_project_or_task_identity_is_not_silently_disambiguated(self):
        row = PoolTask(ref(1), "one", "ready")
        with self.assertRaisesRegex(ValueError, "unique"):
            recommend(PoolResult((row,)), ("one", "one"))
        self.assertEqual(
            recommend(PoolResult((row, row)), ("one",)), (None, "ambiguous_task_identity")
        )


class CoordinatorCliTests(ProjectCase):
    def snapshot(self):
        return {
            p.relative_to(self.base): p.read_bytes() for p in self.base.rglob("*") if p.is_file()
        }

    def test_preview_reads_real_pool_without_writing_or_dispatching(self):
        self.task()
        self.invoke("sync", "--project", "one")
        self.invoke("pool", "import", "--project", "one", "--apply", "--actor", "fixture")
        before = self.snapshot()
        with (
            mock.patch("flowforge_cli.acquire_execution", side_effect=AssertionError("lease")),
            mock.patch("flowforge_execution.Execution.run_task", side_effect=AssertionError("run")),
        ):
            result = self.invoke("coordinator", "preview", "--project", "one")
        self.assertEqual(result["coordinator_schema_version"], 1)
        self.assertFalse(result["dispatch"])
        self.assertIsNone(result["candidate"])
        self.assertEqual(result["reason"], "no_ready_task")
        self.assertIn(
            "readiness_missing",
            {
                reason["reason"]
                for row in result["projects"][0]["tasks"]
                for reason in row["reasons"]
            },
        )
        self.assertEqual(self.snapshot(), before)

    def test_unbound_and_unknown_projects_are_explicit(self):
        result = self.invoke("coordinator", "preview", "--project", "one")
        self.assertEqual(result["reason"], "scope_incomplete")
        self.assertEqual(result["projects"][0]["project_errors"][0]["reason"], "identity_missing")
        result = self.invoke("coordinator", "preview", "--project", "unknown", expected=2)
        self.assertIn("Unknown project", result["error"])

    def test_preview_reads_only_selected_queues_and_preserves_input_order(self):
        for name in ("one", "two", "three"):
            if name != "one":
                workspace = self.base / name
                workspace.mkdir()
                inbox = self.base / (name + "-tasks")
                inbox.mkdir()
                (inbox / "task.md").write_text("# Task")
                self.register(name, workspace, inbox)
            else:
                self.task()
            self.invoke("sync", "--project", name)
            self.invoke("pool", "import", "--project", name, "--apply", "--actor", "fixture")
        with mock.patch("flowforge_storage.read_tasks_jsonl", wraps=read_tasks_jsonl) as read:
            preview = self.invoke("coordinator", "preview", "--project", "two", "--project", "one")
        self.assertEqual(read.call_count, 2)
        self.assertEqual([p["registration"] for p in preview["projects"]], ["two", "one"])
        self.assertTrue(all(len(p["tasks"]) == 1 for p in preview["projects"]))

    def test_duplicate_queue_rows_are_reported_before_projection(self):
        self.task()
        self.invoke("sync", "--project", "one")
        self.invoke("pool", "import", "--project", "one", "--apply", "--actor", "fixture")
        queue = self.context.tasks_file
        queue.write_bytes(queue.read_bytes() * 2)
        result = self.invoke("coordinator", "preview", "--project", "one")
        self.assertIsNone(result["candidate"])
        self.assertEqual(result["reason"], "scope_incomplete")
        self.assertEqual(result["projects"][0]["project_errors"][0]["reason"], "read_error")

    def test_preview_fails_closed_on_a_mixed_queue_without_changing_pool_list(self):
        path = self.task()
        self.invoke("sync", "--project", "one")
        self.invoke("pool", "import", "--project", "one", "--apply", "--actor", "fixture")
        with self.context.tasks_file.open("a", encoding="utf-8") as queue:
            queue.write(json.dumps({"id": "ordinary", "status": "running", "task_file": str(path)}))
            queue.write("\n")
        listed = self.invoke("pool", "list", "--project", "one")
        self.assertEqual(len(listed["tasks"]), 1)
        self.assertEqual(listed["project_errors"], [])
        before = self.snapshot()
        preview = self.invoke("coordinator", "preview", "--project", "one")
        self.assertIsNone(preview["candidate"])
        self.assertFalse(preview["dispatch"])
        self.assertEqual(preview["reason"], "scope_incomplete")
        self.assertEqual(
            preview["projects"][0]["project_errors"][0]["reason"], "partial_platform_queue"
        )
        self.assertEqual(self.snapshot(), before)
