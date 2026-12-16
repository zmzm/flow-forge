"""Supervisor for the opt-in fixed-fixture pilot."""

from __future__ import annotations

import hashlib
import json
import time
import uuid
from pathlib import Path
from typing import Any

import pipeline_runner as pr
from flowforge_attempts import (
    accept_step_outputs,
    assert_dispatch_allowed,
    clear_isolated_terminal_guard,
    finalize_attempt,
    project_runner_history,
    record_isolated_no_dispatch,
)
from flowforge_config import RuntimeContext, state_home
from flowforge_execution import ConfigurationError, Execution, dispatch_runner_step
from flowforge_fixture import FixtureRunner
from flowforge_pool_identity import read_valid_identity
from flowforge_pool_models import RunRef
from flowforge_profile_selection import (
    profile_binding,
    profile_epochs,
    repair_profile_binding,
    selected_profile_id,
)
from flowforge_profiles import resolve_profile
from flowforge_run_evidence import digest_mapping, read_regular, seal_result, verify_result
from flowforge_run_workspace import IsolatedRunSpec, PilotReservation, prepare_run_workspace
from flowforge_runners import (
    ArtifactRef,
    AttemptRef,
    EventSink,
    Outcome,
    RunnerRequest,
    StepSnapshot,
)
from flowforge_storage import read_tasks_jsonl, require_legacy_admission


def _implementation_steps(
    context: RuntimeContext, row: dict[str, Any], selection: dict[str, Any], *, repair: bool
) -> list[dict[str, Any]]:
    """Only the fixed fixture runs here. FP-08 owns the separate review process."""
    profile = selection["profile"]
    selected = pr.task_run_step_ids(row)
    if profile["profile_id"] != "legacy" and selected is not None:
        raise ConfigurationError("run_steps cannot override a workflow profile")
    if profile["profile_id"] == "legacy":
        steps = pr.read_step_configs(context.workflow_path(row))
        if selected is not None:
            if set(selected) - {step["id"] for step in steps}:
                raise ConfigurationError("Isolated task names an unknown workflow step")
            steps = [step for step in steps if step["id"] in selected]
        return [dict(step) for step in steps]
    if repair:
        profile = resolve_profile(repair=True).snapshot()
    ids = profile["steps"]
    if len(ids) < 2 or ids[-1] != "review" or "review" in ids[:-1]:
        raise ConfigurationError("Workflow requires a separate final review")
    source = "repair.md" if repair else "task.md"
    contracts = []
    for step_id in ids[:-1]:
        output = f"{step_id}.md"
        contracts.append({"id": step_id, "input": source, "output": output})
        source = output
    return contracts


def require_current_profile(
    context: RuntimeContext, row: dict[str, Any], snapshot: dict[str, Any]
) -> None:
    """An old result must not silently acquire a new profile or instruction set."""
    if "profile_binding" not in snapshot:
        if selected_profile_id(context, row) == "legacy" and profile_epochs(context, row) == (0, 0):
            return
        raise ConfigurationError("Isolated result predates workflow selection")
    current = profile_binding(context, row)
    repair = snapshot.get("kind") == "repair" and current["profile"]["profile_id"] != "legacy"
    if snapshot["profile_binding"] != current or (
        repair and snapshot.get("repair_binding") != repair_profile_binding(context, row)
    ):
        raise ConfigurationError("Workflow profile or bindings changed")
    steps = _implementation_steps(context, row, current, repair=repair)
    if snapshot["step_ids"] != [step["id"] for step in steps] or snapshot[
        "workflow_digest"
    ] != digest_mapping({"steps": steps}):
        raise ConfigurationError("Workflow step contracts changed")


