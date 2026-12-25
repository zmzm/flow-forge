"""One foreground, operator-approved native dispatch with durable reconciliation."""

from __future__ import annotations

import json
import signal
import threading
import time
from contextlib import ExitStack
from dataclasses import dataclass
from uuid import UUID

from flowforge_admission import admission
from flowforge_attempts import (
    assert_dispatch_allowed,
    clear_native_terminal_guard,
    validated_runner_records,
)
from flowforge_config import RuntimeContext, state_home
from flowforge_coordinator_offline import Grant, Observation, OfflineCoordinator, Plan, Receipt
from flowforge_execution import Execution
from flowforge_isolated import _reservation_root
from flowforge_opencode import RunControl
from flowforge_pool_identity import read_registration_views
from flowforge_pool_models import IdentityBinding, RunRef, TaskRef
from flowforge_run_workspace import PilotReservation
from flowforge_storage import file_transaction, read_tasks_jsonl, validate_queue, write_tasks_jsonl


def _scope(project: str, task: TaskRef | None = None) -> tuple[RuntimeContext, IdentityBinding]:
    view = next((v for v in read_registration_views() if v.registration == project), None)
    if view is None or view.error_reason or view.binding is None or view.context is None:
        raise ValueError("Coordinator requires a registered pool project")
    if task and view.binding.task_ref(task.local_id) != task:
        raise ValueError("Coordinator task identity changed")
    if any(
        path.resolve().is_relative_to(view.context.workspace)
        for path in (state_home() / "coordinator-v1", _reservation_root())
    ):
        raise ValueError("Coordinator state must be outside the workspace")
    return view.context, view.binding


def _owner(plan: Plan) -> dict[str, str]:
    return {
        **plan.run.task.to_json(),
        "coordinator_run": str(plan.run.run_id),
        "request_id": str(plan.grant.request),
    }


def _history(context: RuntimeContext, plan: Plan) -> dict | None:
    rows = read_tasks_jsonl(context.tasks_file)
    validate_queue(rows)
    task = plan.run.task
    if [r.get("platform_task_ref") for r in rows if r["id"] == task.local_id] != [task.to_json()]:
        raise ValueError("Coordinator task identity changed")
    request, run = str(plan.grant.request), str(plan.run.run_id)
    if any(
        "runner_schema_version" not in entry
        and (entry.get("request_id") == request or entry.get("platform_run_id") == run)
        for row in rows
        for entry in row.get("history", [])
    ):
        raise ValueError("Coordinator request conflicts with unscoped history")
    matches = [
        (key, entry)
        for key, entry in validated_runner_records(context, rows)
        if entry["ref"]["request_id"] == request
        or entry.get("request_id") == request
        or entry.get("platform_run_id") == run
    ]
    if not matches:
        return None
    key, entry = matches[0]
    if (
        len(matches) != 1
        or key != task.local_id
        or entry.get("platform_run_id") != run
        or entry["ref"]["request_id"] != request
        or entry.get("request_id") != request
        or entry.get("attempt_id") != entry["ref"]["attempt_id"]
        or entry.get("run_snapshot") is not None
        or not entry["steps"]
        or len(entry["steps"][0].get("inputs", [])) != 1
        or entry["steps"][0]["inputs"][0].get("digest") != plan.grant.target.source_digest
        or any(step["snapshot"]["runner"] != "opencode" for step in entry["steps"])
        or (
            entry["phase"] == "terminal"
            and (
                entry.get("ok") is not (entry["outcome"] == "succeeded")
                or entry.get("status") != ("done" if entry["outcome"] == "succeeded" else "failed")
                or (
                    entry["outcome"] == "succeeded"
                    and any(
                        len(step["outputs"]) != 1 or step.get("outputs_accepted") is not True
                        for step in entry["steps"]
                    )
                )
            )
        )
    ):
        raise ValueError("Conflicting coordinator attempt history")
    return entry


