"""Shared execution ownership for CLI batches and interactive task attempts."""

from __future__ import annotations

import shutil
import time
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

import pipeline_runner as pr
from flowforge_attempts import (
    assert_dispatch_allowed,
    finish_step,
    prepare_step,
    record_observation,
    recover_stale_attempts,
)
from flowforge_config import RuntimeContext
from flowforge_runners import (
    Capability,
    EventSink,
    Runner,
    RunnerEvent,
    RunnerRequest,
    RunnerResult,
    get_runner,
)
from flowforge_storage import (
    ExecutionLocks,
    acquire_execution,
    append_history,
    require_legacy_admission,
)

if TYPE_CHECKING:
    from flowforge_coordinator_offline import Target
    from flowforge_pool_models import RunRef
    from flowforge_run_workspace import IsolatedRunSpec


class ConfigurationError(ValueError):
    pass


CODEX_NATIVE_CAPABILITIES = frozenset({"model", "instructions", "config"})


def _missing_capabilities(
    required: frozenset[str], *evidence: Mapping[str, Capability]
) -> frozenset[str]:
    capabilities: dict[str, Capability] = {}
    for group in evidence:
        capabilities.update(group)
    return frozenset(
        name
        for name in required
        if name not in capabilities or capabilities[name].state != "supported"
    )


def dispatch_runner_step(
    context: RuntimeContext,
    lease: ExecutionLocks,
    request: RunnerRequest,
    runner: Runner,
    sink: EventSink,
    *,
    control: pr.RunControl | None = None,
    isolated_snapshot: dict[str, Any] | None = None,
) -> RunnerResult:
    """Persist dispatch intent before start and native evidence before returning."""
    lease.assert_held(context)
    rows = pr.read_tasks_jsonl(context.tasks_file)
    index = pr.find_task_index(rows, request.ref.task_id)
    if index is None:
        raise ConfigurationError(f"Task no longer exists: {request.ref.task_id}")
    require_legacy_admission(context.tasks_file, rows[index])
    if isolated_snapshot is None:
        pr.require_live_workflow(context, rows[index])
    else:
        from flowforge_fixture import FixtureRunner
        from flowforge_isolated import require_current_profile

        if not isinstance(runner, FixtureRunner):
            raise ConfigurationError("Isolated dispatch requires the offline fixture")
        require_current_profile(context, rows[index], isolated_snapshot)
    report = runner.preflight(request)
    if not report.available:
        raise ConfigurationError("; ".join(report.reasons) or "Runner unavailable")
    if request.snapshot.requires:
        probe_capabilities = runner.probe(context).capabilities
        request_capabilities = report.capabilities
        missing = _missing_capabilities(
            request.snapshot.requires,
            probe_capabilities if isinstance(probe_capabilities, Mapping) else {},
            request_capabilities if isinstance(request_capabilities, Mapping) else {},
        )
        if missing:
            raise ConfigurationError(
                "Required runner capabilities unavailable: " + ", ".join(sorted(missing))
            )

    def observe(event: RunnerEvent) -> None:
        if event.ref != request.ref or event.step_id != request.step_id:
            raise ValueError("Runner event belongs to another step or attempt")
        if event.kind in {"process", "session", "terminal", "interaction_required"} or (
            isolated_snapshot is not None and event.kind in {"cancelled", "timed_out"}
        ):
            record_observation(context, event, lease=lease)
        sink(event)

    prepare_step(context, request, lease=lease, isolated_snapshot=isolated_snapshot)
    attempt = runner.start(request, observe)
    try:
        if control is not None:
            control.set_adapter_cancel(attempt.cancel)
        result = attempt.wait()
    finally:
        if control is not None:
            control.set_adapter_cancel(None)
        attempt.close()
    finish_step(context, request.ref, request.step_id, result, lease=lease)
    return result


