"""Read-only platform sections, including malformed and ambiguous local data."""

from unittest import mock
from uuid import uuid4

from tests import _bootstrap as _bootstrap

# isort: split

import flowforge_config as config
import flowforge_pool_migration as migration
import flowforge_review as review
import flowforge_sections as sections
import flowforge_storage as storage
import flowforge_sync as discovery
from flowforge_pool_identity import read_valid_identity
from flowforge_pool_models import RunRef
from tests.support.projects import ProjectCase


class SectionTests(ProjectCase):
    def setUp(self):
        super().setUp()
        self.task()
        discovery.sync(self.context)
        migration.apply_import(self.context, actor="tester")
        self.row = storage.read_tasks_jsonl(self.context.tasks_file)[0]
        self.binding = read_valid_identity(self.context)
        self.task_id = self.row["id"]

    def save(self):
        storage.write_tasks_jsonl(self.context.tasks_file, [self.row])

    def record(self):
        attempt = "iso-" + uuid4().hex
        request = str(uuid4())
        run = RunRef(self.binding.task_ref(self.task_id), uuid4())
        root = self.state / "isolated-pilot-v1" / "runs" / attempt
        return {
            "runner_schema_version": 1,
            "ref": {
                "task_id": self.task_id,
                "attempt_id": attempt,
                "request_id": request,
                "workspace": str(self.context.workspace),
                "queue": str(self.context.tasks_file),
            },
            "phase": "terminal",
            "outcome": "cancelled",
            "dispatch_proven_absent": True,
            "steps": [],
            "reconciliation_receipts": [],
            "attempt_id": attempt,
            "request_id": request,
            "platform_run_id": str(run.run_id),
            "run_snapshot": {
                "schema_version": 1,
                "attempt_id": attempt,
                "request_id": request,
                "run": run.to_json(),
                "run_root": str(root),
                "worktree": str(root / "worktree"),
            },
            "log_path": "secret-from-log",
        }

    def test_quarantines_bad_registration_but_keeps_both_local_id_scopes(self):
        workspace = self.base / "other"
        workspace.mkdir()
        queue = self.base / "other.jsonl"
        storage.write_tasks_jsonl(queue, [{"id": self.task_id, "task_file": "task.md"}])
        self.register("two", workspace, tasks_file=queue)
        migration.apply_import(config.resolve_context("two"), actor="tester")
        self.row["title"] = "[red]Title\x1b\n"
        self.row["history"] = [self.record()]
        self.save()
        (self.root / "projects" / "broken.json").write_text("private-error")
        for section in ("Tasks", "Agents", "Runs"):
            rows = sections.load_section(section).items
            self.assertEqual(rows[0].status, "Unavailable")
            self.assertEqual(rows[0].project, "broken")
            self.assertNotIn("private-error", str(rows))
            self.assertNotIn("secret-from-log", str(rows))
            if section == "Runs":
                self.assertEqual(rows[1].status, "cancelled")
            else:
                self.assertEqual({r.project for r in rows[1:]}, {"one", "two"})
                self.assertFalse(any(r.status == "Unavailable" for r in rows[1:]))
                self.assertNotIn("\x1b", rows[1].subject)
        self.assertIn("[red]Title", sections.load_section("Tasks").items[1].subject)

    def test_bad_executable_type_does_not_hide_healthy_bound_project(self):
        storage.atomic_json(
            self.root / "projects" / "bad.json",
            {
                "id": "bad",
                "workspace": str(self.workspace),
                "opencode_bin": 42,
                "tasks_file": str(self.base / "bad.jsonl"),
            },
        )
        rows = sections.load_section("Tasks").items
        self.assertEqual(
            [(r.project, r.status) for r in rows], [("bad", "Unavailable"), ("one", "todo")]
        )

    def test_pending_decision_only_and_no_review_payload(self):
        entry = self.record()
        self.row["history"] = [entry]
        self.save()
        with mock.patch.object(sections, "review_status") as status:
            for action in ("stale", "verify_result", "renew_review", "review", None):
                status.return_value = {"action": action}
                self.assertFalse(sections.load_section("Approvals").items)
            status.return_value = {
                "action": "decide",
                "decision_id": str(uuid4()),
                "reviews": ["secret-review"],
            }
            row = sections.load_section("Approvals").items[0]
            self.assertEqual(row.status, "Decision pending")
            self.assertIn(entry["attempt_id"], row.details)
            self.assertNotIn("secret-review", str(row))

    def test_mismatched_attempts_never_reach_review_or_bundle_lookup(self):
        for fault in ("queue", "workspace", "root", "duplicate", "symlink"):
            with self.subTest(fault=fault):
                entry = self.record()
                self.row["history"] = [entry]
                snap = entry["run_snapshot"]
                if fault == "duplicate":
                    self.row["history"].append(entry)
                elif fault == "root":
                    snap.update(run_root=str(self.base), worktree=str(self.base / "worktree"))
                elif fault == "symlink":
                    runs = self.state / "isolated-pilot-v1" / "runs"
                    runs.mkdir(parents=True)
                    (runs / entry["attempt_id"]).symlink_to(self.base)
                else:
                    entry["ref"][fault] = str(self.base)
                self.save()
                with (
                    mock.patch.object(sections, "review_status") as status,
                    mock.patch.object(sections, "verify_result") as verify,
                ):
                    for section in ("Runs", "Approvals"):
                        self.assertEqual(
                            sections.load_section(section).items[0].status, "Unavailable"
                        )
                    status.assert_not_called()
                    verify.assert_not_called()

    def test_review_snapshot_rejects_replaced_row_before_bundle_read(self):
        self.row["history"] = [self.record()]
        self.save()
        with mock.patch.object(review, "verify_result") as verify:
            result = review.review_status(
                self.context, self.task_id, expected_row={**self.row, "status": "changed"}
            )
            self.assertEqual(result["action"], "verify_result")
            verify.assert_not_called()

    def test_attention_only_latest_scoped_run_and_partial_coverage(self):
        scope = sections.project_scope(self.context)

        def item(project, task, attempt, status):
            return sections.Item((project, scope, task, attempt), project, task, status, "details")

        failed = item("one", "same", "run-1", "failed")
        superseded = item("two", "same", "old", "active")
        done = item("two", "same", "new", "succeeded")
        decision = item("two", "same", "decision-1", "Decision pending")
        runs = sections.Section((failed, done, superseded), "", incomplete=True)
        approvals = sections.Section((decision,), "")
        with mock.patch.object(sections, "load_section", side_effect=[runs, approvals]):
            summary = sections.load_attention()
        self.assertEqual(summary.items, (decision, failed))
        self.assertTrue(summary.incomplete)
        self.assertIn("could not be checked", summary.message)

    def test_trello_projection_does_not_render_secrets(self):
        self.assertEqual(
            sections.load_project_section("Integrations", self.context, None).items[1].status,
            "Not configured",
        )
        data = {
            "confirmed": True,
            "mapping": {"secret": "do-not-render"},
            "cards": [{"import_pending": True, "delivery": [{"state": "conflict"}]}],
        }
        with (
            mock.patch.object(sections.State, "open"),
            mock.patch.object(sections, "integration_status", return_value=data),
        ):
            row = sections.load_project_section("Integrations", self.context, None).items[1]
            self.assertIn("conflict: 1", row.details)
            self.assertIn("Pending imports: 1", row.details)
            self.assertNotIn("do-not-render", str(row))
