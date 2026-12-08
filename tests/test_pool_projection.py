"""Read-only dependency and evidence projection for the shared task pool."""

from __future__ import annotations

import unittest
from pathlib import Path
from uuid import UUID

from tests import _bootstrap as _bootstrap

# isort: split

import flowforge_pool as pool
import flowforge_pool_models as models
from flowforge_pool_migration import TaskPolicy

PROJECT_A = UUID("11111111-1111-4111-8111-111111111111")
WORKSPACE_A = UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")
QUEUE_A = UUID("cccccccc-cccc-4ccc-8ccc-cccccccccccc")
PROJECT_B = UUID("22222222-2222-4222-8222-222222222222")
WORKSPACE_B = UUID("bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb")
QUEUE_B = UUID("dddddddd-dddd-4ddd-8ddd-dddddddddddd")
PROJECT_C = UUID("33333333-3333-4333-8333-333333333333")
WORKSPACE_C = UUID("eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee")
QUEUE_C = UUID("ffffffff-ffff-4fff-8fff-ffffffffffff")

SCOPE = "a" * 64
CRITERIA = "b" * 64
PROFILE = "c" * 64
EVIDENCE = "d" * 64


def task(project_id, workspace_id, queue_id, local_id):
    return models.TaskRef(project_id, workspace_id, queue_id, local_id)


def run(task_ref, run_id):
    return models.RunRef(task_ref, run_id)


def binding(project, project_id, workspace_id, queue_id):
    return models.IdentityBinding(
        project_name=project,
        project_id=project_id,
        workspace_id=workspace_id,
        queue_id=queue_id,
        workspace=Path(f"/tmp/{project}-workspace"),
        queue=Path(f"/tmp/{project}-tasks.jsonl"),
    )


def ready_inputs(criteria=CRITERIA):
    return {
        "scope_digest": SCOPE,
        "criteria_digest": criteria,
        "profile_digest": PROFILE,
        "preflight": "valid",
    }


def terminal_entry(run_ref):
    return {
        "runner_schema_version": 1,
        "ref": {"attempt_id": f"native-{run_ref.run_id}"},
        "phase": "terminal",
        "outcome": "succeeded",
        "platform_run_id": str(run_ref.run_id),
    }


def row(task_ref, *, revision=1, dependencies=(), status="todo", history=(), readiness=True):
    value = {
        "id": task_ref.local_id,
        "platform_schema_version": 1,
        "platform_task_ref": task_ref.to_json(),
        "platform_policy": {
            "schema_version": 1,
            "overrides": {},
            "pool": TaskPolicy(
                revision=revision,
                dependencies=tuple(dependencies),
            ).to_json(),
        },
        "status": status,
    }
    if history:
        value["history"] = list(history)
    if readiness is True:
        value["platform_readiness"] = ready_inputs()
    elif readiness:
        value["platform_readiness"] = readiness
    return value


def project(name, binding_value, rows=(), errors=()):
    return pool.PoolProjectSnapshot(
        project=name,
        binding=binding_value,
        rows=tuple(rows),
        read_errors=tuple(errors),
    )


class FakeAcceptance(pool.AcceptanceSource):
    def __init__(self, decisions=None):
        self.decisions = dict(decisions or {})

    def lookup(self, task_ref, selector):
        key = (
            task_ref,
            selector.mode,
            selector.task_revision,
            selector.criteria_digest,
        )
        if key in self.decisions:
            return self.decisions[key]
        latest = (task_ref, "latest_accepted", None, None)
        if latest in self.decisions:
            return self.decisions[latest]
        return pool.AcceptanceLookup.unaccepted("dependency_unaccepted")

    @classmethod
    def accepted(
        cls,
        task_ref,
        run_ref,
        *,
        task_revision=1,
        criteria=CRITERIA,
        evidence=EVIDENCE,
        decision="decision",
        dependency_evidence=(),
    ):
        return pool.AcceptanceLookup.accepted(
            run_ref=run_ref,
            task_revision=task_revision,
            criteria_digest=criteria,
            evidence_digest=evidence,
            decision_reference=decision,
            dependency_evidence=tuple(dependency_evidence),
        )


