"""Read-only platform sections, including malformed and ambiguous local data."""

import asyncio
import hashlib
import io
import json
from contextlib import redirect_stdout
from dataclasses import replace
from pathlib import Path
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
from flowforge_cli import main
from flowforge_pool_identity import IdentityConflict, read_valid_identity
from flowforge_pool_models import RunRef
from flowforge_run_evidence import digest_mapping
from flowforge_trello_export import NativeExportEvidence
from tests.support.attempts import cancelled_attempt
from tests.support.projects import ProjectCase
from tests.test_trello_import import fixture_mapping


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
        return cancelled_attempt(self.context, self.binding, self.state, self.task_id)

    def sealed_attempt(self, input_digest=None):
        entry = self.record()
        entry.pop("dispatch_proven_absent")
        entry["outcome"] = "succeeded"
        entry["steps"] = [
            {
                "step_id": "build",
                "phase": "finished",
                "permission_refs": [],
                "outputs": [],
                "observations": [],
                "last_sequence": 0,
                "process": {"pid": 42, "identity": "fixture"},
                "snapshot": {
                    "role": "implementer",
                    "runner": "opencode",
                    "native_binding": "build",
                    "digest": "fixture",
                    "model": "fixture-model",
                    "instructions_digest": None,
                    "config_digest": None,
                    "resolved_from": {},
                },
                "result": {
                    "outcome": "succeeded",
                    "cleanup_confirmed": True,
                    "return_code": 0,
                    "error_category": None,
                    "session": None,
                },
            }
        ]
        snap = entry["run_snapshot"]
        snap.update(base_revision="1" * 40, task_revision=1)
        if input_digest is not None:
            snap["input_sha256"] = input_digest
        bundle = Path(snap["run_root"]) / "bundle"
        bundle.mkdir(parents=True)
        data = b"private file contents must never render"
        (bundle / "result.patch").write_bytes(data)
        digest = hashlib.sha256(data).hexdigest()
        manifest = {
            "schema_version": 1,
            "attempt_id": entry["attempt_id"],
            "run": snap["run"],
            "snapshot_digest": digest_mapping(snap),
            "base_revision": snap["base_revision"],
            "result_revision": "a" * 40,
            "diff_digest": digest,
            "artifact_digests": {"result.patch": digest},
            "checks": [{"step_id": "build", "outcome": "succeeded", "duration_sec": 1.25}],
        }
        fingerprint = digest_mapping(manifest)
        storage.atomic_json(
            bundle / "manifest.json", {**manifest, "implementation_fingerprint": fingerprint}
        )
        entry["result_evidence"] = {
            "manifest": str(bundle / "manifest.json"),
            "implementation_fingerprint": fingerprint,
        }
        key = str(uuid4())
        target = {
            "run": snap["run"],
            "request_id": entry["request_id"],
            "task_revision": 1,
            "fingerprint": fingerprint,
            "base": snap["base_revision"],
        }
        receipt = {
            "target": target,
            "review_id": key,
            "verdict": "passed",
            "reviewer_run": RunRef(self.binding.task_ref(self.task_id), uuid4()).to_json(),
            "criteria_path": "/untrusted/path",
            "findings": ["secret-review-body"],
        }
        return entry, receipt

    def pending_acceptance(self):
        old = self.record()
        digest = hashlib.sha256(review._task_file(self.context, self.row).read_bytes()).hexdigest()
        entry, _ = self.sealed_attempt(digest)
        self.row["history"] = [old, entry]
        self.save()
        manifest = json.loads(Path(entry["result_evidence"]["manifest"]).read_bytes())
        rules = self.base / "criteria.json"
        storage.atomic_json(rules, {"schema_version": 1, "artifacts": manifest["artifact_digests"]})
        # Use the same deterministic verification code, without starting an external worker.
        with mock.patch.object(review, "_run", side_effect=review._check):
            receipt = review.start_review(
                self.context, self.task_id, entry["request_id"], rules, str(uuid4())
            )
        self.assertEqual(receipt["verdict"], "passed")
        current, previous = sections.load_project_section("Runs", self.context, self.task_id).items
        self.assertIsInstance(sections.prepare_accept(self.context, previous), str)
        offer = sections.prepare_accept(self.context, current)
        self.assertIsInstance(offer, sections.AcceptOffer)
        return offer, receipt

    def test_accept_only_exact_current_result_and_repeat_is_idempotent(self):
        offer, receipt = self.pending_acceptance()
        queue = self.context.tasks_file.read_bytes()
        self.assertIn(receipt["target"]["fingerprint"], offer.summary)
        self.assertEqual(review.review_status(self.context, self.task_id)["action"], "decide")
        offer.submit()
        path, data = review._store(self.context, self.task_id)
        self.assertEqual(data["reviews"][-1]["decision"]["action"], "accept")
        self.assertEqual(review.review_status(self.context, self.task_id)["state"], "done")
        after = path.read_bytes()
        offer.submit()
        self.assertEqual(path.read_bytes(), after)
        self.assertEqual(self.context.tasks_file.read_bytes(), queue)

    def test_native_evidence_is_exact_read_only_and_never_promotes_a_pilot(self):
        offer, receipt = self.pending_acceptance()
        args = [
            "trello",
            "evidence",
            "--project",
            self.context.project_id,
            "--task-id",
            self.task_id,
            "--json",
        ]

        def evidence():
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(main(args), 0)
            self.assertNotIn(str(self.context.workspace), out.getvalue())
            return json.loads(out.getvalue())

        self.assertFalse(evidence()["accepted_locally"])
        offer.submit()
        path, data = review._store(self.context, self.task_id)
        before = (path.read_bytes(), self.context.tasks_file.read_bytes())
        accepted = evidence()
        self.assertTrue(accepted["accepted_locally"], accepted)
        self.assertFalse(accepted["publishable"])
        self.assertEqual(
            accepted["decision"]["result_fingerprint"], receipt["target"]["fingerprint"]
        )
        self.assertEqual(accepted["decision"]["decision_id"], receipt["decision_id"])
        self.assertEqual(accepted, evidence())
        self.assertEqual(before, (path.read_bytes(), self.context.tasks_file.read_bytes()))
        # Real native adapter, disposable local mapping and a fake read-only transport.
        # The pilot has no card binding: no remote card can inherit its acceptance.
        mapping = fixture_mapping(self.context)
        storage.atomic_json(self.root / "trello" / (mapping["project_id"] + ".json"), mapping)
        native = NativeExportEvidence()
        read = native.read(self.context, self.binding.task_ref(self.task_id))
        self.assertEqual(read.local_decision.decision_id, receipt["decision_id"])
        self.assertIsNone(read.result)
        data["reviews"].append(dict(data["reviews"][-1]))
        storage.atomic_json(path, data)
        self.assertIsNone(evidence()["decision"])
        path.write_bytes(before[0])
        entry = self.row["history"][-1]
        artifact = Path(entry["result_evidence"]["manifest"]).parent / "result.patch"
        artifact.write_bytes(b"changed")
        self.assertIsNone(evidence()["decision"])

    def test_evidence_errors_redact_private_context_and_exception(self):
        args = [
            "trello",
            "evidence",
            "--project",
            self.context.project_id,
            "--task-id",
            self.task_id,
            "--json",
        ]
        for error in (
            IdentityConflict("invalid_identity", str(self.context.workspace)),
            ValueError(str(self.context.workspace)),
        ):
            with mock.patch("flowforge_pool_identity.read_valid_identity", side_effect=error):
                out = io.StringIO()
                with redirect_stdout(out):
                    self.assertEqual(main(args), 2)
                self.assertNotIn(str(self.context.workspace), out.getvalue())
                self.assertEqual(json.loads(out.getvalue())["error"], "Evidence unavailable")
        args[3] = "unknown"
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(main(args), 2)
        self.assertNotIn(str(self.context.config_dir), out.getvalue())
        self.assertEqual(json.loads(out.getvalue())["error"], "Evidence unavailable")

    def test_expired_superseded_or_rebound_acceptance_cannot_write(self):
        offer, receipt = self.pending_acceptance()
        path, _ = review._store(self.context, self.task_id)
        before = path.read_bytes()
        with mock.patch.object(review.time, "time", return_value=receipt["expires_at"]):
            with self.assertRaises(ValueError):
                offer.submit()
        self.assertEqual(path.read_bytes(), before)
        self.row["history"].append(self.record())
        self.save()
        with self.assertRaises(ValueError):
            offer.submit()
        self.assertEqual(path.read_bytes(), before)
        self.row["history"].pop()
        self.save()
        registration = json.loads(self.context.config_file.read_bytes())
        registration["runs_dir"] = str(self.base / "relocated")
        storage.atomic_json(self.context.config_file, registration)
        with self.assertRaises(ValueError):
            offer.submit()
        self.assertEqual(path.read_bytes(), before)

    def test_ambiguous_decision_and_changed_scope_do_not_write(self):
        offer, receipt = self.pending_acceptance()
        path, data = review._store(self.context, self.task_id)
        data["reviews"].insert(0, {**receipt, "review_id": str(uuid4())})
        review._save(path, data)
        before = path.read_bytes()
        with self.assertRaises(ValueError):
            offer.submit()
        self.assertEqual(path.read_bytes(), before)
        data["reviews"].pop(0)
        review._save(path, data)
        before = path.read_bytes()
        data["reviews"][0]["decision_id"] = "not-a-uuid"
        review._save(path, data)
        current = sections.load_project_section("Runs", self.context, self.task_id).items[0]
        self.assertIsInstance(sections.prepare_accept(self.context, current), str)
        with self.assertRaises(ValueError):
            offer.submit()
        data["reviews"][0]["decision_id"] = receipt["decision_id"]
        review._save(path, data)
        self.row["platform_schema_version"] = True
        self.context.tasks_file.write_text(json.dumps(self.row) + "\n", encoding="utf-8")
        with self.assertRaises(ValueError):
            offer.submit()
        self.assertEqual(path.read_bytes(), before)

    def test_keyboard_accept_requires_y_on_fresh_exact_offer(self):
        try:
            from flowforge_ui import TasksUI
        except ModuleNotFoundError as e:
            if e.name not in {"textual", "rich"}:
                raise
            self.skipTest("TUI extras unavailable")
        self.pending_acceptance()
        path, _ = review._store(self.context, self.task_id)
        before = path.read_bytes()
        app = TasksUI(menu=True)

        async def keyboard():
            async with app.run_test(size=(90, 30)) as pilot:
                for _ in range(100):
                    await pilot.pause(0.02)
                    if app.screen is app.projects_screen and not app.projects_screen.loading:
                        break
                await pilot.press("enter", "h")
                for _ in range(100):
                    if getattr(getattr(app.screen, "snapshot", None), "items", ()):
                        break
                    await pilot.pause(0.02)
                history = app.screen

                async def prompt():
                    await pilot.press("a")
                    panel = app.screen
                    for _ in range(100):
                        if getattr(panel, "offer", None) is not None:
                            break
                        await pilot.pause(0.02)
                    self.assertIsNotNone(panel.offer)
                    return panel

                await prompt()
                self.assertEqual(path.read_bytes(), before)
                await pilot.press("enter")
                self.assertIs(app.screen, history)
                await prompt()
                await pilot.press("escape")
                self.assertEqual(path.read_bytes(), before)
                panel = await prompt()
                await pilot.press("y", "y")
                for _ in range(100):
                    if "Accepted this exact result" in panel.details:
                        break
                    await pilot.pause(0.02)
                self.assertIn("Accepted this exact result", panel.details)
                await pilot.press("escape")
                self.assertIs(app.screen, history)
                self.assertEqual(review.review_status(self.context, self.task_id)["state"], "done")

        asyncio.run(keyboard())

    def test_open_specific_historical_bundle_and_review_without_trusting_paths(self):
        old, receipt = self.sealed_attempt()
        newest = self.record()
        self.row["history"] = [old, newest]
        self.save()
        path, data = review._store(self.context, self.task_id)
        data["reviews"] = [
            receipt,
            {
                **receipt,
                "target": {**receipt["target"], "fingerprint": "other"},
                "review_id": str(uuid4()),
                "verdict": "changes_requested",
            },
        ]
        review._save(path, data)
        before = (path.read_bytes(), self.context.tasks_file.read_bytes())
        with (
            mock.patch.object(review, "_criteria", side_effect=AssertionError("followed criteria")),
            mock.patch.object(
                sections, "verified_manifest", wraps=sections.verified_manifest
            ) as verify,
        ):
            rows = sections.load_project_section("Runs", self.context, self.task_id).items
            verify.assert_not_called()
            self.assertIn("No verified", sections.load_run_details(self.context, rows[0]))
            verify.assert_not_called()
            body = sections.load_run_details(self.context, rows[1])
            verify.assert_called_once()
            for value in (
                old["attempt_id"],
                receipt["review_id"],
                "Recorded review: passed",
                "Verified isolated result bundle",
                "a" * 40,
                "result.patch",
                "1.25 s",
                "fixture-model",
            ):
                self.assertIn(value, body)
            for value in (
                newest["attempt_id"],
                "changes_requested",
                "private file contents",
                "secret-review-body",
                "secret-from-log",
            ):
                self.assertNotIn(value, body)
            self.assertEqual(before, (path.read_bytes(), self.context.tasks_file.read_bytes()))
            (Path(old["result_evidence"]["manifest"]).parent / "result.patch").write_bytes(
                b"tampered"
            )
            body = sections.load_run_details(self.context, rows[1])
            self.assertIn("No verified result", body)
            self.assertNotIn(receipt["review_id"], body)
            self.row["history"] = [newest]
            self.save()
            self.assertIn(
                "changed or disappeared", sections.load_run_details(self.context, rows[1])
            )

    def test_rebound_run_ref_or_project_does_not_open_neighbor(self):
        entry = self.record()
        self.row["history"] = [entry]
        self.save()
        selected = sections.load_project_section("Runs", self.context, self.task_id).items[0]
        self.assertIn(
            "unavailable",
            sections.load_run_details(
                self.context, replace(selected, key=("elsewhere", *selected.key[1:]))
            ),
        )
        request = str(uuid4())
        entry["request_id"] = entry["run_snapshot"]["request_id"] = entry["ref"]["request_id"] = (
            request
        )
        self.save()
        with mock.patch.object(sections, "_result_details") as detail:
            self.assertIn(
                "changed or disappeared", sections.load_run_details(self.context, selected)
            )
            detail.assert_not_called()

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