def run_isolated(
    context: RuntimeContext,
    spec: IsolatedRunSpec,
    *,
    control: pr.RunControl | None,
    callback: EventSink | None,
) -> dict[str, Any]:
    binding = read_valid_identity(context)
    if binding is None:
        raise ConfigurationError("Isolated pilot requires a registered project identity")
    task = binding.task_ref(spec.task_id)
    if spec.expected_task is not None and spec.expected_task != task:
        raise ConfigurationError("Isolated task reference belongs to a different project or queue")
    probe = spec.isolation_probe or context.workspace
    request_id = spec.request_id or str(uuid.uuid4())

    def lookup() -> dict[str, Any] | None:
        for row in read_tasks_jsonl(context.tasks_file):
            for entry in row.get("history", []):
                if entry.get("request_id") != request_id:
                    continue
                snapshot = entry.get("run_snapshot")
                if (
                    not isinstance(snapshot, dict)
                    or snapshot["run"]["task"] != task.to_json()
                    or snapshot.get("fixture_mode") != spec.fixture_mode
                    or snapshot.get("review_id") != spec.repair_review
                    or snapshot.get("isolation_probe") != str(probe)
                    or snapshot.get("expected_task_revision") != spec.expected_revision
                    or snapshot.get("time_limit") != spec.timeout
                    or snapshot.get("expected_base_revision") != spec.expected_base_commit
                ):
                    raise ConfigurationError("Isolated request ID conflicts with existing history")
                require_current_profile(context, row, snapshot)
                projection = project_runner_history(
                    entry, queue=context.tasks_file, task_id=spec.task_id, request_id=request_id
                )
                if projection is None:
                    raise ConfigurationError("Isolated request history is invalid")
                return projection
        return None

    existing = lookup()
    if existing is not None:
        return existing
    run = RunRef(task, uuid.uuid4())
    attempt = AttemptRef(
        str(context.workspace),
        str(context.tasks_file),
        spec.task_id,
        f"iso-{uuid.uuid4().hex}",
        request_id,
    )
    pilot_root = state_home() / "isolated-pilot-v1"
    reservation_root = _reservation_root()
    if any(path.is_relative_to(context.workspace) for path in (pilot_root, reservation_root)):
        raise ConfigurationError("Pilot state must be outside the source checkout")
    permit = PilotReservation.acquire(
        reservation_root,
        owner=_reservation_owner(attempt),
    )
    release = "terminal"
    try:
        # A completed concurrent request can appear between the first read and acquisition.
        existing = lookup()
        if existing is not None:
            return existing
        with Execution.open(context) or _busy() as execution:
            rows = read_tasks_jsonl(context.tasks_file)
            index = pr.find_task_index(rows, spec.task_id)
            if index is None:
                raise ConfigurationError("Task not found for isolated pilot")
            row = rows[index]
            from flowforge_review import repair_input, task_revision

            revision = task_revision(row)
            if spec.expected_revision is not None and revision != spec.expected_revision:
                raise ConfigurationError("Isolated task revision changed")
            lease = execution._require_open()
            assert_dispatch_allowed(context, spec.task_id, lease=lease)
            require_legacy_admission(context.tasks_file, row)
            repair = None
            if spec.repair_review is not None:
                repair = repair_input(context, spec.task_id, spec.repair_review)
            elif row.get("status") not in {"todo", "failed"}:
                raise ConfigurationError("Isolated pilot requires a todo or failed task")
            selection = profile_binding(context, row)
            steps = _implementation_steps(context, row, selection, repair=repair is not None)
            if not steps:
                raise ConfigurationError("Isolated task has no workflow steps")
            workspace = prepare_run_workspace(
                context,
                task_id=spec.task_id,
                attempt_id=attempt.attempt_id,
                spec=spec,
                pilot_root=pilot_root,
            )
            runner = FixtureRunner(workspace, spec.fixture_mode, probe)
            report = runner.probe(context)
            if not report.available and not (control is not None and control.stop_requested):
                raise ConfigurationError("; ".join(report.reasons))
            input_path = workspace.input_path
            source_digest = hashlib.sha256(read_regular(input_path)).hexdigest()
            snapshot = {
                "schema_version": 1,
                "run": run.to_json(),
                "attempt_id": attempt.attempt_id,
                "request_id": request_id,
                "run_root": str(workspace.root),
                "worktree": str(workspace.worktree),
                "branch": f"flowforge/run/{attempt.attempt_id}",
                "base_revision": workspace.base_commit,
                "expected_base_revision": spec.expected_base_commit,
                "task_revision": revision,
                "expected_task_revision": spec.expected_revision,
                "isolation_probe": str(probe),
                "scope_digest": digest_mapping({"mode": "offline_fixture", "network": False}),
                "criteria_digest": digest_mapping({"checks": ["exit", "outputs", "cleanup"]}),
                "input_sha256": source_digest,
                "profile_binding": selection,
                "workflow_digest": digest_mapping({"steps": steps}),
                "fixture_mode": spec.fixture_mode,
                "time_limit": spec.timeout,
                "step_ids": [step["id"] for step in steps],
            }
            if repair is not None:
                snapshot.update(kind="repair", **repair)
                if selection["profile"]["profile_id"] != "legacy":
                    snapshot["repair_binding"] = repair_profile_binding(context, row)
                repair_path = input_path.with_name("repair.md")
                repair_path.write_bytes(
                    read_regular(input_path) + b"\n" + json.dumps(repair, sort_keys=True).encode()
                )
                input_path = repair_path
            deadline = time.monotonic() + spec.timeout
            outcome: Outcome = "succeeded"
            earlier_steps = False
            checks: list[dict[str, Any]] = []
            for step in steps:
                remaining = deadline - time.monotonic()
                cancel = control is not None and control.stop_requested
                if cancel or remaining <= 0:
                    outcome = "cancelled" if cancel else "timed_out"
                    if earlier_steps:
                        finalize_attempt(
                            context,
                            attempt,
                            outcome,
                            lease=lease,
                            before_next_step=True,
                        )
                        release = "terminal"
                        break
                    record_isolated_no_dispatch(context, attempt, snapshot, outcome, lease=lease)
                    break

                step_id = step["id"]
                runner_timeout = (
                    remaining
                    if context.step_timeout is None
                    else min(remaining, context.step_timeout)
                )
                output = workspace.artifacts / f"{step_id}.md"
                input_digest = hashlib.sha256(read_regular(input_path)).hexdigest()
                request = RunnerRequest(
                    attempt,
                    step_id,
                    context.workspace,
                    "Run the fixed offline fixture",
                    (ArtifactRef("input", input_path, input_digest, True),),
                    (ArtifactRef("output", output, None, True),),
                    StepSnapshot(
                        "offline_fixture",
                        "fixture",
                        "bubblewrap",
                        None,
                        None,
                        None,
                        {"workflow_step": step_id},
                        digest_mapping({"step": step, "run": snapshot}),
                    ),
                    (),
                    runner_timeout,
                    None,
                    workspace.worktree,
                )
                release = "unknown"
                started = time.monotonic()
                result = dispatch_runner_step(
                    context,
                    lease,
                    request,
                    runner,
                    callback or _ignore_event,
                    control=control,
                    isolated_snapshot=snapshot,
                )
                outcome = result.outcome
                if outcome != "succeeded":
                    if result.cleanup_confirmed and outcome != "unknown":
                        finalize_attempt(context, attempt, outcome, lease=lease)
                        release = "terminal"
                    break
                digests = {output: hashlib.sha256(read_regular(output)).hexdigest()}
                accept_step_outputs(context, attempt, step_id, digests, lease=lease)
                checks.append(
                    {
                        "source": "supervisor",
                        "argv": [
                            "/usr/bin/python3",
                            "/opt/flowforge/fixture.py",
                            "--mode",
                            spec.fixture_mode,
                            "--input",
                            f"/run/input/{input_path.name}",
                            "--output",
                            f"/artifacts/{output.name}",
                            "--neighbor",
                            str(probe),
                        ],
                        "step_id": step_id,
                        "outcome": result.outcome,
                        "exit_code": result.return_code,
                        "cleanup_confirmed": result.cleanup_confirmed,
                        "duration_sec": time.monotonic() - started,
                        "log_sha256": hashlib.sha256(
                            read_regular(workspace.logs / f"{step_id}.log")
                        ).hexdigest(),
                        "output_sha256": digests[output],
                    }
                )
                input_path = output
                earlier_steps = True
            if outcome == "succeeded":
                evidence = seal_result(workspace, snapshot=snapshot, checks=checks)
                finalize_attempt(context, attempt, outcome, lease=lease, result_evidence=evidence)
                release = "terminal"
            return lookup() or {"outcome": "unknown", "terminal": False, "ok": False}
    finally:
        permit.release(release)


