"""Resolve and persist manual workflow profile choices under the execution lock."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from flowforge_config import RuntimeContext, read_object
from flowforge_pool_migration import (
    TaskPolicy,
    TaskPolicyPatch,
    TaskProfile,
    read_task_policy,
    update_task_policy,
)
from flowforge_pool_models import TaskRef
from flowforge_profiles import PROFILE_IDS, WorkflowProfile, resolve_profile, validate_profile
from flowforge_runner_config import (
    decode_task_platform_policy,
    encode_task_platform_policy,
    resolve_step,
)
from flowforge_storage import (
    acquire_execution,
    atomic_json,
    file_transaction,
    find_task_index,
    read_tasks_jsonl,
    require_queue_writable,
    validate_queue_rows_for_write,
    write_tasks_jsonl,
)

PROFILE_NAMES = PROFILE_IDS
_UNSET = object()


def _task_selection(task: dict[str, Any]) -> tuple[str | None, int]:
    decoded = decode_task_platform_policy(task)
    if decoded.pool is not None:
        policy = TaskPolicy.from_json(decoded.pool)
        if policy.profile is not None and policy.profile.revision != 1:
            raise ValueError("Unsupported workflow profile version")
        return (policy.profile.name if policy.profile else None), policy.profile_epoch
    value = decoded.overrides.get("profile")
    return (value["name"], value["epoch"]) if value is not None else (None, 0)


def _config_profile(context: RuntimeContext) -> tuple[str | None, int]:
    if context.legacy:
        return None, 0
    # Longer-lived TUI and service contexts can outlive a choice saved by another
    # operator process. Do not admit or review using a cached project selection.
    values = read_object(context.config_file) if context.config_file is not None else {}
    name = values.get("workflow_profile", context.workflow_profile)
    epoch = values.get("workflow_profile_revision", context.workflow_profile_revision)
    if type(epoch) is not int or epoch < 0:
        raise ValueError("Invalid project workflow profile revision")
    return (None if name is None else validate_profile(name)), epoch


def task_profile_override(row: dict[str, Any]) -> str | None:
    return _task_selection(row)[0]


def selected_profile_id(context: RuntimeContext, row: dict[str, Any]) -> str:
    name, _ = _task_selection(row)
    project, _ = _config_profile(context)
    if context.legacy and name is not None:
        raise ValueError("Workflow profiles require a registered project")
    return resolve_profile(name, project).id


def profile_epochs(context: RuntimeContext, row: dict[str, Any]) -> tuple[int, int]:
    name, epoch = _task_selection(row)
    _, project_epoch = _config_profile(context)
    return epoch, project_epoch if name is None else 0


def effective_profile(
    context: RuntimeContext, row: dict[str, Any] | None = None
) -> WorkflowProfile:
    task = row or {}
    name, _ = _task_selection(task)
    project, _ = _config_profile(context)
    if context.legacy and name is not None:
        raise ValueError("Workflow profiles require a registered project")
    profile = resolve_profile(name, project)
    if profile.id == "legacy":
        return resolve_profile(
            name, project, legacy_steps=tuple(step["id"] for step in context.steps(task))
        )
    return profile


def _step_bindings(
    context: RuntimeContext, task: dict[str, Any], profile: WorkflowProfile
) -> list[dict[str, Any]]:
    configured = {step["id"]: step for step in context.steps(task)}
    steps = []
    for step_id in profile.steps:
        if step_id == "review" and profile.id != "legacy":
            steps.append(
                {
                    "id": step_id,
                    "role": "reviewer",
                    "runner": "offline_fixture",
                    "agent": None,
                    "model": None,
                }
            )
            continue
        config = configured.get(step_id)
        if config is None and step_id in {"quick-fix", "repair"}:
            config = configured.get("execution")
        if config is None:
            steps.append(
                {"id": step_id, "role": step_id, "runner": None, "agent": None, "model": None}
            )
            continue
        binding = resolve_step(context, task, {**config, "id": step_id})
        steps.append(
            {
                "id": step_id,
                "role": binding.role,
                "runner": binding.runner,
                "agent": binding.native_binding,
                "model": binding.model,
                "binding_digest": binding.digest,
            }
        )
    return steps


def profile_binding(context: RuntimeContext, row: dict[str, Any]) -> dict[str, Any]:
    profile = effective_profile(context, row)
    name, epoch = _task_selection(row)
    _, project_epoch = _config_profile(context)
    return {
        "profile": profile.snapshot(),
        # Wire key retained; this binds the selection epoch, not TaskPolicy.revision.
        "task_revision": epoch,
        "project_revision": project_epoch if name is None else None,
        "bindings": _step_bindings(context, row, profile),
    }


def repair_profile_binding(context: RuntimeContext, row: dict[str, Any]) -> dict[str, Any]:
    """Describe the derived repair workflow; callers must enforce FP-08 admission."""
    profile = resolve_profile(repair=True)
    return {"profile": profile.snapshot(), "bindings": _step_bindings(context, row, profile)}


def describe_profile(
    context: RuntimeContext, task: dict[str, Any] | None = None, *, selection: Any = _UNSET
) -> dict[str, Any]:
    row = task or {}
    project, _ = _config_profile(context)
    override, _ = _task_selection(row)
    if selection is not _UNSET:
        choice = None if selection is None else validate_profile(selection)
        if task is None:
            project = choice
        else:
            override = choice
    profile = resolve_profile(override, project)
    if profile.id == "legacy":
        profile = resolve_profile(
            override, project, legacy_steps=tuple(step["id"] for step in context.steps(row))
        )
    return {
        "name": profile.id,
        "source": profile.source,
        "version": profile.version,
        "project_default": project or "legacy",
        "task_override": override,
        "steps": _step_bindings(context, row, profile),
    }


def read_task(context: RuntimeContext, task_id: str) -> dict[str, Any]:
    rows = read_tasks_jsonl(context.tasks_file)
    index = find_task_index(rows, task_id)
    if index is None:
        raise ValueError(f"Unknown task: {task_id}")
    return rows[index]


def set_project_profile(context: RuntimeContext, name: str) -> RuntimeContext:
    selection = validate_profile(name)
    if context.legacy or context.config_file is None:
        raise ValueError("Select a registered project to save its workflow profile")
    lease = acquire_execution(context)
    if lease is None:
        raise ValueError("Project is running; workflow profile was not changed")
    try:
        with file_transaction(context.config_file):
            raw = read_object(context.config_file)
            current = raw.get("workflow_profile", context.workflow_profile)
            epoch = raw.get("workflow_profile_revision", context.workflow_profile_revision)
            if type(epoch) is not int or epoch < 0:
                raise ValueError("Invalid project workflow profile revision")
            if current != context.workflow_profile or epoch != context.workflow_profile_revision:
                raise ValueError("Project profile changed; reopen and try again")
            if current == selection:
                return context
            raw.update(workflow_profile=selection, workflow_profile_revision=epoch + 1)
            atomic_json(context.config_file, raw)
            return replace(context, workflow_profile=selection, workflow_profile_revision=epoch + 1)
    finally:
        lease.close()


def set_task_profile(
    context: RuntimeContext, task_id: str, name: str | None, *, expected_profile: str | None
) -> dict[str, Any]:
    if context.legacy:
        raise ValueError("Select a registered project to save a task workflow profile")
    selection = None if name is None else validate_profile(name)
    row = read_task(context, task_id)
    current, _ = _task_selection(row)
    if current != expected_profile:
        raise ValueError("Task profile changed; reopen and try again")
    if current == selection:
        return row
    if row.get("status") == "running":
        raise ValueError("Task is running; workflow profile was not changed")
    if decode_task_platform_policy(row).pool is not None:
        policy = read_task_policy(context, row)
        update_task_policy(
            context,
            TaskRef.from_json(row["platform_task_ref"]),
            policy.revision,
            TaskPolicyPatch(profile=TaskProfile(selection) if selection is not None else None),
            actor="local-operator",
            reason="Manual workflow profile selection",
        )
        return read_task(context, task_id)
    lease = acquire_execution(context)
    if lease is None:
        raise ValueError("Project is running; workflow profile was not changed")
    try:
        with file_transaction(context.tasks_file):
            require_queue_writable(context.tasks_file)
            rows = read_tasks_jsonl(context.tasks_file)
            validate_queue_rows_for_write(rows)
            index = find_task_index(rows, task_id)
            if index is None:
                raise ValueError(f"Unknown task: {task_id}")
            row = rows[index]
            decoded = decode_task_platform_policy(row)
            current, epoch = _task_selection(row)
            if current != expected_profile or decoded.pool is not None:
                raise ValueError("Task profile changed; reopen and try again")
            if row.get("status") == "running":
                raise ValueError("Task is running; workflow profile was not changed")
            row["platform_policy"] = encode_task_platform_policy(
                {**decoded.overrides, "profile": {"name": selection, "epoch": epoch + 1}}, None
            )
            write_tasks_jsonl(context.tasks_file, rows)
            return row
    finally:
        lease.close()