def _terminal(context: RuntimeContext, plan: Plan) -> dict | None:
    lease = Execution.open(context)
    if lease is None:
        return None
    with lease, file_transaction(context.tasks_file):
        entry = _history(context, plan)
        if entry is None or entry["phase"] != "terminal":
            return None
        rows = read_tasks_jsonl(context.tasks_file)
        row = next(r for r in rows if r["id"] == plan.run.task.local_id)
        if row.get("attempt_id") == entry["attempt_id"]:
            if (
                row.get("execution_request_id") != str(plan.grant.request)
                or row.get("execution_project") != context.project_id
                or row.get("execution_workspace") != str(context.workspace)
            ):
                raise ValueError("Current task attempt conflicts with native history")
            if row["history"][-1] != entry:
                raise ValueError("Newer task history prevents recovery")
            clear_native_terminal_guard(context, entry, lease=lease._require_open())
            if row.get("status") == "running":
                if entry["outcome"] == "succeeded":
                    outputs = {
                        step["step_id"]: step["outputs"][0]["path"] for step in entry["steps"]
                    }
                    row.update(
                        status="done",
                        stage=None,
                        stage_id=None,
                        stage_fingerprint=None,
                        outputs={**row.get("outputs", {}), **outputs},
                    )
                else:
                    row["status"] = "failed"
                write_tasks_jsonl(context.tasks_file, rows)
        elif row.get("execution_request_id") == str(plan.grant.request):
            raise ValueError("Request points to another native attempt")
        return entry


class _Native:
    def __init__(self, project: str) -> None:
        self.project = project
        self.handoff: Plan | None = None

    def submit_once(self, plan: Plan) -> Observation | None:
        # Only the process winning the durable claim receives this in-memory handoff.
        self.handoff = plan
        return None

    def request_stop(self, plan: Plan) -> bool:
        # Keep the durable intent pending until the live owner observes it.
        return False

    def lookup(self, plan: Plan) -> Observation | None:
        context, _ = _scope(self.project, plan.run.task)
        entry = _terminal(context, plan)
        if entry is None:
            return None
        # Validated terminal history proves process cleanup for every step. An
        # owner that died after persisting it may still have a durable pilot fence.
        path = _reservation_root() / "reservation.json"
        if path.exists():
            stored = json.loads(path.read_text())
            if stored.get("coordinator_run") == str(plan.run.run_id):
                PilotReservation.acquire(
                    _reservation_root(), owner=_owner(plan), reconcile=True
                ).release("terminal")
        outcome = entry["outcome"]
        return Observation(
            plan.grant.request, plan.run, "failed" if outcome == "timed_out" else outcome
        )


def _journal(transport: _Native, *, create: bool = False) -> OfflineCoordinator:
    constructor = OfflineCoordinator.create if create else OfflineCoordinator
    return constructor(
        state_home() / "coordinator-v1",
        transport,
        lambda task: admission(transport.project, task),
        lambda: int(time.time()),
    )


def initialize() -> None:
    state_home().mkdir(mode=0o700, parents=True, exist_ok=True)
    _journal(_Native(""), create=True)


@dataclass(frozen=True)
class PauseSnapshot:
    registration: str
    context: RuntimeContext
    binding: IdentityBinding
    paused: bool


def pause_snapshot(project: str) -> PauseSnapshot:
    context, binding = _scope(project)
    paused = _journal(_Native(project)).is_paused(binding.project_id)
    return PauseSnapshot(project, context, binding, paused)


def confirm_pause(snapshot: PauseSnapshot) -> bool:
    """Apply only the decision offered for this verified pool identity."""
    project = snapshot.registration
    journal = _journal(_Native(project))
    pinned = snapshot.binding.project_id
    target = not snapshot.paused
    current = journal.is_paused(pinned)
    if _scope(project) != (snapshot.context, snapshot.binding):
        raise ValueError("Coordinator project identity changed")
    if current != target:
        journal.pause(pinned, target)
    return journal.is_paused(pinned)


def set_paused(project: str, paused: bool) -> None:
    _journal(_Native(project)).pause(_scope(project)[1].project_id, paused)


def is_paused(project: str) -> bool:
    return pause_snapshot(project).paused


def receipt(project: str, request: UUID) -> Receipt:
    current = _journal(_Native(project)).receipt(request)
    _scope(project, current.plan.run.task)
    return current


