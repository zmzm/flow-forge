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
STALE_EVIDENCE = "e" * 64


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


def readiness(criteria=CRITERIA):
    return pool.ReadinessEvidence(SCOPE, criteria, PROFILE, "valid")


def native_result(run_ref, digest=EVIDENCE):
    return pool.NativeResultEvidence(run_ref, digest)


def task_input(task_ref, *, ready=True, results=()):
    return pool.PoolTaskInput(
        task_ref,
        readiness=readiness() if ready else None,
        results=tuple(results),
    )


def dependency_evidence(run_ref, *, digest=EVIDENCE, revision=1, criteria=CRITERIA):
    return pool.DependencyEvidence(run_ref, digest, revision, criteria)


def terminal_entry(run_ref, outcome="succeeded"):
    return {
        "runner_schema_version": 1,
        "ref": {"attempt_id": f"native-{run_ref.run_id}"},
        "phase": "terminal",
        "outcome": outcome,
        "platform_run_id": str(run_ref.run_id),
    }


def running_entry(run_ref):
    return {
        "runner_schema_version": 1,
        "ref": {"attempt_id": f"native-{run_ref.run_id}"},
        "phase": "active",
        "platform_run_id": str(run_ref.run_id),
    }


def row(task_ref, *, revision=1, dependencies=(), status="todo", history=()):
    return {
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
        "history": list(history),
    }


