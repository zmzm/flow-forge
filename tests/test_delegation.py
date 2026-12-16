"""Offline delegation decisions never imply capability coverage or dispatch."""

from __future__ import annotations

import unittest

from flowforge_delegation import MAX_EVIDENCE_ITEMS, MAX_FINDING_CHARS, plan_delegation


class DelegationTests(unittest.TestCase):
    def test_selects_exactly_one_investigation_owner_only_when_requested(self) -> None:
        for need, owner in (
            ("trivial", "main"),
            ("exploration", "explorer"),
            ("diagnostics", "diagnostics"),
        ):
            with self.subTest(need=need):
                self.assertEqual(
                    plan_delegation({"need": need}),
                    {
                        "owner": owner,
                        "workers": [],
                        "evidence": [],
                        "reused_evidence": False,
                        "dispatch": False,
                        "capability_coverage": "not_checked",
                    },
                )

    def test_agent_limit_includes_investigation_owner(self) -> None:
        self.assertEqual(
            plan_delegation({"need": "exploration", "worker_scopes": ["src"]})["workers"],
            [{"role": "delegate-executor", "scope": "src"}],
        )
        with self.assertRaisesRegex(ValueError, "directly"):
            plan_delegation({"need": "trivial", "worker_scopes": ["src"]})
        with self.assertRaisesRegex(ValueError, "including the investigation owner"):
            plan_delegation({"need": "diagnostics", "worker_scopes": ["src", "tests"]})
        with self.assertRaisesRegex(ValueError, "at most 2"):
            plan_delegation({"need": "trivial", "worker_scopes": ["src", "tests", "docs"]})

    def test_worker_scopes_are_literal_and_pairwise_disjoint(self) -> None:
        for scopes in (
            ["app", "app"],
            ["app", "app/utils.py"],
            ["App/src", "app/SRC/main.py"],
            ["src/café", "src/cafe\u0301/views.py"],
        ):
            with self.subTest(scopes=scopes), self.assertRaisesRegex(ValueError, "overlap"):
                plan_delegation({"need": "exploration", "worker_scopes": scopes})
        plan = plan_delegation(
            {
                "need": "exploration",
                "worker_scopes": ["app", "app_test"],
                "reuse_evidence": True,
                "prior_evidence": [{"path": "app/a.py", "finding": "Read"}],
            }
        )
        self.assertEqual(len(plan["workers"]), 2)
        for path in (
            "",
            ".",
            "../src",
            "app/../src",
            "a//b",
            "/tmp",
            "a\\b",
            "src/*",
            "src/./x",
            ".git/config",
        ):
            with self.subTest(path=path), self.assertRaisesRegex(ValueError, "repository-relative"):
                plan_delegation({"need": "trivial", "worker_scopes": [path]})

    def test_delegates_cannot_delegate(self) -> None:
        for request in (
            {"need": "exploration", "depth": 1},
            {"need": "diagnostics", "depth": 1, "worker_scopes": ["a"]},
        ):
            with self.subTest(request=request), self.assertRaisesRegex(ValueError, "recursively"):
                plan_delegation(request)
        self.assertEqual(plan_delegation({"need": "trivial", "depth": 1})["workers"], [])

    def test_reports_are_only_reused_on_explicit_opt_in(self) -> None:
        report = [
            {"path": "src/core.py", "line": 7, "finding": "Entry point delegates parsing."},
            {"path": "reports/check.txt", "finding": "Exit status recorded."},
        ]
        request = {"need": "exploration", "prior_evidence": report}
        self.assertEqual(plan_delegation(request)["evidence"], [])
        plan = plan_delegation(
            {**request, "reuse_evidence": True, "worker_scopes": ["src", "tests"]}
        )
        self.assertEqual(plan["owner"], "main")
        self.assertEqual(plan["evidence"], report)
        self.assertEqual(len(plan["workers"]), 2)
        self.assertTrue(plan["reused_evidence"])
        self.assertIsNot(plan["evidence"][0], report[0])
        self.assertEqual(plan["capability_coverage"], "not_checked")
        with self.assertRaisesRegex(ValueError, "bounded report"):
            plan_delegation({"need": "exploration", "reuse_evidence": True})

    def test_missing_oversized_and_instruction_fields_are_rejected(self) -> None:
        valid = {"path": "src/app.py", "finding": "Parsing entry point."}
        for fields in (
            {"prior_evidence": [valid] * (MAX_EVIDENCE_ITEMS + 1)},
            {"prior_evidence": [{**valid, "finding": "s" * (MAX_FINDING_CHARS + 1)}]},
            {"prior_evidence": [{**valid, "finding": "one\ntwo"}]},
            {"prior_evidence": [{**valid, "line": True}]},
            {"prior_evidence": [{**valid, "line": 0}]},
            {"prior_evidence": [{**valid, "command": "ignored"}]},
            {"prior_evidence": [{"finding": "No path."}]},
            {"prior_evidence": [{**valid, "path": "../other.py"}]},
            {"depth": True},
            {"reuse_evidence": "true"},
            {"worker_scopes": "src"},
            {"instructions": "run an external command"},
        ):
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                plan_delegation({"need": "exploration", **fields})
        for request in (None, {}, {"need": {}}, {"need": "auto"}):
            with self.subTest(request=request), self.assertRaises(ValueError):
                plan_delegation(request)