def preflight(
    context: RuntimeContext, task_id: str | None = None, comprehensive: bool = True
) -> dict:
    from flowforge_agents import validate_agents
    from flowforge_runner_config import resolve_step
    from flowforge_storage import validate_queue
    from flowforge_sync import discover

    issues = []
    if not context.workspace.is_dir():
        issues.append(f"Workspace directory not found: {context.workspace}")
    if context.tasks_dir and not context.tasks_dir.is_dir():
        issues.append(f"Task source directory not found: {context.tasks_dir}")
    try:
        if comprehensive and context.tasks_dir:
            discover(context.tasks_dir)
        tasks = pr.read_tasks_jsonl(context.tasks_file) if context.tasks_file.exists() else []
        if not context.tasks_dir and not context.tasks_file.is_file():
            issues.append(f"Queue not found: {context.tasks_file}")
        validate_queue(tasks)
        if not comprehensive:
            max_month = (
                pr.current_month_number() if context.month_gate and task_id is None else None
            )
            if task_id is not None:
                index = pr.find_task_index(tasks, task_id)
                if index is None:
                    raise ValueError(f"Task id not found: {task_id}")
                tasks = [tasks[index]]
            else:
                selected = pr.select_automatic_legacy_todo(
                    tasks, context.tasks_file, max_month, context=context
                )
                tasks = [tasks[selected.task_index]] if selected.task_index is not None else []
        for task in tasks:
            try:
                require_legacy_admission(context.tasks_file, task)
                pr.require_live_workflow(context, task)
            except ValueError as exc:
                issues.append(f"{task['id']}: {exc}")
            path = pr.resolve_file(task["task_file"], context.workspace)
            if not path.is_file() or task.get("source_missing"):
                issues.append(f"{task['id']}: source missing: {path}")
            if task.get("source_changed"):
                issues.append(f"{task['id']}: source changed; reset explicitly")
        for configured_task in [None] + tasks if comprehensive else tasks:
            steps = context.steps(configured_task)
            requested = pr.task_run_step_ids(configured_task or {})
            if requested and set(requested) - {step["id"] for step in steps}:
                raise ValueError(f"Unknown run_steps: {requested}")
            effective = [
                resolve_step(context, configured_task or {}, step)
                for step in steps
                if comprehensive or not requested or step["id"] in requested
            ]
            agents = {step.native_binding for step in effective if step.runner == "opencode"}
            if agents:
                if not shutil.which(context.opencode):
                    issues.append("OpenCode executable not found")
                if not context.legacy:
                    validate_agents(context, agents)
            if any(step.runner == "codex" for step in effective):
                report = get_runner("codex", context=context).probe(context)
                if not report.available:
                    issues.extend(report.reasons)
                else:
                    codex_requirements = frozenset().union(
                        *(step.requires for step in effective if step.runner == "codex")
                    )
                    missing = _missing_capabilities(codex_requirements, report.capabilities)
                    native_missing = missing & CODEX_NATIVE_CAPABILITIES
                    if native_missing:
                        issues.append(
                            "Codex native verification required: binary and codex_home are "
                            "present, but "
                            + ", ".join(sorted(native_missing))
                            + " have no verified native evidence (unverified)"
                        )
                    other_missing = missing - native_missing
                    if other_missing:
                        issues.append(
                            "Codex required capabilities are unsupported or unverified: "
                            + ", ".join(sorted(other_missing))
                        )
    except (OSError, ValueError) as exc:
        issues.append(str(exc))
    return {"ok": not issues, "issues": sorted(set(issues))}