class PoolProjectionTests(unittest.TestCase):
    def test_cycle_and_downstream_chain_across_projects_after_filter(self):
        binding_a = binding("one", PROJECT_A, WORKSPACE_A, QUEUE_A)
        binding_b = binding("two", PROJECT_B, WORKSPACE_B, QUEUE_B)
        task_a = binding_a.task_ref("a")
        task_b = binding_b.task_ref("b")
        task_c = binding_a.task_ref("c")
        latest = models.DependencySelector("latest_accepted")
        snapshot = pool.PoolSnapshot(
            projects=(
                project(
                    "one",
                    binding_a,
                    (
                        row(task_a, dependencies=(models.Dependency(task_b, latest),)),
                        row(task_c, dependencies=(models.Dependency(task_a, latest),)),
                    ),
                ),
                project(
                    "two",
                    binding_b,
                    (row(task_b, dependencies=(models.Dependency(task_a, latest),)),),
                ),
            )
        )

        result = pool.project_pool(snapshot, FakeAcceptance())
        by_ref = {item.task: item for item in result.tasks}
        self.assertEqual(by_ref[task_a].state, "blocked")
        self.assertEqual(by_ref[task_b].state, "blocked")
        self.assertEqual(by_ref[task_c].state, "blocked")
        self.assertEqual(by_ref[task_a].reasons[0].reason, "cycle")
        self.assertEqual(by_ref[task_b].reasons[0].reason, "cycle")
        self.assertEqual(by_ref[task_c].reasons[0].reason, "cycle")
        self.assertIn(task_b, by_ref[task_a].reasons[0].path)
        self.assertIn(task_b, by_ref[task_c].reasons[0].path)

        filtered = pool.filter_pool(result, project="one", state=None)
        self.assertEqual([item.task for item in filtered.tasks], [task_a, task_c])
        self.assertTrue(all(item.state == "blocked" for item in filtered.tasks))
        self.assertTrue(
            all("cycle" in {reason.reason for reason in item.reasons} for item in filtered.tasks)
        )
        self.assertIn(
            task_b, {item.task for item in filtered.tasks} and filtered.tasks[1].reasons[0].path
        )

        second = pool.project_pool(snapshot, FakeAcceptance())
        self.assertEqual(second, result)

    def test_missing_unavailable_self_edge_distinct(self):
        binding_a = binding("one", PROJECT_A, WORKSPACE_A, QUEUE_A)
        binding_b = binding("two", PROJECT_B, WORKSPACE_B, QUEUE_B)
        task_a = binding_a.task_ref("a")
        missing = task(PROJECT_C, WORKSPACE_C, QUEUE_C, "missing")
        unavailable = binding_b.task_ref("unavailable")
        latest = models.DependencySelector("latest_accepted")
        snapshot = pool.PoolSnapshot(
            projects=(
                project(
                    "one",
                    binding_a,
                    (
                        row(
                            task_a,
                            dependencies=(
                                models.Dependency(task_a, latest),
                                models.Dependency(missing, latest),
                                models.Dependency(unavailable, latest),
                            ),
                        ),
                    ),
                ),
                project(
                    "two",
                    binding_b,
                    errors=(pool.PoolProjectError("two", "read_error", "queue unavailable"),),
                ),
            )
        )

        result = pool.project_pool(snapshot, FakeAcceptance())
        item = result.tasks[0]
        self.assertEqual(item.state, "blocked")
        reasons = {reason.reason for reason in item.reasons}
        self.assertEqual(reasons, {"missing", "unavailable", "self_edge"})
        self.assertIn("two", {error.project for error in result.project_errors})

    def test_exact_evidence_satisfies_only_matching_target(self):
        binding_a = binding("one", PROJECT_A, WORKSPACE_A, QUEUE_A)
        binding_b = binding("two", PROJECT_B, WORKSPACE_B, QUEUE_B)
        target_a = binding_b.task_ref("target-a")
        target_b = binding_b.task_ref("target-b")
        consumer_a = binding_a.task_ref("consumer-a")
        consumer_b = binding_a.task_ref("consumer-b")
        run_a = run(target_a, UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa1"))
        selector = models.DependencySelector.exact(1, CRITERIA)
        snapshot = pool.PoolSnapshot(
            projects=(
                project(
                    "one",
                    binding_a,
                    (
                        row(
                            consumer_a,
                            dependencies=(models.Dependency(target_a, selector),),
                        ),
                        row(
                            consumer_b,
                            dependencies=(models.Dependency(target_b, selector),),
                        ),
                    ),
                ),
                project(
                    "two",
                    binding_b,
                    (
                        row(target_a, history=(terminal_entry(run_a),)),
                        row(target_b, history=(terminal_entry(run_a),)),
                    ),
                ),
            )
        )
        source = FakeAcceptance(
            {
                (target_a, "exact", 1, CRITERIA): FakeAcceptance.accepted(
                    target_a, run_a, criteria=CRITERIA
                ),
                (target_b, "exact", 1, CRITERIA): FakeAcceptance.accepted(
                    target_b, run_a, criteria=CRITERIA
                ),
            }
        )

        result = pool.project_pool(snapshot, source)
        by_ref = {item.task: item for item in result.tasks}
        self.assertEqual(by_ref[consumer_a].state, "ready")
        self.assertEqual(by_ref[consumer_b].state, "blocked")
        self.assertIn("run_ref_mismatch", {reason.reason for reason in by_ref[consumer_b].reasons})

    def test_latest_acceptance_drift_revocation_and_transitive_invalidation(self):
        binding_a = binding("one", PROJECT_A, WORKSPACE_A, QUEUE_A)
        task_a = binding_a.task_ref("a")
        task_b = binding_a.task_ref("b")
        task_c = binding_a.task_ref("c")
        run_a = run(task_a, UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa1"))
        run_b = run(task_b, UUID("bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbb1"))
        latest = models.DependencySelector("latest_accepted")
        rows = (
            row(task_a, revision=1, history=(terminal_entry(run_a),), readiness=False),
            row(
                task_b,
                revision=1,
                dependencies=(models.Dependency(task_a, latest),),
                history=(terminal_entry(run_b),),
                readiness=False,
            ),
            row(
                task_c,
                revision=1,
                dependencies=(models.Dependency(task_b, latest),),
                readiness=True,
            ),
        )
        snapshot = pool.PoolSnapshot(projects=(project("one", binding_a, rows),))

        accepted = {
            (task_a, "latest_accepted", None, None): FakeAcceptance.accepted(
                task_a, run_a, dependency_evidence=()
            ),
            (task_b, "latest_accepted", None, None): FakeAcceptance.accepted(
                task_b, run_b, dependency_evidence=(run_a,)
            ),
        }
        result = pool.project_pool(snapshot, FakeAcceptance(accepted))
        by_ref = {item.task: item for item in result.tasks}
        self.assertEqual(by_ref[task_a].state, "done")
        self.assertEqual(by_ref[task_b].state, "done")
        self.assertEqual(by_ref[task_c].state, "ready")

        drifted_rows = (
            row(task_a, revision=2, history=(terminal_entry(run_a),), readiness=False),
            rows[1],
            rows[2],
        )
        drifted = pool.PoolSnapshot(projects=(project("one", binding_a, drifted_rows),))
        drift_result = pool.project_pool(drifted, FakeAcceptance(accepted))
        drift_by_ref = {item.task: item for item in drift_result.tasks}
        self.assertEqual(drift_by_ref[task_a].state, "review")
        self.assertEqual(drift_by_ref[task_b].state, "blocked")
        self.assertEqual(drift_by_ref[task_c].state, "blocked")
        self.assertIn(
            "revision_mismatch", {reason.reason for reason in drift_by_ref[task_b].reasons}
        )
        self.assertIn(
            "dependency_unaccepted", {reason.reason for reason in drift_by_ref[task_c].reasons}
        )

        revoked = dict(accepted)
        revoked[(task_a, "latest_accepted", None, None)] = pool.AcceptanceLookup.unaccepted(
            "revoked"
        )
        revoke_result = pool.project_pool(snapshot, FakeAcceptance(revoked))
        revoke_by_ref = {item.task: item for item in revoke_result.tasks}
        self.assertEqual(revoke_by_ref[task_a].state, "review")
        self.assertEqual(revoke_by_ref[task_b].state, "blocked")
        self.assertEqual(revoke_by_ref[task_c].state, "blocked")

    def test_legacy_done_has_review_without_satisfying_dependency(self):
        binding_a = binding("one", PROJECT_A, WORKSPACE_A, QUEUE_A)
        task_a = binding_a.task_ref("legacy-done")
        task_b = binding_a.task_ref("consumer")
        latest = models.DependencySelector("latest_accepted")
        snapshot = pool.PoolSnapshot(
            projects=(
                project(
                    "one",
                    binding_a,
                    (
                        row(task_a, status="done", readiness=False),
                        row(task_b, dependencies=(models.Dependency(task_a, latest),)),
                    ),
                ),
            )
        )

        result = pool.project_pool(snapshot, FakeAcceptance())
        by_ref = {item.task: item for item in result.tasks}
        self.assertEqual(by_ref[task_a].state, "review")
        self.assertEqual(by_ref[task_a].reasons[0].reason, "legacy_evidence_missing")
        self.assertEqual(by_ref[task_b].state, "blocked")
        self.assertEqual(by_ref[task_b].reasons[0].reason, "dependency_unaccepted")

    def test_long_chain_does_not_depend_on_python_recursion_limit(self):
        binding_a = binding("one", PROJECT_A, WORKSPACE_A, QUEUE_A)
        latest = models.DependencySelector("latest_accepted")
        rows: list[dict[str, object]] = []
        for index in range(1200):
            task_ref = binding_a.task_ref(f"task-{index}")
            dependencies: tuple[models.Dependency, ...] = ()
            if index:
                dependencies = (models.Dependency(binding_a.task_ref(f"task-{index - 1}"), latest),)
            rows.append(row(task_ref, dependencies=dependencies, readiness=False))

        snapshot = pool.PoolSnapshot(projects=(project("one", binding_a, rows),))
        result = pool.project_pool(snapshot, FakeAcceptance())
        self.assertEqual(len(result.tasks), 1200)
        self.assertEqual(result.tasks[0].state, "pending")
        self.assertEqual(result.tasks[0].reasons[0].reason, "readiness_missing")
        self.assertTrue(all(item.state == "blocked" for item in result.tasks[1:]))
        self.assertTrue(
            all(item.reasons[0].reason == "dependency_unaccepted" for item in result.tasks[1:])
        )


if __name__ == "__main__":
    unittest.main()
