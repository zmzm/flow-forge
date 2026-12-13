"""Read-only projection of the shared task pool and dependency evidence.

The module never writes queue, identity, history or acceptance data.  It computes
one deterministic view from a caller-supplied ``PoolSnapshot`` and an
``AcceptanceSource``.  Graph and evidence failures are collected for every task
before ``filter_pool`` narrows the already-computed result.
"""

from __future__ import annotations

import heapq
from collections import deque
from dataclasses import dataclass, field
from typing import Literal, Protocol
from uuid import UUID

import flowforge_attempts as attempts
import flowforge_pool_migration as migration
import flowforge_pool_models as models
import flowforge_runner_config as runner_config

PoolState = Literal["pending", "ready", "review", "blocked", "running", "done"]
AcceptanceState = Literal["accepted", "unaccepted", "unavailable"]

_POOL_STATES = frozenset({"pending", "ready", "review", "blocked", "running", "done"})
_ACCEPTANCE_STATES = frozenset({"accepted", "unaccepted", "unavailable"})
_RUNNING_PHASES = frozenset({"prepared", "active"})
_NATIVE_FAILURES = frozenset({"failed", "cancelled", "timed_out"})


class _PoolRowError(ValueError):
    def __init__(self, reason: str, message: str):
        self.reason = reason
        super().__init__(message)


def _digest(value: object, label: str) -> str:
    if not isinstance(value, str) or len(value) != 64:
        raise ValueError(f"{label} must be lowercase SHA-256 hex")
    if any(character not in models.SHA256_PATTERN for character in value):
        raise ValueError(f"{label} must be lowercase SHA-256 hex")
    return value


def _task_key(task: models.TaskRef) -> tuple[str, str, str, str]:
    return (
        str(task.project_id),
        str(task.workspace_id),
        str(task.queue_id),
        task.local_id,
    )


def _run_key(run_ref: models.RunRef) -> tuple[tuple[str, str, str, str], str]:
    return (_task_key(run_ref.task), str(run_ref.run_id))


def _path_key(path: tuple[models.TaskRef, ...]) -> tuple[tuple[str, str, str, str], ...]:
    return tuple(_task_key(task) for task in path)


@dataclass(frozen=True)
class PoolProjectError:
    project: str
    reason: str
    detail: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.project, str) or not self.project:
            raise ValueError("PoolProjectError.project must be a non-empty string")
        if not isinstance(self.reason, str) or not self.reason:
            raise ValueError("PoolProjectError.reason must be a non-empty string")
        if not isinstance(self.detail, str):
            raise ValueError("PoolProjectError.detail must be a string")


@dataclass(frozen=True)
class ReadinessEvidence:
    """Explicit, externally verified readiness inputs for the future dispatcher."""

    scope_digest: str
    criteria_digest: str
    profile_digest: str
    preflight: str

    def __post_init__(self) -> None:
        _digest(self.scope_digest, "ReadinessEvidence.scope_digest")
        _digest(self.criteria_digest, "ReadinessEvidence.criteria_digest")
        _digest(self.profile_digest, "ReadinessEvidence.profile_digest")
        if self.preflight != "valid":
            raise ValueError("ReadinessEvidence.preflight must be 'valid'")


@dataclass(frozen=True)
class NativeResultEvidence:
    """A verified current native result digest for one bound RunRef."""

    run_ref: models.RunRef
    result_digest: str

    def __post_init__(self) -> None:
        if not isinstance(self.run_ref, models.RunRef):
            raise ValueError("NativeResultEvidence.run_ref must be a RunRef")
        _digest(self.result_digest, "NativeResultEvidence.result_digest")


@dataclass(frozen=True)
class PoolTaskInput:
    """Explicit verified projection inputs for one scoped task.

    Readiness and current result digests are never inferred from queue row extras.
    """

    task: models.TaskRef
    readiness: ReadinessEvidence | None = None
    results: tuple[NativeResultEvidence, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.task, models.TaskRef):
            raise ValueError("PoolTaskInput.task must be a TaskRef")
        if self.readiness is not None and not isinstance(self.readiness, ReadinessEvidence):
            raise ValueError("PoolTaskInput.readiness must be ReadinessEvidence or None")
        if not isinstance(self.results, tuple) or not all(
            isinstance(result, NativeResultEvidence) for result in self.results
        ):
            raise ValueError("PoolTaskInput.results must be typed NativeResultEvidence")
        if any(result.run_ref.task != self.task for result in self.results):
            raise ValueError("PoolTaskInput.results must belong to the same TaskRef")
        run_refs = [result.run_ref for result in self.results]
        if len(set(run_refs)) != len(run_refs):
            raise ValueError("PoolTaskInput.results must contain unique RunRefs")