def reconcile(project: str, request: UUID) -> Receipt:
    receipt(project, request)
    return _journal(_Native(project)).reconcile(request)


def stop(project: str, run: RunRef) -> None:
    _scope(project, run.task)
    _journal(_Native(project)).stop(run)


def _run(journal: OfflineCoordinator, plan: Plan, execution: Execution, deadline: float) -> None:
    first_spawn = True

    def check_spawn() -> None:
        nonlocal first_spawn
        current = journal.receipt(plan.grant.request)
        if (
            current.plan != plan
            or current.stop_status != "none"
            or interrupted.is_set()
            or time.monotonic() >= deadline
            or time.time() >= plan.deadline
            or (first_spawn and time.time() >= plan.grant.expires_at)
        ):
            raise ValueError("Coordinator authorization expired or stopped before spawn")
        first_spawn = False

    control = RunControl(spawn_check=check_spawn)
    finished = threading.Event()
    interrupted = threading.Event()

    def monitor() -> None:
        while not finished.is_set():
            remaining = deadline - time.monotonic()
            try:
                current = journal.receipt(plan.grant.request)
                if (
                    remaining <= 0
                    or interrupted.is_set()
                    or time.time() >= plan.deadline
                    or current.plan != plan
                    or current.stop_status != "none"
                ):
                    break
            except Exception:
                break  # Lost coordinator authority must stop work.
            finished.wait(min(remaining, 0.1))
        if not finished.is_set():
            control.request_stop()

    # A slow filesystem read must not defer monotonic cancellation.
    timer = threading.Timer(
        min(threading.TIMEOUT_MAX, max(0, deadline - time.monotonic())), control.request_stop
    )
    timer.daemon = True
    monitor_thread = threading.Thread(target=monitor, daemon=True)
    with ExitStack() as cleanup:
        if threading.current_thread() is threading.main_thread():
            for sig in (signal.SIGTERM, signal.SIGINT):
                old = signal.signal(sig, lambda *_: interrupted.set())
                cleanup.callback(signal.signal, sig, old)
        timer.start()
        cleanup.callback(timer.cancel)
        monitor_thread.start()
        cleanup.callback(monitor_thread.join)
        cleanup.callback(finished.set)
        execution.run_task(
            plan.run.task.local_id,
            control=control,
            request_id=str(plan.grant.request),
            coordinator_run=plan.run,
            approved=plan.grant.target,
        )
    if control.stop_requested:
        journal.acknowledge_stop(plan)


def tick(project: str, grant: Grant, *, allow_unknown_cost: bool) -> Receipt:
    if (
        allow_unknown_cost is not True
        or not grant.unknown_cost_one_run
        or grant.max_cost_micros is not None
    ):
        raise ValueError("budget_unenforceable: explicit unknown cost consent required")
    _scope(project, grant.target.task)
    transport = _Native(project)
    journal = _journal(transport)
    started = time.monotonic()
    current = journal.tick(grant)
    plan = transport.handoff
    if plan is None:
        return current

    with ExitStack() as stack:
        execution: Execution | None = None
        release = "terminal"
        deadline = min(
            started + grant.max_seconds, time.monotonic() + (plan.deadline - time.time())
        )

        def validate() -> None:
            nonlocal execution
            context, _ = _scope(project, plan.run.task)
            permit = PilotReservation.acquire(_reservation_root(), owner=_owner(plan))
            stack.callback(lambda: permit.release(release))
            lease = Execution.open(context)
            if lease is None:
                raise ValueError("Native execution is busy")
            execution = stack.enter_context(lease)
            assert_dispatch_allowed(context, plan.run.task.local_id, lease=lease._require_open())
            if _history(context, plan) is not None:
                raise ValueError("Coordinator request already has native history")
            admission(project, plan.run.task).validate(grant)
            if time.monotonic() >= deadline:
                raise ValueError("Coordinator deadline elapsed")

        if not journal.authorize_dispatch(plan, validate):
            return journal.receipt(grant.request)
        assert execution is not None
        release = "unknown"
        try:
            _run(journal, plan, execution, deadline)
        except Exception:
            # Even a failed response can follow a successful native commit.
            pass
    return journal.reconcile(grant.request)
