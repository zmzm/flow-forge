"""Runner binding, configuration and fingerprint contracts."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

import pipeline_runner
from flowforge_config import RuntimeContext
from flowforge_models import StepConfig
from flowforge_runner_config import (
    fingerprint_native_inputs,
    required_capabilities,
    resolve_step,
    snapshot_reusable,
)
from flowforge_workflows import normalize_step_configs, read_step_configs, write_step_configs


class RunnerConfigurationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="flowforge-runner-config-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.context = RuntimeContext(
            project_id="test",
            workspace=self.workspace,
            tasks_file=self.root / "tasks.jsonl",
            runs_dir=self.root / "runs",
            config_dir=self.root / "config",
        )

    def write_agent(self, name: str, model: str | None = None) -> None:
        path = self.workspace / ".opencode" / "agents" / f"{name}.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        frontmatter = "---\ndescription: fixture\nmode: primary\n"
        if model:
            frontmatter += f"model: {model}\n"
        path.write_text(frontmatter + "---\nfixture body\n", encoding="utf-8")

    def test_legacy_normalization_unchanged(self) -> None:
        raw_steps = [
            "concept",
            {"id": "grounded"},
            {
                "id": "custom",
                "label": "Custom",
                "agent": "custom-agent",
                "model": "fixture/model",
                "agents": ["other-agent", "custom-agent", ""],
            },
        ]

        self.assertEqual(
            normalize_step_configs(raw_steps),
            [
                {"id": "concept", "label": "Business plan", "agent": "concept-plan"},
                {"id": "grounded", "label": "Technical plan", "agent": "grounded-hard"},
                {
                    "id": "custom",
                    "label": "Custom",
                    "agent": "custom-agent",
                    "model": "fixture/model",
                    "agents": ["other-agent"],
                },
            ],
        )

    def test_codex_binding_is_explicit(self) -> None:
        raw_steps = [
            {
                "id": "concept",
                "label": "Plan",
                "runner": "codex",
                "role": "planner",
                "native_binding": "runtime",
                "requires": ["instructions"],
            }
        ]
        self.assertEqual(normalize_step_configs(raw_steps)[0].get("agent"), None)

        for overrides in (
            {"runner": "codex", "native_binding": "runtime"},
            {"runner": "codex", "role": "planner"},
            {"runner": "codex", "role": "planner", "native_binding": "profile"},
            {
                "runner": "codex",
                "role": "planner",
                "native_binding": "runtime",
                "agent": "concept-plan",
            },
            {
                "runner": "codex",
                "role": "planner",
                "native_binding": "runtime",
                "agents": ["concept-plan"],
            },
            {"runner": "unknown", "role": "planner", "native_binding": "runtime"},
        ):
            with self.subTest(overrides=overrides), self.assertRaises(ValueError):
                normalize_step_configs([{"id": "concept", "label": "Plan", **overrides}])

    def test_codex_does_not_inherit_builtin_agent(self) -> None:
        raw_steps = [
            {
                "id": "concept",
                "label": "Plan",
                "runner": "codex",
                "role": "planner",
                "native_binding": "runtime",
            }
        ]
        steps = normalize_step_configs(raw_steps)
        self.assertNotIn("agent", steps[0])

        path = self.root / "workflow.json"
        write_step_configs(steps, path)
        persisted = read_step_configs(path)
        self.assertEqual(persisted, steps)
        self.assertNotIn("agent", persisted[0])

    def test_workflow_roundtrip_keeps_runner_fields(self) -> None:
        steps: list[StepConfig] = [
            {
                "id": "review",
                "label": "Review",
                "runner": "codex",
                "role": "reviewer",
                "native_binding": "runtime",
                "model": "requested-model",
                "requires": ["instructions"],
            },
            {
                "id": "execution",
                "label": "Execution",
                "runner": "opencode",
                "role": "executor",
                "agent": "execution-plan",
            },
        ]
        path = self.root / "workflow.json"

        write_step_configs(steps, path)

        self.assertEqual(read_step_configs(path), steps)

    def test_resolution_precedence_has_provenance(self) -> None:
        self.write_agent("native-agent", "fixture/native")
        self.write_agent("task-agent", "fixture/task")
        step: StepConfig = {
            "id": "planner",
            "label": "Label",
            "agent": "native-agent",
            "model": "fixture/step",
        }
        task = {
            "platform_policy": {
                "schema_version": 1,
                "overrides": {"model": "fixture/task", "agents": {"planner": "task-agent"}},
            }
        }

        snapshot = resolve_step(self.context, task, step)

        self.assertEqual(snapshot.model, "fixture/step")
        self.assertEqual(snapshot.native_binding, "task-agent")
        self.assertEqual(snapshot.resolved_from["model"], "task_step")
        self.assertEqual(snapshot.resolved_from["native_binding"], "task")

        step.pop("model")
        snapshot = resolve_step(self.context, task, step)
        self.assertEqual(snapshot.model, "fixture/task")
        self.assertEqual(snapshot.resolved_from["model"], "task")

        task["platform_policy"]["overrides"].pop("model")
        snapshot = resolve_step(self.context, task, step)
        self.assertEqual(snapshot.model, "fixture/task")
        self.assertEqual(snapshot.native_binding, "task-agent")
        self.assertEqual(snapshot.resolved_from["model"], "native")
        self.assertEqual(snapshot.resolved_from["native_binding"], "task")

        task["platform_policy"]["overrides"] = {}
        snapshot = resolve_step(self.context, task, step)
        self.assertEqual(snapshot.model, "fixture/native")
        self.assertEqual(snapshot.native_binding, "native-agent")
        self.assertEqual(snapshot.resolved_from["model"], "native")
        self.assertEqual(snapshot.resolved_from["native_binding"], "task_step")

    def test_model_instructions_binding_changes_digest(self) -> None:
        instructions = self.root / "instructions.json"
        instructions.write_text(
            json.dumps({"instruction": "same"}, sort_keys=True, indent=2) + "\n",
            encoding="utf-8",
        )
        task = {
            "platform_policy": {
                "schema_version": 1,
                "overrides": {"instructions": [str(instructions)]},
            }
        }
        step: StepConfig = {
            "id": "planner",
            "label": "Label",
            "runner": "codex",
            "role": "planner",
            "native_binding": "runtime",
        }

        first = resolve_step(self.context, task, step)
        instructions.write_text(
            json.dumps({"instruction": "same"}, sort_keys=True, separators=(",", ":")),
            encoding="utf-8",
        )
        semantically_same = resolve_step(self.context, task, step)
        self.assertEqual(first.instructions_digest, semantically_same.instructions_digest)
        self.assertEqual(first.digest, semantically_same.digest)

        instructions.write_text(
            json.dumps({"instruction": "changed"}, sort_keys=True), encoding="utf-8"
        )
        changed_instructions = resolve_step(self.context, task, step)
        self.assertNotEqual(first.instructions_digest, changed_instructions.instructions_digest)
        self.assertNotEqual(first.digest, changed_instructions.digest)

        task["platform_policy"]["overrides"]["model"] = "fixture/model"
        changed_model = resolve_step(self.context, task, step)
        self.assertNotEqual(changed_instructions.digest, changed_model.digest)
        self.assertEqual(changed_model.resolved_from["model"], "task:requested")

        changed_label = resolve_step(self.context, task, {**step, "label": "Display only"})
        self.assertEqual(changed_model.digest, changed_label.digest)

    def test_missing_instruction_evidence_forbids_reuse(self) -> None:
        missing = self.root / "missing.json"
        task = {
            "platform_policy": {
                "schema_version": 1,
                "overrides": {"instructions": [str(missing)]},
            }
        }
        step: StepConfig = {
            "id": "planner",
            "label": "Label",
            "runner": "codex",
            "role": "planner",
            "native_binding": "runtime",
        }

        self.assertIsNone(fingerprint_native_inputs([missing]))
        snapshot = resolve_step(self.context, task, step)
        self.assertIsNone(snapshot.instructions_digest)
        self.assertIn("instructions", required_capabilities(step))
        self.assertEqual(snapshot.resolved_from["instructions_digest"], "unknown")
        self.assertFalse(snapshot_reusable(snapshot))

    def test_instruction_fingerprints_preserve_markdown_meaning(self) -> None:
        instructions = self.root / "instructions.md"
        instructions.write_text("first  \nsecond\n")
        first = fingerprint_native_inputs([instructions])
        instructions.write_text("first\nsecond\n")
        self.assertNotEqual(first, fingerprint_native_inputs([instructions]))

    def test_nonregular_instruction_file_is_unverified(self) -> None:
        fifo = self.root / "instructions.md"
        os.mkfifo(fifo)
        with mock.patch.object(Path, "read_bytes", side_effect=AssertionError("opened FIFO")):
            self.assertIsNone(fingerprint_native_inputs([fifo]))

    def test_task_override_cannot_reclassify_opencode_agent_as_codex(self) -> None:
        task = {
            "platform_policy": {
                "schema_version": 1,
                "overrides": {"runner": "codex", "role": "planner", "native_binding": "runtime"},
            },
        }
        with self.assertRaisesRegex(ValueError, "OpenCode agent"):
            resolve_step(self.context, task, {"id": "plan", "label": "Plan", "agent": "planner"})

    def test_pool_extension_requires_object_and_valid_platform_schema(self) -> None:
        self.write_agent("planner", "fixture/local")
        step: StepConfig = {"id": "plan", "label": "Plan", "agent": "planner"}
        pool = {"revision": 1, "dependencies": []}
        valid = {
            "platform_schema_version": 1,
            "platform_policy": {
                "schema_version": 1,
                "overrides": {"model": "fixture/override"},
                "pool": pool,
            },
        }
        self.assertEqual(resolve_step(self.context, valid, step).model, "fixture/override")

        for task in (
            {
                "platform_policy": {
                    "schema_version": 1,
                    "overrides": {},
                    "pool": pool,
                }
            },
            {
                "platform_schema_version": 1,
                "platform_policy": {"schema_version": 1, "pool": []},
            },
            {
                "platform_schema_version": True,
                "platform_policy": {"schema_version": 1, "pool": pool},
            },
            {
                "platform_schema_version": 2,
                "platform_policy": {"schema_version": 1, "pool": pool},
            },
        ):
            with self.subTest(task=task), self.assertRaises(ValueError):
                resolve_step(self.context, task, step)

    def test_selected_central_definition_supplies_opencode_model(self) -> None:
        self.write_agent("planner", "fixture/local")
        library = self.root / "library"
        central = library / "agents" / "planner.md"
        central.parent.mkdir(parents=True)
        central.write_text(
            "---\ndescription: fixture\nmode: primary\nmodel: fixture/central\n---\nPlan."
        )
        context = replace(self.context, agents_dir=library, project_agents=True)
        step: StepConfig = {"id": "plan", "label": "Plan", "agent": "planner"}
        self.assertEqual(resolve_step(context, {}, step).model, "fixture/local")
        (self.workspace / ".opencode" / "agents" / "planner.md").unlink()
        snapshot = resolve_step(context, {}, step)
        self.assertEqual(snapshot.model, "fixture/central")
        self.assertEqual(snapshot.resolved_from["model"], "native")
        self.assertEqual(snapshot.resolved_from["instructions_digest"], "native_reference")
        central.write_text(central.read_text() + "\nNew instructions.")
        changed = resolve_step(context, {}, step)
        self.assertNotEqual(snapshot.instructions_digest, changed.instructions_digest)
        self.assertNotEqual(snapshot.digest, changed.digest)

    def test_codex_home_must_be_explicit_absolute(self) -> None:
        step: StepConfig = {
            "id": "planner",
            "label": "Label",
            "runner": "codex",
            "role": "planner",
            "native_binding": "runtime",
        }
        task: dict[str, object] = {}

        with mock.patch.dict(os.environ, {"CODEX_HOME": str(self.root / "process-home")}):
            without_home = resolve_step(self.context, task, step)

        self.assertIsNone(without_home.config_digest)
        self.assertEqual(without_home.resolved_from["codex_home"], "unknown")
        self.assertIn("codex_home", required_capabilities(step))
        explicit_home = self.root / "explicit-home"
        with mock.patch.dict(os.environ, {"CODEX_HOME": str(self.root / "process-home")}):
            with_home = resolve_step(
                RuntimeContext(
                    project_id="test",
                    workspace=self.workspace,
                    tasks_file=self.root / "tasks.jsonl",
                    runs_dir=self.root / "runs",
                    config_dir=self.root / "config",
                    codex_home=explicit_home,
                ),
                task,
                step,
            )
        self.assertIsNone(with_home.config_digest)
        self.assertEqual(with_home.resolved_from["codex_home"], "project")
        self.assertFalse(explicit_home.exists())

    def test_codex_snapshot_combines_explicit_and_automatic_requirements(self) -> None:
        step: StepConfig = {
            "id": "planner",
            "label": "Label",
            "runner": "codex",
            "role": "planner",
            "native_binding": "runtime",
            "requires": ["auth"],
        }

        snapshot = resolve_step(self.context, {}, step)

        self.assertEqual(
            snapshot.requires,
            {"model", "instructions", "config", "codex_home", "auth"},
        )
        self.assertEqual(snapshot.requires, required_capabilities(step, runner="codex"))

    def test_codex_step_is_excluded_from_opencode_agent_mapping(self) -> None:
        step: StepConfig = {
            "id": "planner",
            "label": "Label",
            "runner": "codex",
            "role": "planner",
            "native_binding": "runtime",
        }
        self.assertEqual(pipeline_runner.task_agents({}, [step]), {})

    def test_codex_workflow_requires_registered_runtime_in_legacy_pipeline(self) -> None:
        path = self.root / "steps.json"
        write_step_configs(
            [
                {
                    "id": "plan",
                    "label": "Plan",
                    "runner": "codex",
                    "role": "planner",
                    "native_binding": "runtime",
                }
            ],
            path,
        )
        source = self.root / "task.md"
        source.write_text("task")
        context = replace(self.context, legacy=True, workflow_file=path)
        with self.assertRaisesRegex(ValueError, "registered project"):
            pipeline_runner.build_pipeline_steps(task={}, task_file=source, context=context)


if __name__ == "__main__":
    unittest.main()