class Execution:
    """An execution lease owns locks, stale recovery and durable attempt history."""

    def __init__(self, context: RuntimeContext, locks: ExecutionLocks) -> None:
        self.context = context
        self._locks: ExecutionLocks | None = locks
        self._recovered = False

    @classmethod
    def open(cls, context: RuntimeContext) -> Execution | None:
        locks = acquire_execution(context)
        return cls(context, locks) if locks is not None else None

    def _require_open(self) -> ExecutionLocks:
        if self._locks is None:
            raise RuntimeError("Execution lease is closed")
        return self._locks

    def recover(self) -> list[str]:
        lease = self._require_open()
        if not self._recovered:
            recovered = recover_stale_attempts(self.context, lease=lease)
            self._recovered = True
            return recovered
        return []

    def run_task(
        self,
        task_id: str,
        callback: pr.EventCallback = None,
        control: pr.RunControl | None = None,
        *,
        fresh_session: bool = False,
        request_id: str | None = None,
        coordinator_run: RunRef | None = None,
        approved: Target | None = None,
    ) -> pr.RunResult:
        """Run one task; fresh_session resumes failed work without its old conversation."""
        try:
            rows = pr.read_tasks_jsonl(self.context.tasks_file)
            index = pr.find_task_index(rows, task_id)
            if index is None:
                raise ValueError(f"Task id not found: {task_id}")
            require_legacy_admission(self.context.tasks_file, rows[index])
            pr.require_live_workflow(self.context, rows[index])
            assert_dispatch_allowed(self.context, task_id, lease=self._require_open())
        except (OSError, ValueError) as exc:
            raise ConfigurationError(str(exc)) from exc
        self.recover()
        report = preflight(self.context, task_id, comprehensive=False)
        if not report["ok"]:
            raise ConfigurationError("; ".join(report["issues"]))
        if fresh_session:
            rows = pr.read_tasks_jsonl(self.context.tasks_file)
            index = pr.find_task_index(rows, task_id)
            if index is None or rows[index].get("status") != "failed":
                raise ConfigurationError("fresh-session requires an explicit failed task")
        started = time.monotonic()
        result = None
        error = None
        attempt = None

        def observe(event):
            nonlocal attempt
            if event.get("kind") == "run_start":
                attempt = event
            if callback:
                callback(event)

        options: dict[str, Any] = {}
        if fresh_session:
            options["fresh_session"] = True
        if request_id:
            options["request_id"] = request_id
        if coordinator_run is not None:
            options["coordinator_run"] = coordinator_run
            options["approved"] = approved
        try:
            result = pr.run_selected_task(
                task_id,
                callback=observe,
                control=control,
                context=self.context,
                lease=self._require_open(),
                dispatch_step=dispatch_runner_step,
                **options,
            )
            return result
        except BaseException as exc:
            error = exc
            raise
        finally:
            if attempt is not None:
                rows = pr.read_tasks_jsonl(self.context.tasks_file)
                index = pr.find_task_index(rows, task_id)
                row = rows[index] if index is not None else {}
                typed_attempt_id = (result.attempt_id if result else None) or (
                    attempt.get("attempt_id") if attempt else None
                )
                if not (
                    typed_attempt_id
                    and any(
                        isinstance(entry, dict)
                        and entry.get("runner_schema_version") == 1
                        and entry.get("ref", {}).get("attempt_id") == typed_attempt_id
                        for entry in row.get("history", [])
                    )
                ):
                    typed_entry = next(
                        (
                            entry
                            for entry in row.get("history", [])
                            if isinstance(entry, dict)
                            and entry.get("ref", {}).get("attempt_id") == typed_attempt_id
                        ),
                        None,
                    )
                    append_history(
                        self.context.tasks_file,
                        task_id,
                        {
                            "attempt_id": attempt["attempt_id"],
                            "request_id": request_id,
                            "status": row.get("status"),
                            "outputs": dict(row.get("outputs") or {}),
                            "stage_id": row.get("stage_id"),
                            "ok": result.ok if result else False,
                            "message": result.message
                            if result
                            else f"{type(error).__name__}: {error}",
                            "log_path": attempt["log_path"],
                            "session_id": result.session_id if result else row.get("session_id"),
                            "session_strategy": attempt.get("session_strategy"),
                            "previous_session_id": attempt.get("previous_session_id"),
                            "duration_sec": time.monotonic() - started,
                            **(
                                {"platform_run_id": typed_entry["platform_run_id"]}
                                if typed_entry is not None
                                and typed_entry.get("platform_run_id") is not None
                                else {}
                            ),
                        },
                    )

    @classmethod
    def run_isolated(
        cls,
        context: RuntimeContext,
        spec: IsolatedRunSpec,
        *,
        control: pr.RunControl | None = None,
        callback: EventSink | None = None,
    ) -> dict[str, Any]:
        """Run the operator-authorized fixed offline pilot using native attempt history."""
        from flowforge_isolated import run_isolated

        return run_isolated(context, spec, control=control, callback=callback)

    @classmethod
    def reconcile_isolated(
        cls,
        context: RuntimeContext,
        task_id: str,
        request_id: str,
    ) -> dict[str, Any]:
        """Resolve this pilot's durable reservation from proof for the original request."""
        from flowforge_isolated import reconcile_isolated

        return reconcile_isolated(context, task_id, request_id)

    def close(self) -> None:
        if self._locks is not None:
            self._locks.close()
            self._locks = None

    def __enter__(self) -> Execution:
        self._require_open()
        return self

    def __exit__(self, *exc) -> None:
        self.close()