@dataclass(frozen=True)
class PoolProjectSnapshot:
    """One registered project's atomic queue snapshot.

    ``rows`` is the queue as read by storage, and ``read_errors`` records an
    explicit failure to read that project.  A missing binding means the project
    is not imported and none of its legacy rows are addressable pool targets.
    ``inputs`` contains explicitly verified readiness/current-result inputs.
    """

    project: str
    binding: models.IdentityBinding | None = None
    rows: tuple[dict[str, object], ...] = ()
    read_errors: tuple[PoolProjectError, ...] = ()
    inputs: tuple[PoolTaskInput, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.project, str) or not self.project:
            raise ValueError("PoolProjectSnapshot.project must be a non-empty string")
        if self.binding is not None and not isinstance(self.binding, models.IdentityBinding):
            raise ValueError("PoolProjectSnapshot.binding must be an IdentityBinding or None")
        if not isinstance(self.rows, tuple) or not all(isinstance(row, dict) for row in self.rows):
            raise ValueError("PoolProjectSnapshot.rows must be a tuple of row dicts")
        if not isinstance(self.read_errors, tuple) or not all(
            isinstance(error, PoolProjectError) for error in self.read_errors
        ):
            raise ValueError("PoolProjectSnapshot.read_errors must be typed PoolProjectErrors")
        if not isinstance(self.inputs, tuple) or not all(
            isinstance(item, PoolTaskInput) for item in self.inputs
        ):
            raise ValueError("PoolProjectSnapshot.inputs must be typed PoolTaskInputs")


@dataclass(frozen=True)
class PoolSnapshot:
    projects: tuple[PoolProjectSnapshot, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.projects, tuple) or not all(
            isinstance(project, PoolProjectSnapshot) for project in self.projects
        ):
            raise ValueError("PoolSnapshot.projects must be typed PoolProjectSnapshots")


@dataclass(frozen=True)
class PoolReason:
    reason: str
    path: tuple[models.TaskRef, ...] = ()
    detail: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.reason, str) or not self.reason:
            raise ValueError("PoolReason.reason must be a non-empty string")
        if not isinstance(self.path, tuple) or not all(
            isinstance(task, models.TaskRef) for task in self.path
        ):
            raise ValueError("PoolReason.path must be typed TaskRefs")
        if not isinstance(self.detail, str):
            raise ValueError("PoolReason.detail must be a string")


@dataclass(frozen=True)
class PoolTask:
    task: models.TaskRef
    project: str
    state: PoolState
    reasons: tuple[PoolReason, ...] = ()
    run_refs: tuple[models.RunRef, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.task, models.TaskRef):
            raise ValueError("PoolTask.task must be a TaskRef")
        if not isinstance(self.project, str) or not self.project:
            raise ValueError("PoolTask.project must be a non-empty string")
        if self.state not in _POOL_STATES:
            raise ValueError(f"unsupported pool state: {self.state}")
        if not isinstance(self.reasons, tuple) or not all(
            isinstance(reason, PoolReason) for reason in self.reasons
        ):
            raise ValueError("PoolTask.reasons must be typed PoolReasons")
        if not isinstance(self.run_refs, tuple) or not all(
            isinstance(run_ref, models.RunRef) for run_ref in self.run_refs
        ):
            raise ValueError("PoolTask.run_refs must be typed RunRefs")


@dataclass(frozen=True)
class PoolResult:
    tasks: tuple[PoolTask, ...] = ()
    run_refs: tuple[models.RunRef, ...] = ()
    project_errors: tuple[PoolProjectError, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.tasks, tuple) or not all(
            isinstance(task, PoolTask) for task in self.tasks
        ):
            raise ValueError("PoolResult.tasks must be typed PoolTasks")
        if not isinstance(self.run_refs, tuple) or not all(
            isinstance(run_ref, models.RunRef) for run_ref in self.run_refs
        ):
            raise ValueError("PoolResult.run_refs must be typed RunRefs")
        if not isinstance(self.project_errors, tuple) or not all(
            isinstance(error, PoolProjectError) for error in self.project_errors
        ):
            raise ValueError("PoolResult.project_errors must be typed PoolProjectErrors")


@dataclass(frozen=True)
class DependencyEvidence:
    """Captured dependency proof: run identity plus verified result digest/revision."""

    run_ref: models.RunRef
    result_digest: str
    task_revision: int
    criteria_digest: str

    def __post_init__(self) -> None:
        if not isinstance(self.run_ref, models.RunRef):
            raise ValueError("DependencyEvidence.run_ref must be a RunRef")
        _digest(self.result_digest, "DependencyEvidence.result_digest")
        if (
            isinstance(self.task_revision, bool)
            or not isinstance(self.task_revision, int)
            or self.task_revision < 1
        ):
            raise ValueError("DependencyEvidence.task_revision must be >= 1")
        _digest(self.criteria_digest, "DependencyEvidence.criteria_digest")