def project(name, binding_value, rows=(), errors=(), inputs=()):
    return pool.PoolProjectSnapshot(
        project=name,
        binding=binding_value,
        rows=tuple(rows),
        read_errors=tuple(errors),
        inputs=tuple(inputs),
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

    def test_cycle_path_stays_within_its_own_scc(self):
        binding_a = binding("one", PROJECT_A, WORKSPACE_A, QUEUE_A)
        task_a = binding_a.task_ref("a")
        task_b = binding_a.task_ref("b")
        task_c = binding_a.task_ref("0")
        task_d = binding_a.task_ref("1")
        latest = models.DependencySelector("latest_accepted")
        snapshot = pool.PoolSnapshot(
            projects=(
                project(
                    "one",
                    binding_a,
                    (
                        row(task_a, dependencies=(models.Dependency(task_b, latest),)),
                        row(
                            task_b,
                            dependencies=(
                                models.Dependency(task_a, latest),
                                models.Dependency(task_c, latest),
                            ),
                        ),
                        row(task_c, dependencies=(models.Dependency(task_d, latest),)),
                        row(task_d, dependencies=(models.Dependency(task_c, latest),)),
                    ),
                ),
            )
        )

        result = pool.project_pool(snapshot, FakeAcceptance())
        by_ref = {item.task: item for item in result.tasks}
        self.assertTrue(all(item.state == "blocked" for item in result.tasks))
        self.assertEqual(by_ref[task_a].reasons[0].reason, "cycle")
        self.assertIn(task_a, by_ref[task_a].reasons[0].path)
        self.assertIn(task_b, by_ref[task_a].reasons[0].path)
        self.assertNotIn(task_c, by_ref[task_a].reasons[0].path)
        self.assertNotIn(task_d, by_ref[task_a].reasons[0].path)
        self.assertIn(task_c, by_ref[task_c].reasons[0].path)
        self.assertIn(task_d, by_ref[task_c].reasons[0].path)
        self.assertNotIn(task_a, by_ref[task_c].reasons[0].path)
        self.assertNotIn(task_b, by_ref[task_c].reasons[0].path)

    def test_cycle_routes_start_at_owner_and_use_real_edges(self):
        binding_a = binding("one", PROJECT_A, WORKSPACE_A, QUEUE_A)
        task_a = binding_a.task_ref("a")
        task_b = binding_a.task_ref("b")
        task_c = binding_a.task_ref("c")
        task_d = binding_a.task_ref("d")
        latest = models.DependencySelector("latest_accepted")
        edges = {
            task_a: (task_b,),
            task_b: (task_a, task_d),
            task_c: (task_b,),
            task_d: (task_a,),
        }
        snapshot = pool.PoolSnapshot(
            projects=(
                project(
                    "one",
                    binding_a,
                    (
                        row(task_a, dependencies=(models.Dependency(task_b, latest),)),
                        row(
                            task_b,
                            dependencies=(
                                models.Dependency(task_a, latest),
                                models.Dependency(task_d, latest),
                            ),
                        ),
                        row(task_c, dependencies=(models.Dependency(task_b, latest),)),
                        row(task_d, dependencies=(models.Dependency(task_a, latest),)),
                    ),
                ),
            )
        )

        result = pool.project_pool(snapshot, FakeAcceptance())
        by_ref = {item.task: item for item in result.tasks}
        for item in result.tasks:
            self.assertEqual(item.state, "blocked")
            path = item.reasons[0].path
            self.assertEqual(item.reasons[0].reason, "cycle")
            self.assertEqual(path[0], item.task)
            for index in range(len(path) - 1):
                source = path[index]
                target = path[index + 1]
                self.assertIn(target, edges[source])

        path_c = by_ref[task_c].reasons[0].path
        self.assertEqual(path_c[0], task_c)
        for index in range(len(path_c) - 1):
            self.assertNotEqual((path_c[index], path_c[index + 1]), (task_c, task_a))

    def test_running_cycle_member_and_downstream_keep_running_with_cycle_diagnostic(self):
        binding_a = binding("one", PROJECT_A, WORKSPACE_A, QUEUE_A)
        task_a = binding_a.task_ref("a")
        task_b = binding_a.task_ref("b")
        task_c = binding_a.task_ref("c")
        task_d = binding_a.task_ref("d")
        task_invalid = binding_a.task_ref("invalid")
        run_a = run(task_a, UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa6"))
        run_c = run(task_c, UUID("bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbb3"))
        run_invalid = run(task_invalid, UUID("cccccccc-cccc-4ccc-8ccc-cccccccccccc"))
        run_unknown = run(task_invalid, UUID("dddddddd-dddd-4ddd-8ddd-dddddddddddd"))
        latest = models.DependencySelector("latest_accepted")
        snapshot = pool.PoolSnapshot(
            projects=(
                project(
                    "one",
                    binding_a,
                    (
                        row(
                            task_a,
                            dependencies=(models.Dependency(task_b, latest),),
                            history=(running_entry(run_a),),
                        ),
                        row(task_b, dependencies=(models.Dependency(task_a, latest),)),
                        row(
                            task_c,
                            dependencies=(models.Dependency(task_b, latest),),
                            history=(running_entry(run_c),),
                        ),
                        row(task_d, dependencies=(models.Dependency(task_c, latest),)),
                        row(
                            task_invalid,
                            history=(running_entry(run_invalid),),
                        ),
                    ),
                    inputs=(
                        task_input(
                            task_invalid, ready=False, results=(native_result(run_unknown),)
                        ),
                    ),
                ),
            )
        )
        source = FakeAcceptance(
            {(task_c, "latest_accepted", None, None): FakeAcceptance.accepted(task_c, run_c)}
        )

        result = pool.project_pool(snapshot, source)
        by_ref = {item.task: item for item in result.tasks}
        self.assertEqual(by_ref[task_a].state, "running")
        self.assertEqual(by_ref[task_c].state, "running")
        for task in (task_a, task_c):
            self.assertEqual(by_ref[task].reasons[0].reason, "running")
            cycle_reasons = [reason for reason in by_ref[task].reasons if reason.reason == "cycle"]
            self.assertEqual(len(cycle_reasons), 1)
            self.assertEqual(cycle_reasons[0].path[0], task)
        self.assertEqual(by_ref[task_b].state, "blocked")
        self.assertEqual(by_ref[task_d].state, "blocked")
        self.assertEqual(by_ref[task_invalid].state, "blocked")
        self.assertEqual(by_ref[task_invalid].reasons[0].reason, "result_run_not_in_snapshot")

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
        run_id = UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa1")
        run_a = run(target_a, run_id)
        run_b = run(target_b, run_id)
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
                    inputs=(
                        task_input(consumer_a),
                        task_input(consumer_b),
                    ),
                ),
                project(
                    "two",
                    binding_b,
                    (
                        row(target_a, history=(terminal_entry(run_a),)),
                        row(target_b, history=(terminal_entry(run_b),)),
                    ),
                    inputs=(
                        task_input(target_a, ready=False, results=(native_result(run_a),)),
                        task_input(target_b, ready=False, results=(native_result(run_b),)),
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
            row(task_a, revision=1, history=(terminal_entry(run_a),)),
            row(
                task_b,
                revision=1,
                dependencies=(models.Dependency(task_a, latest),),
                history=(terminal_entry(run_b),),
            ),
            row(
                task_c,
                revision=1,
                dependencies=(models.Dependency(task_b, latest),),
            ),
        )
        inputs = (
            task_input(task_a, ready=False, results=(native_result(run_a),)),
            task_input(task_b, ready=False, results=(native_result(run_b),)),
            task_input(task_c, ready=True),
        )
        snapshot = pool.PoolSnapshot(projects=(project("one", binding_a, rows, inputs=inputs),))

        accepted = {
            (task_a, "latest_accepted", None, None): FakeAcceptance.accepted(
                task_a, run_a, dependency_evidence=()
            ),
            (task_b, "latest_accepted", None, None): FakeAcceptance.accepted(
                task_b,
                run_b,
                dependency_evidence=(dependency_evidence(run_a),),
            ),
        }
        result = pool.project_pool(snapshot, FakeAcceptance(accepted))
        by_ref = {item.task: item for item in result.tasks}
        self.assertEqual(by_ref[task_a].state, "done")
        self.assertEqual(by_ref[task_b].state, "done")
        self.assertEqual(by_ref[task_c].state, "ready")

        drifted_rows = (
            row(task_a, revision=2, history=(terminal_entry(run_a),)),
            rows[1],
            rows[2],
        )
        drifted = pool.PoolSnapshot(
            projects=(project("one", binding_a, drifted_rows, inputs=inputs),)
        )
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
                        row(task_a, status="done"),
                        row(task_b, dependencies=(models.Dependency(task_a, latest),)),
                    ),
                    inputs=(task_input(task_b),),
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
            rows.append(row(task_ref, dependencies=dependencies))

        snapshot = pool.PoolSnapshot(projects=(project("one", binding_a, rows),))
        result = pool.project_pool(snapshot, FakeAcceptance())
        self.assertEqual(len(result.tasks), 1200)
        self.assertEqual(result.tasks[0].state, "pending")
        self.assertEqual(result.tasks[0].reasons[0].reason, "readiness_missing")
        self.assertTrue(all(item.state == "blocked" for item in result.tasks[1:]))
        self.assertTrue(
            all(item.reasons[0].reason == "dependency_unaccepted" for item in result.tasks[1:])
        )

    def test_failed_terminal_native_attempt_is_not_acceptance_eligible(self):
        binding_a = binding("one", PROJECT_A, WORKSPACE_A, QUEUE_A)
        task_a = binding_a.task_ref("failed-terminal")
        run_a = run(task_a, UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa1"))
        failed_history = terminal_entry(run_a, outcome="failed")
        snapshot = pool.PoolSnapshot(
            projects=(
                project(
                    "one",
                    binding_a,
                    (row(task_a, history=(failed_history,)),),
                ),
            )
        )
        accepted = {(task_a, "latest_accepted", None, None): FakeAcceptance.accepted(task_a, run_a)}
        result = pool.project_pool(snapshot, FakeAcceptance(accepted))
        item = result.tasks[0]
        self.assertEqual(item.state, "blocked")
        self.assertIn("native_failed", {reason.reason for reason in item.reasons})

    def test_exact_selector_requires_exact_revision(self):
        binding_a = binding("one", PROJECT_A, WORKSPACE_A, QUEUE_A)
        target = binding_a.task_ref("target")
        consumer = binding_a.task_ref("consumer")
        run_target = run(target, UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa2"))
        selector = models.DependencySelector.exact(1, CRITERIA)
        snapshot = pool.PoolSnapshot(
            projects=(
                project(
                    "one",
                    binding_a,
                    (
                        row(target, revision=2, history=(terminal_entry(run_target),)),
                        row(consumer, dependencies=(models.Dependency(target, selector),)),
                    ),
                    inputs=(
                        task_input(target, ready=False, results=(native_result(run_target),)),
                        task_input(consumer),
                    ),
                ),
            )
        )
        source = FakeAcceptance(
            {
                (target, "exact", 1, CRITERIA): FakeAcceptance.accepted(
                    target, run_target, task_revision=2
                )
            }
        )
        result = pool.project_pool(snapshot, source)
        by_ref = {item.task: item for item in result.tasks}
        self.assertEqual(by_ref[consumer].state, "blocked")
        self.assertIn("revision_mismatch", {reason.reason for reason in by_ref[consumer].reasons})

    def test_unsupported_schema_is_typed_reason(self):
        binding_a = binding("one", PROJECT_A, WORKSPACE_A, QUEUE_A)
        task_a = binding_a.task_ref("bad-schema")
        bad_row = row(task_a)
        bad_row["platform_schema_version"] = 2
        snapshot = pool.PoolSnapshot(projects=(project("one", binding_a, (bad_row,)),))
        result = pool.project_pool(snapshot, FakeAcceptance())
        item = result.tasks[0]
        self.assertEqual(item.state, "blocked")
        self.assertEqual(item.reasons[0].reason, "unsupported_schema")
        self.assertEqual(result.project_errors[0].reason, "unsupported_schema")

    def test_terminal_acceptance_reason_is_preserved(self):
        binding_a = binding("one", PROJECT_A, WORKSPACE_A, QUEUE_A)
        task_a = binding_a.task_ref("terminal")
        run_a = run(task_a, UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa3"))
        snapshot = pool.PoolSnapshot(
            projects=(
                project(
                    "one",
                    binding_a,
                    (row(task_a, revision=2, history=(terminal_entry(run_a),)),),
                    inputs=(task_input(task_a, ready=False, results=(native_result(run_a),)),),
                ),
            )
        )
        source = FakeAcceptance(
            {
                (task_a, "latest_accepted", None, None): FakeAcceptance.accepted(
                    task_a, run_a, task_revision=1
                )
            }
        )
        result = pool.project_pool(snapshot, source)
        item = result.tasks[0]
        self.assertEqual(item.state, "review")
        self.assertIn("revision_mismatch", {reason.reason for reason in item.reasons})

    def test_stale_current_result_digest_blocks_acceptance(self):
        binding_a = binding("one", PROJECT_A, WORKSPACE_A, QUEUE_A)
        task_a = binding_a.task_ref("stale-current")
        run_a = run(task_a, UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa4"))
        snapshot = pool.PoolSnapshot(
            projects=(
                project(
                    "one",
                    binding_a,
                    (row(task_a, history=(terminal_entry(run_a),)),),
                    inputs=(
                        task_input(
                            task_a,
                            ready=False,
                            results=(native_result(run_a, STALE_EVIDENCE),),
                        ),
                    ),
                ),
            )
        )
        source = FakeAcceptance(
            {
                (task_a, "latest_accepted", None, None): FakeAcceptance.accepted(
                    task_a, run_a, evidence=EVIDENCE
                )
            }
        )
        result = pool.project_pool(snapshot, source)
        item = result.tasks[0]
        self.assertEqual(item.state, "review")
        self.assertIn("result_digest_mismatch", {reason.reason for reason in item.reasons})

    def test_conflicting_duplicate_result_run_refs_are_rejected(self):
        binding_a = binding("one", PROJECT_A, WORKSPACE_A, QUEUE_A)
        task_a = binding_a.task_ref("duplicate-result")
        run_a = run(task_a, UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa7"))

        with self.assertRaises(ValueError) as raised:
            pool.PoolTaskInput(
                task_a,
                readiness=None,
                results=(
                    native_result(run_a, EVIDENCE),
                    native_result(run_a, STALE_EVIDENCE),
                ),
            )

        self.assertIn("PoolTaskInput.results must contain unique RunRefs", str(raised.exception))

    def test_downstream_captured_digest_stale_invalidates_acceptance(self):
        binding_a = binding("one", PROJECT_A, WORKSPACE_A, QUEUE_A)
        task_a = binding_a.task_ref("upstream")
        task_b = binding_a.task_ref("downstream")
        run_a = run(task_a, UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa5"))
        run_b = run(task_b, UUID("bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbb2"))
        latest = models.DependencySelector("latest_accepted")
        rows = (
            row(task_a, history=(terminal_entry(run_a),)),
            row(
                task_b,
                dependencies=(models.Dependency(task_a, latest),),
                history=(terminal_entry(run_b),),
            ),
        )
        old_inputs = (
            task_input(task_a, ready=False, results=(native_result(run_a, EVIDENCE),)),
            task_input(task_b, ready=False, results=(native_result(run_b),)),
        )
        new_inputs = (
            task_input(task_a, ready=False, results=(native_result(run_a, STALE_EVIDENCE),)),
            old_inputs[1],
        )
        accepted = {
            (task_a, "latest_accepted", None, None): FakeAcceptance.accepted(
                task_a, run_a, evidence=EVIDENCE
            ),
            (task_b, "latest_accepted", None, None): FakeAcceptance.accepted(
                task_b,
                run_b,
                dependency_evidence=(dependency_evidence(run_a, digest=EVIDENCE),),
            ),
        }
        old_snapshot = pool.PoolSnapshot(
            projects=(project("one", binding_a, rows, inputs=old_inputs),)
        )
        old_result = pool.project_pool(old_snapshot, FakeAcceptance(accepted))
        old_by_ref = {item.task: item for item in old_result.tasks}
        self.assertEqual(old_by_ref[task_a].state, "done")
        self.assertEqual(old_by_ref[task_b].state, "done")

        changed = dict(accepted)
        changed[(task_a, "latest_accepted", None, None)] = FakeAcceptance.accepted(
            task_a, run_a, evidence=STALE_EVIDENCE
        )
        new_snapshot = pool.PoolSnapshot(
            projects=(project("one", binding_a, rows, inputs=new_inputs),)
        )
        new_result = pool.project_pool(new_snapshot, FakeAcceptance(changed))
        new_by_ref = {item.task: item for item in new_result.tasks}
        self.assertEqual(new_by_ref[task_a].state, "done")
        self.assertEqual(new_by_ref[task_b].state, "review")
        self.assertIn(
            "dependency_evidence_mismatch",
            {reason.reason for reason in new_by_ref[task_b].reasons},
        )


if __name__ == "__main__":
    unittest.main()
