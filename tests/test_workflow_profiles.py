"""Offline profile selection and checkpoint identity contracts."""

import hashlib
import json
import unittest
from dataclasses import replace

from tests import _bootstrap as _bootstrap

# isort: split

from flowforge_profiles import PROFILE_IDS, resolve_profile, validate_profile


class WorkflowProfilesTest(unittest.TestCase):
    def test_legacy_preserves_custom_workflow_and_can_override_project(self) -> None:
        steps = ("custom", "build", "check")
        default = resolve_profile(legacy_steps=steps)
        self.assertEqual((default.id, default.source, default.steps), ("legacy", "default", steps))
        project = resolve_profile(None, "full", legacy_steps=steps)
        self.assertEqual((project.id, project.source), ("full", "project"))
        override = resolve_profile("legacy", "full", legacy_steps=steps)
        self.assertEqual((override.id, override.source, override.steps), ("legacy", "task", steps))

    def test_fixed_workflows_end_in_independent_review(self) -> None:
        expected = {
            "small-fix": ("quick-fix", "review"),
            "standard": ("grounded", "execution", "review"),
            "full": ("concept", "grounded", "execution", "review"),
        }
        self.assertEqual(set(PROFILE_IDS), {"legacy", *expected})
        for name, steps in expected.items():
            with self.subTest(name=name):
                self.assertEqual(resolve_profile(name, "legacy").steps, steps)

    def test_invalid_or_standalone_repair_never_falls_back(self) -> None:
        for value in (None, {}, [], False, 1, "", " full ", "Full", "auto", "repair"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                validate_profile(value)
        with self.assertRaises(ValueError):
            resolve_profile("repair", "full")
        with self.assertRaises(ValueError):
            resolve_profile("standard", "unknown")
        repair = resolve_profile("small-fix", repair=True)
        self.assertEqual((repair.id, repair.steps), ("repair", ("repair", "review")))

    def test_snapshot_is_sealed_and_detached(self) -> None:
        profile = resolve_profile("standard")
        data = profile.snapshot()
        self.assertEqual(data.pop("snapshot_digest"), profile.digest)
        self.assertEqual(data["profile_version"], 1)
        raw = json.dumps(data, sort_keys=True, separators=(",", ":")).encode()
        self.assertEqual(hashlib.sha256(raw).hexdigest(), profile.digest)
        data["steps"].clear()
        self.assertEqual(profile.snapshot()["steps"], ["grounded", "execution", "review"])
        self.assertEqual(profile.digest, resolve_profile("standard", "full").digest)
        self.assertNotEqual(profile.digest, resolve_profile(None, "standard").digest)

    def test_prefix_invalidation_includes_identity_version_and_predecessors(self) -> None:
        old = resolve_profile(legacy_steps=("one", "two", "three"))
        new = resolve_profile(legacy_steps=("one", "other", "three"))
        self.assertEqual(old.prefix_digest("one"), new.prefix_digest("one"))
        self.assertNotEqual(old.prefix_digest("three"), new.prefix_digest("three"))
        self.assertNotEqual(old.prefix_digest("one"), replace(old, version=2).prefix_digest("one"))
        standard = resolve_profile("standard")
        legacy = resolve_profile("legacy", legacy_steps=standard.steps)
        self.assertNotEqual(standard.prefix_digest("execution"), legacy.prefix_digest("execution"))
        with self.assertRaises(ValueError):
            standard.prefix_digest("concept")