@dataclass(frozen=True)
class AcceptanceLookup:
    state: AcceptanceState
    run_ref: models.RunRef | None = None
    task_revision: int | None = None
    criteria_digest: str | None = None
    evidence_digest: str | None = None
    decision_reference: str | None = None
    dependency_evidence: tuple[DependencyEvidence, ...] = ()
    reason: str | None = None

    def __post_init__(self) -> None:
        if self.state not in _ACCEPTANCE_STATES:
            raise ValueError("AcceptanceLookup.state must be accepted, unaccepted or unavailable")
        if self.state == "accepted":
            if not isinstance(self.run_ref, models.RunRef):
                raise ValueError("accepted lookup requires a RunRef")
            if (
                isinstance(self.task_revision, bool)
                or not isinstance(self.task_revision, int)
                or self.task_revision < 1
            ):
                raise ValueError("accepted lookup requires task_revision >= 1")
            _digest(self.criteria_digest, "AcceptanceLookup.criteria_digest")
            _digest(self.evidence_digest, "AcceptanceLookup.evidence_digest")
            if not isinstance(self.decision_reference, str) or not self.decision_reference:
                raise ValueError("accepted lookup requires a decision_reference")
            if not isinstance(self.dependency_evidence, tuple) or not all(
                isinstance(item, DependencyEvidence) for item in self.dependency_evidence
            ):
                raise ValueError("accepted lookup dependency_evidence must be typed")
            if self.reason is not None:
                raise ValueError("accepted lookup cannot carry a reason")
            return
        if self.run_ref is not None or self.task_revision is not None:
            raise ValueError(f"{self.state} lookup cannot carry accepted fields")
        if self.criteria_digest is not None or self.evidence_digest is not None:
            raise ValueError(f"{self.state} lookup cannot carry accepted fields")
        if self.decision_reference is not None or self.dependency_evidence:
            raise ValueError(f"{self.state} lookup cannot carry accepted fields")
        if self.reason is not None and not isinstance(self.reason, str):
            raise ValueError("AcceptanceLookup.reason must be a string or None")

    @classmethod
    def accepted(
        cls,
        *,
        run_ref: models.RunRef,
        task_revision: int,
        criteria_digest: str,
        evidence_digest: str,
        decision_reference: str,
        dependency_evidence: tuple[DependencyEvidence, ...] = (),
    ) -> AcceptanceLookup:
        return cls(
            "accepted",
            run_ref=run_ref,
            task_revision=task_revision,
            criteria_digest=criteria_digest,
            evidence_digest=evidence_digest,
            decision_reference=decision_reference,
            dependency_evidence=dependency_evidence,
        )

    @classmethod
    def unaccepted(cls, reason: str | None = None) -> AcceptanceLookup:
        return cls("unaccepted", reason=reason)

    @classmethod
    def unavailable(cls, reason: str | None = None) -> AcceptanceLookup:
        return cls("unavailable", reason=reason)


class AcceptanceSource(Protocol):
    def lookup(
        self, task: models.TaskRef, selector: models.DependencySelector
    ) -> AcceptanceLookup: ...


class ProductionAcceptanceSource:
    """Production acceptance remains unconnected until FP-08."""

    def lookup(self, task: models.TaskRef, selector: models.DependencySelector) -> AcceptanceLookup:
        return AcceptanceLookup.unaccepted("dependency_unaccepted")


@dataclass
class _Node:
    task: models.TaskRef
    project: str
    policy: migration.TaskPolicy | None = None
    source_missing: bool = False
    running: bool = False
    successful_terminal: bool = False
    legacy_success: bool = False
    terminal_failure: str | None = None
    run_refs: tuple[models.RunRef, ...] = ()
    successful_run_refs: frozenset[models.RunRef] = frozenset()
    result_digests: dict[models.RunRef, str] = field(default_factory=dict)
    readiness: ReadinessEvidence | None = None
    invalid_reason: str | None = None
    dependencies_satisfied: bool = True
    dependency_evidence: tuple[DependencyEvidence | None, ...] = ()
    state: PoolState = "pending"
    reasons: tuple[PoolReason, ...] = ()
    accepted_run_ref: models.RunRef | None = None


@dataclass(frozen=True)
class _ProjectMeta:
    project: str
    project_id: UUID | None
    queue_id: UUID | None
    unavailable: bool


def _sorted_reasons(reasons: list[PoolReason]) -> tuple[PoolReason, ...]:
    unique = sorted(set(reasons), key=lambda item: (item.reason, _path_key(item.path), item.detail))
    return tuple(unique)


def _sorted_run_refs(run_refs: list[models.RunRef]) -> tuple[models.RunRef, ...]:
    return tuple(sorted(set(run_refs), key=_run_key))


