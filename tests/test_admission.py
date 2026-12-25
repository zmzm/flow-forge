"""Fresh native admission uses only disposable projects and never calls OpenCode."""

import os
import subprocess
from dataclasses import replace
from uuid import uuid4

from tests import _bootstrap as _bootstrap

# isort: split

from flowforge_admission import _injected, admission, candidate, validate_pipeline
from flowforge_pool_models import Dependency, DependencySelector, TaskRef
from flowforge_storage import acquire_execution, atomic_json, read_tasks_jsonl, write_tasks_jsonl
from pipeline_runner import build_pipeline_steps
from tests.support.projects import ProjectCase


class AdmissionTests(ProjectCase):
    def setUp(self):
        super().setUp()
        os.environ["HOME"] = str(self.base)
        os.environ["XDG_CONFIG_HOME"] = str(self.base / ".config")
        self.git("init", "-q")
        self.git("commit", "--allow-empty", "-qm", "base")
        self.document = self.task()
        self.task("b")
        self.invoke("sync", "--project", "one")
        self.invoke("pool", "import", "--project", "one", "--apply", "--actor", "fixture")
        self.queue = self.context.tasks_file
        self.rows = read_tasks_jsonl(self.queue)
        self.row, self.other = self.rows
        self.task_ref = TaskRef.from_json(self.row["platform_task_ref"])

    def git(self, *args):
        subprocess.run(
            ["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid", *args],
            check=True,
            cwd=self.workspace,
        )

    def refresh(self):
        return admission("one", self.task_ref)

    def test_only_one_explicit_task_rechecked_under_lease(self):
        before = self.queue.read_bytes()
        result = candidate("one", self.row["id"])
        self.assertEqual(result.target.profile, "legacy")
        self.assertEqual([r.task for r in result.pool.tasks if r.state == "ready"], [self.task_ref])
        self.assertEqual(result.required_seconds, 1)
        self.assertIsNone(result.required_cost_micros)
        lease = acquire_execution(self.context)
        assert lease is not None
        self.addCleanup(lease.close)
        self.assertEqual(self.refresh(), result)
        self.assertEqual(self.queue.read_bytes(), before)
        lease.assert_held(self.context)

    def test_wrong_scope_partial_import_and_busy_queue(self):
        with self.assertRaisesRegex(ValueError, "scope"):
            admission("one", replace(self.task_ref, queue_id=uuid4()))
        self.other["status"] = "running"
        write_tasks_jsonl(self.queue, self.rows)
        with self.assertRaisesRegex(ValueError, "running"):
            self.refresh()
        self.rows[1] = {"id": "legacy", "task_file": "x", "status": "todo"}
        write_tasks_jsonl(self.queue, self.rows)
        with self.assertRaisesRegex(ValueError, "fully imported"):
            self.refresh()

    def test_stale_source_and_workspace_changes(self):
        original = self.refresh().target
        (self.workspace / "untracked").touch()
        with self.assertRaisesRegex(ValueError, "clean"):
            self.refresh()
        self.git("add", "untracked")
        self.git("commit", "-qm", "changed")
        self.assertNotEqual(
            original.readiness.scope_digest, self.refresh().target.readiness.scope_digest
        )
        self.document.write_text("changed after sync")
        with self.assertRaisesRegex(ValueError, "stale"):
            self.refresh()

    def test_profile_binds_agent_model_and_project_configuration(self):
        def digest():
            return self.refresh().target.readiness.profile_digest

        initial = digest()
        agent = self.library / "agents/concept-plan.md"
        agent.write_text(agent.read_text() + "\nnew instructions")
        changed = digest()
        self.assertNotEqual(initial, changed)
        steps = self.workflow("default")
        configured = digest()
        self.assertNotEqual(changed, configured)
        steps[0]["model"] = "fixture/alternate"
        atomic_json(self.root / "workflows/default.json", {"steps": steps})
        self.assertNotEqual(configured, digest())
        steps[0]["requires"] = ["isolation"]
        atomic_json(self.root / "workflows/default.json", {"steps": steps})
        with self.assertRaisesRegex(ValueError, "required capabilities"):
            self.refresh()

    def test_ignored_project_and_user_inputs_change_readiness_without_writes(self):
        (self.workspace / ".git/info/exclude").write_text(".opencode/\n")
        project = self.workspace / ".opencode/agents/extra.md"
        user = self.base / ".config/opencode/opencode.json"
        project.parent.mkdir(parents=True)
        user.parent.mkdir(parents=True)
        project.write_text("first prompt")
        user.write_text("{}")
        initial = self.refresh().target.readiness
        project.write_text("updated prompt")
        changed = self.refresh().target.readiness
        self.assertNotEqual(initial.profile_digest, changed.profile_digest)
        user.write_text('{"model":"fixture/alternate"}')
        before = {p: p.read_bytes() for p in self.base.rglob("*") if p.is_file()}
        self.assertNotEqual(changed.profile_digest, self.refresh().target.readiness.profile_digest)
        self.assertEqual(before, {p: p.read_bytes() for p in self.base.rglob("*") if p.is_file()})

    def test_selected_pipeline_bound_before_mutation_and_at_spawn(self):
        grant = self.refresh().target
        steps = build_pipeline_steps(task=self.row, task_file=self.document, context=self.context)
        validate_pipeline(self.context, grant, self.row, steps, initial=True)
        running = dict(self.row, status="running")
        validate_pipeline(self.context, grant, running, steps, initial=False)
        for actual in [steps[1:], [dict(steps[0], model="other"), *steps[1:]]]:
            with self.assertRaisesRegex(ValueError, "pipeline"):
                validate_pipeline(self.context, grant, running, actual, initial=False)
        with self.assertRaisesRegex(ValueError, "complete workflow"):
            validate_pipeline(
                self.context, grant, dict(running, run_steps=["execution"]), steps, initial=False
            )
        self.document.write_text("changed")
        with self.assertRaisesRegex(ValueError, "stale"):
            validate_pipeline(self.context, grant, running, steps, initial=False)

    def test_injected_path_substitution_cannot_match_literal_placeholder(self):
        path = self.library / "resource.md"
        path.write_text(str(self.library))
        before = _injected(self.context, self.library)
        path.write_text("{{run_config}}")
        self.assertNotEqual(before, _injected(self.context, self.library))

    def test_project_json_supports_verified_unicode_reference(self):
        prompt = self.workspace / ".opencode/prompts/café.md"
        prompt.parent.mkdir(parents=True)
        prompt.write_text("reviewed")
        resource = self.library / "resources/config.json"
        resource.parent.mkdir(exist_ok=True)
        resource.write_text("[]")
        (self.workspace / "opencode.json").write_text(
            '{"agent":{"extra":{"prompt":"{file:.opencode/prompts/café.md}"}}}'
        )
        self.git("add", ".")
        self.git("commit", "-qm", "add verified prompt")
        self.refresh()

    def test_decoded_json_reference_requires_verified_target(self):
        external = self.base / "outside.md"
        external.write_text("external instructions")
        config = self.workspace / "opencode.json"
        config.write_text('{"agent":{"extra":{"prompt":"\\u007bfile:' + str(external) + '}"}}}')
        self.git("add", "opencode.json")
        self.git("commit", "-qm", "add external instruction")
        with self.assertRaisesRegex(ValueError, "outside verified"):
            self.refresh()

    def test_external_prompt_cannot_supply_unbound_instructions(self):
        external = self.base / "outside.md"
        external.write_text("external instructions")
        definition = self.library / "agents/concept-plan.md"
        with definition.open("a") as out:
            out.write("{file:" + str(external) + "}")
        with self.assertRaisesRegex(ValueError, "outside verified"):
            self.refresh()
        resource = self.library / "resources/inside.md"
        resource.parent.mkdir(exist_ok=True)
        resource.write_text("first")
        definition.write_text(definition.read_text().replace(str(external), str(resource)))
        before = self.refresh().target
        resource.write_text("second")
        self.assertNotEqual(before, self.refresh().target)

    def test_trello_and_dependencies_cannot_use_native_preflight(self):
        self.row["trello_binding"] = {}
        write_tasks_jsonl(self.queue, self.rows)
        with self.assertRaisesRegex(ValueError, "Trello intake"):
            self.refresh()
        del self.row["trello_binding"]
        self.other["status"] = "done"
        dependency = Dependency(
            TaskRef.from_json(self.other["platform_task_ref"]),
            DependencySelector("latest_accepted"),
        )
        self.row["platform_policy"]["pool"]["dependencies"] = [dependency.to_json()]
        write_tasks_jsonl(self.queue, self.rows)
        with self.assertRaisesRegex(ValueError, "dependencies"):
            self.refresh()

    def test_disallows_offline_only_workflows(self):
        self.row["platform_policy"]["pool"]["profile"] = {"name": "standard", "revision": 1}
        write_tasks_jsonl(self.queue, self.rows)
        with self.assertRaisesRegex(ValueError, "isolated offline pilot"):
            self.refresh()