def _busy() -> Execution:
    raise ConfigurationError("The project execution lease is busy")


def _ignore_event(_event: object) -> None:
    pass


def _reservation_owner(attempt: AttemptRef) -> dict[str, str]:
    assert attempt.request_id is not None
    return {
        "task_id": attempt.task_id,
        "attempt_id": attempt.attempt_id,
        "request_id": attempt.request_id,
        "workspace": attempt.workspace,
        "queue": attempt.queue,
    }


def reconcile_isolated(context: RuntimeContext, task_id: str, request_id: str) -> dict[str, Any]:
    """Recover a finalized attempt or a sealed orphan bundle without re-dispatch."""

    def find():
        rows = read_tasks_jsonl(context.tasks_file)
        index = pr.find_task_index(rows, task_id)
        if index is None:
            raise ConfigurationError("Isolated task was not found")
        matches = [
            entry
            for entry in rows[index].get("history", [])
            if entry.get("request_id") == request_id and entry.get("run_snapshot") is not None
        ]
        if len(matches) != 1:
            raise ConfigurationError("Isolated request history is missing or ambiguous")
        return matches[0]

    entry = find()
    ref = AttemptRef(
        str(context.workspace), str(context.tasks_file), task_id, entry["attempt_id"], request_id
    )
    reservation = PilotReservation.acquire(
        _reservation_root(),
        owner=_reservation_owner(ref),
        reconcile=True,
    )
    release = "unknown"
    try:
        execution = Execution.open(context)
        if execution is None:
            raise ConfigurationError("The project execution lease is busy")
        with execution:
            entry = find()
            snapshot = entry["run_snapshot"]
            project = project_runner_history(
                entry,
                queue=context.tasks_file,
                task_id=task_id,
                request_id=request_id,
            )
            if project is None:
                raise ConfigurationError("Isolated request history is invalid")
            if not project["terminal"]:
                steps = entry["steps"]
                if (
                    entry["phase"] == "terminal"
                    or [step["step_id"] for step in steps] != snapshot["step_ids"]
                    or not all(
                        step.get("outputs_accepted")
                        and step["result"]["cleanup_confirmed"]
                        and step["result"]["outcome"] == "succeeded"
                        for step in steps
                    )
                ):
                    return project
                manifest_path = Path(snapshot["run_root"]) / "bundle" / "manifest.json"
                try:
                    manifest = json.loads(read_regular(manifest_path))
                    evidence = {
                        "manifest": str(manifest_path),
                        "implementation_fingerprint": manifest["implementation_fingerprint"],
                    }
                except (OSError, KeyError, TypeError, ValueError):
                    return project
                if not verify_result(evidence, snapshot):
                    return project
                finalize_attempt(
                    context,
                    ref,
                    "succeeded",
                    lease=execution._require_open(),
                    result_evidence=evidence,
                )
                project = project_runner_history(
                    find(),
                    queue=context.tasks_file,
                    task_id=task_id,
                    request_id=request_id,
                )
                if project is None or not project["terminal"]:
                    raise ConfigurationError("Cannot verify recovered isolated result")
            clear_isolated_terminal_guard(context, ref, lease=execution._require_open())
            release = "terminal"
            return project
    finally:
        reservation.release(release)


def _reservation_root() -> Path:
    return Path.home() / ".local/state/flowforge/coordination/v1/isolated-pilot"