def _invalid_row_node(
    project_name: str, binding: models.IdentityBinding, row: dict[str, object], reason: str
) -> _Node:
    local_id = row.get("id")
    if not isinstance(local_id, str) or not local_id:
        task_ref = models.TaskRef(
            binding.project_id,
            binding.workspace_id,
            binding.queue_id,
            "<invalid>",
        )
    else:
        task_ref = binding.task_ref(local_id)
    raw_ref = row.get("platform_task_ref")
    if isinstance(raw_ref, dict):
        try:
            task_ref = models.TaskRef.from_json(raw_ref)
        except ValueError:
            pass
    return _Node(task_ref, project_name, invalid_reason=reason)


def _parse_row(
    project_name: str,
    binding: models.IdentityBinding,
    row: dict[str, object],
) -> _Node | None:
    local_id = row.get("id")
    if not isinstance(local_id, str) or not local_id:
        raise _PoolRowError("invalid_platform_policy", "task id is missing")

    platform_version = row.get("platform_schema_version")
    if platform_version is not None and (
        type(platform_version) is not int or platform_version != 1
    ):
        raise _PoolRowError("unsupported_schema", "platform_schema_version must be 1")
    raw_policy = row.get("platform_policy")
    if isinstance(raw_policy, dict):
        policy_version = raw_policy.get("schema_version")
        if policy_version is not None and (type(policy_version) is not int or policy_version != 1):
            raise _PoolRowError("unsupported_schema", "platform_policy schema_version must be 1")

    try:
        decoded = runner_config.decode_task_platform_policy(row)
    except ValueError as error:
        raise _PoolRowError("invalid_platform_policy", str(error)) from error

    has_ref = "platform_task_ref" in row
    has_version = "platform_schema_version" in row
    has_pool = decoded.pool is not None
    if not (has_ref or has_version or has_pool):
        return None
    if not (has_ref and has_version and has_pool):
        raise _PoolRowError("invalid_platform_policy", "incomplete pool row")

    try:
        task_ref = models.TaskRef.from_json(row["platform_task_ref"])
    except ValueError as error:
        raise _PoolRowError("invalid_platform_policy", str(error)) from error
    expected = binding.task_ref(local_id)
    if task_ref != expected:
        raise _PoolRowError("invalid_platform_policy", "platform_task_ref does not match identity")
    try:
        policy = migration.TaskPolicy.from_json(decoded.pool)
    except ValueError as error:
        raise _PoolRowError("invalid_platform_policy", str(error)) from error

    source_missing = row.get("source_missing") is True
    if source_missing:
        return _Node(
            task_ref,
            project_name,
            policy=policy,
            source_missing=True,
            invalid_reason="source_missing",
        )

    history = row.get("history", [])
    if not isinstance(history, list):
        raise _PoolRowError("invalid_history", "task history must be a list")
    run_refs: list[models.RunRef] = []
    running = False
    reconciliation = False
    typed_terminal = False
    terminal_outcome: object = None
    terminal_run_ref: models.RunRef | None = None

    for entry in history:
        if not isinstance(entry, dict):
            raise _PoolRowError("invalid_history", "task history entries must be objects")
        snapshot = entry.get("run_snapshot")
        fixture = isinstance(snapshot, dict) and snapshot.get("fixture_mode") is not None
        typed = entry.get("runner_schema_version") == 1 and not fixture
        if typed:
            phase = entry.get("phase")
            if phase == "terminal":
                typed_terminal = True
                terminal_outcome = entry.get("outcome")
                terminal_run_ref = None
            elif phase in _RUNNING_PHASES:
                running = True
            elif phase == "blocked":
                reconciliation = True
        try:
            entry_run_ref = attempts.platform_run_ref(entry, task_ref)
        except ValueError as error:
            raise _PoolRowError("invalid_history", str(error)) from error
        if entry_run_ref is not None:
            run_refs.append(entry_run_ref)
            if typed and entry.get("phase") == "terminal":
                terminal_run_ref = entry_run_ref

    if reconciliation:
        return _Node(
            task_ref,
            project_name,
            policy=policy,
            run_refs=_sorted_run_refs(run_refs),
            invalid_reason="reconciliation_required",
        )

    successful_run_refs: set[models.RunRef] = set()
    successful_terminal = False
    legacy_success = False
    terminal_failure: str | None = None

    if typed_terminal:
        if terminal_outcome == "succeeded":
            successful_terminal = True
            if terminal_run_ref is not None:
                successful_run_refs.add(terminal_run_ref)
        elif terminal_outcome in _NATIVE_FAILURES:
            terminal_failure = f"native_{terminal_outcome}"
        else:
            terminal_failure = "native_unknown"
    elif row.get("status") == "running":
        running = True
    elif row.get("status") == "done":
        legacy_success = True
    elif row.get("status") == "failed":
        terminal_failure = "legacy_failed"

    return _Node(
        task_ref,
        project_name,
        policy=policy,
        running=running,
        successful_terminal=successful_terminal,
        legacy_success=legacy_success,
        terminal_failure=terminal_failure,
        run_refs=_sorted_run_refs(run_refs),
        successful_run_refs=frozenset(successful_run_refs),
    )


