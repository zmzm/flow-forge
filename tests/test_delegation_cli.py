"""Exercise the local delegation command with a real, temporary Git checkout."""

import subprocess

from tests import _bootstrap as _bootstrap

# isort: split

from flowforge_pool_identity import identity_path, plan_binding
from flowforge_storage import atomic_json, read_tasks_jsonl, write_tasks_jsonl
from tests.support.projects import ProjectCase


class DelegationCLITests(ProjectCase):
    def setUp(self):
        super().setUp()
        self.task_source = self.task()
        self.invoke("sync", "--project", "one")
        self.task_id = read_tasks_jsonl(self.context.tasks_file)[0]["id"]
        self.git("init", "-q")
        self.git("config", "user.email", "fixture@example.invalid")
        self.git("config", "user.name", "Fixture")
        self.git("config", "commit.gpgsign", "false")
        (self.workspace / "docs").mkdir()
        (self.workspace / "docs" / "contract.md").write_text("one\ntwo\n")
        (self.workspace / ".gitignore").write_text("ignored.md\n")
        self.git("add", ".")
        self.git("commit", "-qm", "test fixture")
        self.request = self.base / "request.json"
        self.report = self.base / "report.json"
        self.previous = self.base / "audit.json"
        self.summary = {"need": "exploration", "scope": "docs", "worker_scopes": ["src"]}
        self.finding = {"path": "docs/contract.md", "line": 2, "finding": "Two lines in source."}
        atomic_json(self.request, self.summary)
        self.write_report()

    def write_report(self, **fields):
        plan = self.cli("plan")
        atomic_json(
            self.report,
            {
                "plan_sha256": plan["plan_sha256"],
                "owner": "explorer",
                "evidence": [self.finding],
                **fields,
            },
        )

    def git(self, *args):
        return subprocess.check_output(
            ["git", "-C", str(self.workspace), *args], text=True, timeout=10
        ).strip()

    def cli(self, name, *args, expected=0):
        return self.invoke(
            "delegation",
            name,
            "--project",
            "one",
            "--task-id",
            self.task_id,
            "--from-file",
            str(self.request),
            *args,
            expected=expected,
        )

    def test_plan_and_audit_are_read_only_and_unknown_is_not_zero(self):
        before = self.context.tasks_file.read_bytes()
        plan = self.cli("plan")
        self.assertEqual(plan["plan"]["owner"], "explorer")
        self.assertFalse(plan["plan"]["dispatch"])
        checked = self.cli("audit", "--report", str(self.report))
        self.assertEqual(checked["subject"]["commit"], self.git("rev-parse", "HEAD"))
        self.assertEqual(checked["evidence"][0]["line"], 2)
        self.assertEqual(checked["observations"]["tokens"]["coverage"], "unknown")
        self.assertIsNone(checked["observations"]["tokens"]["value"])
        self.assertFalse(checked["native_execution_verified"])
        self.assertEqual(self.context.tasks_file.read_bytes(), before)
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_reuse_releases_research_slot_and_rejects_stale_revision(self):
        checked = self.cli("audit", "--report", str(self.report))
        atomic_json(self.previous, checked)
        atomic_json(self.request, {**self.summary, "worker_scopes": ["src", "tests"]})
        plan = self.cli("plan", "--reuse-from", str(self.previous))
        self.assertEqual(plan["plan"]["owner"], "main")
        self.assertTrue(plan["plan"]["reused_evidence"])
        self.assertEqual(len(plan["plan"]["workers"]), 2)
        self.git("commit", "--allow-empty", "-qm", "another revision")
        failed = self.cli("plan", "--reuse-from", str(self.previous), expected=2)
        self.assertIn("different task, commit", failed["error"])

    def test_wrong_owner_out_of_scope_and_untracked_evidence_are_rejected(self):
        for owner, ref in (
            ("diagnostics", self.finding),
            ("explorer", {**self.finding, "path": ".gitignore"}),
            ("explorer", {**self.finding, "line": 3}),
        ):
            with self.subTest(owner=owner, ref=ref):
                self.write_report(owner=owner, evidence=[ref])
                self.cli("audit", "--report", str(self.report), expected=2)
        atomic_json(self.request, {**self.summary, "scope": "."})
        (self.workspace / "ignored.md").write_text("hidden\n")
        self.write_report(evidence=[{**self.finding, "path": "ignored.md", "line": 1}])
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.cli("audit", "--report", str(self.report), expected=2)

    def test_audit_rechecks_and_partial_metrics_do_not_claim_savings(self):
        self.write_report(
            rechecks=[{"path": "docs/contract.md", "reason": "critical", "evidence_index": 0}],
            metrics={"tokens": {"value": 234, "source": "fixture log", "coverage": "partial"}},
        )
        result = self.cli("audit", "--report", str(self.report))
        self.assertEqual(result["rechecks"][0]["evidence_index"], 0)
        self.assertEqual(result["rechecks"][0]["sha256"], result["evidence"][0]["sha256"])
        self.assertEqual(result["observations"]["tokens"]["coverage"], "partial")
        self.assertEqual(result["observations"]["tokens"]["value"], 234)
        self.assertFalse(result["savings_verified"])

    def test_plan_fingerprint_is_required_and_reflects_committed_revision(self):
        plan = self.cli("plan")
        self.git("commit", "--allow-empty", "-qm", "next reviewed revision")
        self.assertNotEqual(self.cli("plan")["plan_sha256"], plan["plan_sha256"])
        with self.subTest("old plan fingerprint"):
            result = self.cli("audit", "--report", str(self.report), expected=2)
            self.assertIn("plan fingerprint", result["error"])
        with self.subTest("no plan fingerprint"):
            atomic_json(self.report, {"owner": "explorer", "evidence": [self.finding]})
            result = self.cli("audit", "--report", str(self.report), expected=2)
            self.assertIn("plan fingerprint", result["error"])
        self.write_report()
        self.cli("audit", "--report", str(self.report))

    def test_subject_identifies_legacy_queue_and_platform_task_ref(self):
        legacy = self.cli("plan")["subject"]["task_ref"]
        self.assertEqual(legacy["kind"], "legacy")
        self.assertEqual(legacy["queue"], str(self.context.tasks_file.resolve()))
        self.assertEqual(legacy["workspace"], str(self.workspace.resolve()))

        binding = plan_binding(self.context)
        path = identity_path(self.context)
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_json(path, binding.to_json())
        self.invoke("sync", "--project", "one")
        self.write_report()
        result = self.cli("audit", "--report", str(self.report))
        ref = result["subject"]["task_ref"]
        self.assertEqual(ref["kind"], "platform")
        for key, value in binding.task_ref(self.task_id).to_json().items():
            self.assertEqual(ref[key], value)

    def test_rechecks_require_a_report_finding_and_match_scope(self):
        for check in (
            {"path": "docs/contract.md", "reason": "critical"},
            {"path": "docs/contract.md", "reason": "critical", "evidence_index": 1},
            {"path": ".gitignore", "reason": "critical", "evidence_index": 0},
        ):
            with self.subTest(check=check):
                self.write_report(rechecks=[check])
                self.cli("audit", "--report", str(self.report), expected=2)

    def test_source_has_to_match_queue_and_be_unambiguous(self):
        row = read_tasks_jsonl(self.context.tasks_file)[0]
        self.task_source.write_text("# Revised description")
        result = self.cli("plan", expected=2)
        self.assertIn("source changed", result["error"])
        self.task_source.write_text("# A task")
        for key in ("source_missing", "source_changed"):
            with self.subTest(flag=key):
                write_tasks_jsonl(self.context.tasks_file, [{**row, key: True}])
                self.cli("plan", expected=2)
        self.context.tasks_file.write_text('{"id": "' + self.task_id + '"}\n')
        result = self.cli("plan", expected=2)
        self.assertIn("task_file", result["error"])
        original = self.context.tasks_file.read_text()
        self.context.tasks_file.write_text(original * 2)
        result = self.cli("plan", expected=2)
        self.assertIn("exactly one queue row", result["error"])