def _apply_inputs(node: _Node, input_value: PoolTaskInput | None) -> None:
    if input_value is None:
        return
    node.readiness = input_value.readiness
    for result in input_value.results:
        if result.run_ref not in node.run_refs:
            node.invalid_reason = "result_run_not_in_snapshot"
            return
        node.result_digests[result.run_ref] = result.result_digest


def _project_meta(snapshot: PoolProjectSnapshot) -> _ProjectMeta:
    binding = snapshot.binding
    return _ProjectMeta(
        snapshot.project,
        binding.project_id if binding is not None else None,
        binding.queue_id if binding is not None else None,
        bool(snapshot.read_errors) or binding is None,
    )


def _target_unavailable(task: models.TaskRef, metas: tuple[_ProjectMeta, ...]) -> bool:
    for meta in metas:
        if meta.project_id == task.project_id or (
            meta.project_id is None and meta.queue_id == task.queue_id
        ):
            return meta.unavailable
    return False


def _acceptance_lookup(
    acceptance: AcceptanceSource,
    task: models.TaskRef,
    selector: models.DependencySelector,
    cache: dict[tuple[object, ...], AcceptanceLookup] | None = None,
) -> AcceptanceLookup:
    key = (
        task,
        selector.mode,
        selector.task_revision,
        selector.criteria_digest,
    )
    if cache is not None and key in cache:
        return cache[key]
    try:
        lookup = acceptance.lookup(task, selector)
    except Exception as error:  # A source failure is evidence unavailability, not success.
        lookup = AcceptanceLookup.unavailable(f"acceptance_lookup_error: {error}")
    if cache is not None:
        cache[key] = lookup
    return lookup


def _accepted_evidence(
    lookup: AcceptanceLookup,
    node: _Node,
    selector: models.DependencySelector,
    expected_dependency_evidence: tuple[DependencyEvidence, ...],
) -> tuple[DependencyEvidence | None, str | None]:
    if not isinstance(lookup, AcceptanceLookup):
        return None, "invalid_acceptance"
    if lookup.state == "unavailable":
        return None, "dependency_evidence_unavailable"
    if lookup.state == "unaccepted":
        return None, "dependency_unaccepted"
    if lookup.run_ref is None or lookup.task_revision is None:
        return None, "invalid_acceptance"
    assert lookup.criteria_digest is not None
    assert lookup.evidence_digest is not None
    assert node.policy is not None
    if lookup.run_ref.task != node.task:
        return None, "run_ref_mismatch"
    if lookup.run_ref not in node.run_refs:
        return None, "run_ref_missing"
    if lookup.run_ref not in node.successful_run_refs:
        return None, "run_ref_not_successful"
    if lookup.run_ref not in node.result_digests:
        return None, "result_digest_missing"
    if lookup.evidence_digest != node.result_digests[lookup.run_ref]:
        return None, "result_digest_mismatch"
    if lookup.task_revision != node.policy.revision:
        return None, "revision_mismatch"
    if selector.mode == "exact":
        if lookup.task_revision != selector.task_revision:
            return None, "revision_mismatch"
        if lookup.criteria_digest != selector.criteria_digest:
            return None, "criteria_mismatch"
    if set(lookup.dependency_evidence) != set(expected_dependency_evidence):
        return None, "dependency_evidence_mismatch"
    return (
        DependencyEvidence(
            run_ref=lookup.run_ref,
            result_digest=lookup.evidence_digest,
            task_revision=lookup.task_revision,
            criteria_digest=lookup.criteria_digest,
        ),
        None,
    )


def _dependency_problem(
    node: _Node,
    dependency: models.Dependency,
    nodes: dict[models.TaskRef, _Node],
    metas: tuple[_ProjectMeta, ...],
    acceptance: AcceptanceSource,
    acceptance_cache: dict[tuple[object, ...], AcceptanceLookup],
) -> tuple[PoolReason | None, DependencyEvidence | None]:
    target = dependency.target
    if target == node.task:
        return PoolReason("self_edge", (node.task, target)), None
    target_node = nodes.get(target)
    if target_node is None:
        reason = "unavailable" if _target_unavailable(target, metas) else "missing"
        return PoolReason(reason, (node.task, target)), None
    if target_node.invalid_reason is not None:
        return PoolReason(target_node.invalid_reason, (node.task, target)), None
    if target_node.reasons and target_node.reasons[0].reason == "cycle":
        return PoolReason("cycle", (node.task,) + target_node.reasons[0].path), None
    if target_node.state == "running":
        return PoolReason("dependency_running", (node.task, target)), None
    if not target_node.dependencies_satisfied:
        target_path = target_node.reasons[0].path if target_node.reasons else (target,)
        return PoolReason("dependency_unaccepted", (node.task,) + target_path), None
    lookup = _acceptance_lookup(acceptance, target, dependency.selector, acceptance_cache)
    evidence, issue = _accepted_evidence(
        lookup,
        target_node,
        dependency.selector,
        tuple(item for item in target_node.dependency_evidence if item is not None),
    )
    if issue is not None:
        return PoolReason(issue, (node.task, target)), None
    return None, evidence


def _local_acceptance_reason(issue: str) -> str:
    if issue == "dependency_unaccepted":
        return "acceptance_unaccepted"
    if issue == "dependency_evidence_unavailable":
        return "acceptance_evidence_unavailable"
    return issue


def _find_cycle_from(
    start: models.TaskRef,
    edges: dict[models.TaskRef, tuple[models.TaskRef, ...]],
    allowed: frozenset[models.TaskRef],
) -> tuple[models.TaskRef, ...] | None:
    state: dict[models.TaskRef, int] = {}
    path: list[models.TaskRef] = []
    stack: list[tuple[models.TaskRef, int]] = [(start, 0)]
    while stack:
        node, index = stack[-1]
        if index == 0:
            if state.get(node) == 1:
                cycle_index = path.index(node)
                return tuple(path[cycle_index:] + [node])
            if state.get(node) == 2:
                stack.pop()
                continue
            state[node] = 1
            path.append(node)
        targets = edges.get(node, ())
        if index >= len(targets):
            state[node] = 2
            path.pop()
            stack.pop()
            continue
        stack[-1] = (node, index + 1)
        child = targets[index]
        if child not in allowed:
            continue
        child_state = state.get(child, 0)
        if child_state == 1:
            cycle_index = path.index(child)
            return tuple(path[cycle_index:] + [child])
        if child_state == 0:
            stack.append((child, 0))
    return None


def _iterative_finish_order(
    nodes: set[models.TaskRef],
    edges: dict[models.TaskRef, tuple[models.TaskRef, ...]],
) -> list[models.TaskRef]:
    visited: set[models.TaskRef] = set()
    order: list[models.TaskRef] = []
    for start in sorted(nodes, key=_task_key):
        if start in visited:
            continue
        visited.add(start)
        stack: list[tuple[models.TaskRef, int]] = [(start, 0)]
        while stack:
            node, index = stack[-1]
            targets = edges.get(node, ())
            if index < len(targets):
                stack[-1] = (node, index + 1)
                child = targets[index]
                if child not in visited:
                    visited.add(child)
                    stack.append((child, 0))
            else:
                order.append(node)
                stack.pop()
    return order


def _strongly_connected_components(
    nodes: set[models.TaskRef],
    edges: dict[models.TaskRef, tuple[models.TaskRef, ...]],
    reverse_edges: dict[models.TaskRef, tuple[models.TaskRef, ...]],
) -> list[list[models.TaskRef]]:
    order = _iterative_finish_order(nodes, edges)
    visited: set[models.TaskRef] = set()
    components: list[list[models.TaskRef]] = []
    for start in reversed(order):
        if start in visited:
            continue
        visited.add(start)
        component: list[models.TaskRef] = []
        stack = [start]
        while stack:
            node = stack.pop()
            component.append(node)
            for predecessor in reverse_edges.get(node, ()):
                if predecessor not in visited:
                    visited.add(predecessor)
                    stack.append(predecessor)
        components.append(component)
    return components


def _compute_node_state(
    node: _Node,
    acceptance: AcceptanceSource,
    dependency_problems: list[PoolReason | None],
    expected_dependency_evidence: tuple[DependencyEvidence, ...],
    acceptance_cache: dict[tuple[object, ...], AcceptanceLookup],
) -> None:
    if node.invalid_reason is not None:
        node.state = "blocked"
        node.reasons = (PoolReason(node.invalid_reason, (node.task,)),)
        return
    if node.running:
        node.state = "running"
        node.reasons = (PoolReason("running", (node.task,)),)
        return
    if node.terminal_failure is not None:
        node.state = "blocked"
        node.reasons = (PoolReason(node.terminal_failure, (node.task,)),)
        return
    problems = [problem for problem in dependency_problems if problem is not None]
    if problems:
        node.state = "blocked"
        node.reasons = _sorted_reasons(problems)
        return
    if node.legacy_success:
        node.state = "review"
        node.reasons = (PoolReason("legacy_evidence_missing", (node.task,)),)
        return
    if node.successful_terminal:
        lookup = _acceptance_lookup(
            acceptance,
            node.task,
            models.DependencySelector("latest_accepted"),
            acceptance_cache,
        )
        evidence, issue = _accepted_evidence(
            lookup,
            node,
            models.DependencySelector("latest_accepted"),
            expected_dependency_evidence,
        )
        if evidence is not None:
            node.accepted_run_ref = evidence.run_ref
            node.state = "done"
        else:
            node.state = "review"
            node.reasons = (
                PoolReason(
                    _local_acceptance_reason(issue or "invalid_acceptance"),
                    (node.task,),
                ),
            )
        return
    if node.readiness is not None:
        node.state = "ready"
        node.reasons = ()
        return
    node.state = "pending"
    node.reasons = (PoolReason("readiness_missing", (node.task,)),)


def _sort_tasks(tasks: list[PoolTask]) -> tuple[PoolTask, ...]:
    return tuple(sorted(tasks, key=lambda item: (_task_key(item.task), item.project)))


def project_pool(snapshot: PoolSnapshot, acceptance: AcceptanceSource) -> PoolResult:
    if not isinstance(snapshot, PoolSnapshot):
        raise TypeError("snapshot must be a PoolSnapshot")

    errors_by_key: dict[tuple[str, str], PoolProjectError] = {}
    nodes: dict[models.TaskRef, _Node] = {}
    metas: list[_ProjectMeta] = []
    acceptance_cache: dict[tuple[object, ...], AcceptanceLookup] = {}
    inputs_by_task: dict[models.TaskRef, PoolTaskInput] = {}
    seen_projects: set[str] = set()

    for project_snapshot in snapshot.projects:
        for input_value in project_snapshot.inputs:
            existing = inputs_by_task.get(input_value.task)
            if existing is not None and existing != input_value:
                errors_by_key[(project_snapshot.project, "duplicate_input")] = PoolProjectError(
                    project_snapshot.project, "duplicate_input", "conflicting task inputs"
                )
            else:
                inputs_by_task[input_value.task] = input_value

    for project_snapshot in snapshot.projects:
        name = project_snapshot.project
        if name in seen_projects:
            error = PoolProjectError(name, "duplicate_project")
            errors_by_key[(name, "duplicate_project")] = error
            continue
        seen_projects.add(name)
        for error in project_snapshot.read_errors:
            errors_by_key[(error.project, error.reason)] = error
        meta = _project_meta(project_snapshot)
        metas.append(meta)

        if project_snapshot.read_errors:
            continue
        if project_snapshot.binding is None:
            errors_by_key[(name, "identity_missing")] = PoolProjectError(
                name, "identity_missing", "project has no platform identity"
            )
            continue

        invalid_rows = False
        unsupported_schema = False
        for row in project_snapshot.rows:
            try:
                node = _parse_row(name, project_snapshot.binding, row)
            except _PoolRowError as error:
                reason = error.reason
                unsupported_schema = unsupported_schema or reason == "unsupported_schema"
                node = _invalid_row_node(name, project_snapshot.binding, row, reason)
                invalid_rows = True
            except ValueError:
                reason = "invalid_platform_policy"
                node = _invalid_row_node(name, project_snapshot.binding, row, reason)
                invalid_rows = True
            if node is None:
                continue
            if node.invalid_reason is None:
                _apply_inputs(node, inputs_by_task.get(node.task))
            nodes[node.task] = node
        if invalid_rows:
            reason = "unsupported_schema" if unsupported_schema else "invalid_queue"
            errors_by_key[(name, reason)] = PoolProjectError(
                name, reason, "one or more platform rows are malformed"
            )

    project_errors = tuple(
        sorted(errors_by_key.values(), key=lambda item: (item.project, item.reason))
    )
    metas_tuple = tuple(metas)

    if not nodes:
        return PoolResult(project_errors=project_errors)

    valid_tasks = {task: node for task, node in nodes.items() if node.invalid_reason is None}
    valid_edges: dict[models.TaskRef, tuple[models.TaskRef, ...]] = {}
    for task, node in valid_tasks.items():
        assert node.policy is not None
        targets = []
        for dependency in node.policy.dependencies:
            if dependency.target in valid_tasks and dependency.target != task:
                targets.append(dependency.target)
        valid_edges[task] = tuple(sorted(targets, key=_task_key))

    self_nodes: set[models.TaskRef] = set()
    for task, node in valid_tasks.items():
        assert node.policy is not None
        if any(dependency.target == task for dependency in node.policy.dependencies):
            self_nodes.add(task)

    reverse_edges: dict[models.TaskRef, tuple[models.TaskRef, ...]] = {}
    reverse_lists: dict[models.TaskRef, list[models.TaskRef]] = {}
    for edge_task, edge_targets in valid_edges.items():
        for edge_target in edge_targets:
            reverse_lists.setdefault(edge_target, []).append(edge_task)
    for target, sources in reverse_lists.items():
        reverse_edges[target] = tuple(sorted(sources, key=_task_key))

    components = _strongly_connected_components(
        set(valid_tasks),
        valid_edges,
        reverse_edges,
    )
    cycle_nodes: set[models.TaskRef] = set()
    cycle_route: dict[models.TaskRef, tuple[models.TaskRef, ...]] = {}
    for component in components:
        if len(component) < 2:
            continue
        component_set = frozenset(component)
        start = min(component, key=_task_key)
        witness = _find_cycle_from(start, valid_edges, component_set)
        if witness is None:
            continue
        witness_members = witness[:-1]
        seeds: list[models.TaskRef] = []
        for offset, member in enumerate(witness_members):
            cycle_route[member] = witness[offset:-1] + witness[: offset + 1]
            seeds.append(member)
        queue = deque(sorted(seeds, key=_task_key))
        while queue:
            target = queue.popleft()
            for predecessor in reverse_edges.get(target, ()):
                if predecessor not in component_set or predecessor in cycle_route:
                    continue
                cycle_route[predecessor] = (predecessor,) + cycle_route[target]
                queue.append(predecessor)
        for task in component:
            cycle_nodes.add(task)
            cycle_route.setdefault(task, (task,))
    downstream_nodes: set[models.TaskRef] = set()
    queue = deque(sorted(cycle_nodes, key=_task_key))
    while queue:
        target = queue.popleft()
        for predecessor in reverse_edges.get(target, ()):
            if (
                predecessor in cycle_nodes
                or predecessor in downstream_nodes
                or predecessor in self_nodes
            ):
                continue
            downstream_nodes.add(predecessor)
            cycle_route[predecessor] = (predecessor,) + cycle_route[target]
            queue.append(predecessor)

    excluded = cycle_nodes | downstream_nodes
    for task in sorted(excluded, key=_task_key):
        node = valid_tasks[task]
        cycle_reason = PoolReason("cycle", cycle_route[task])
        if node.running:
            node.state = "running"
            node.reasons = (PoolReason("running", (task,)), cycle_reason)
        else:
            node.state = "blocked"
            node.reasons = (cycle_reason,)

    for task, node in nodes.items():
        if node.invalid_reason is not None:
            node.state = "blocked"
            node.reasons = (PoolReason(node.invalid_reason, (task,)),)

    remaining = set(valid_tasks) - excluded
    indegree: dict[models.TaskRef, int] = {task: 0 for task in remaining}
    for task in remaining:
        policy = valid_tasks[task].policy
        assert policy is not None
        for dependency in policy.dependencies:
            if dependency.target in remaining and dependency.target != task:
                indegree[task] += 1

    available: list[tuple[tuple[str, str, str, str], models.TaskRef]] = [
        (_task_key(task), task) for task, degree in indegree.items() if degree == 0
    ]
    heapq.heapify(available)
    while available:
        _, task = heapq.heappop(available)
        node = valid_tasks[task]
        problems: list[PoolReason | None] = []
        dependency_evidence: list[DependencyEvidence | None] = []
        assert node.policy is not None
        for dependency in node.policy.dependencies:
            problem, evidence = _dependency_problem(
                node,
                dependency,
                nodes,
                metas_tuple,
                acceptance,
                acceptance_cache,
            )
            problems.append(problem)
            dependency_evidence.append(evidence)
        node.dependency_evidence = tuple(dependency_evidence)
        node.dependencies_satisfied = all(problem is None for problem in problems)
        expected_evidence = tuple(item for item in dependency_evidence if item is not None)
        _compute_node_state(
            node,
            acceptance,
            problems,
            expected_evidence,
            acceptance_cache,
        )
        for dependent in reverse_edges.get(task, ()):
            if dependent in remaining:
                indegree[dependent] -= 1
                if indegree[dependent] == 0:
                    heapq.heappush(available, (_task_key(dependent), dependent))

    tasks: list[PoolTask] = []
    all_run_refs: list[models.RunRef] = []
    for task, node in nodes.items():
        tasks.append(
            PoolTask(
                task=task,
                project=node.project,
                state=node.state,
                reasons=node.reasons,
                run_refs=node.run_refs,
            )
        )
        all_run_refs.extend(node.run_refs)

    return PoolResult(
        tasks=_sort_tasks(tasks),
        run_refs=_sorted_run_refs(all_run_refs),
        project_errors=project_errors,
    )


def filter_pool(
    result: PoolResult,
    *,
    project: str | None,
    state: PoolState | None,
) -> PoolResult:
    if not isinstance(result, PoolResult):
        raise TypeError("result must be a PoolResult")
    if project is not None and not isinstance(project, str):
        raise TypeError("project must be a string or None")
    if state is not None and state not in _POOL_STATES:
        raise ValueError(f"unsupported pool state: {state}")

    tasks = result.tasks
    if project is not None:
        tasks = tuple(task for task in tasks if task.project == project)
    if state is not None:
        tasks = tuple(task for task in tasks if task.state == state)

    run_refs: list[models.RunRef] = []
    for task in tasks:
        run_refs.extend(task.run_refs)

    errors = result.project_errors
    if project is not None:
        errors = tuple(error for error in errors if error.project == project)

    return PoolResult(
        tasks=tasks,
        run_refs=_sorted_run_refs(run_refs),
        project_errors=errors,
    )
