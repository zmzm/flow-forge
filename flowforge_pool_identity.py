"""Read-only identity binding planning for registered projects."""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator, Sequence
from pathlib import Path

import flowforge_config as config
from flowforge_pool_models import IdentityBinding


class IdentityConflict(Exception):
    def __init__(self, reason: str, message: str | None = None):
        self.reason = reason
        super().__init__(message or reason)


def _identity_path(context: config.RuntimeContext) -> Path:
    state_artifacts = context.artifacts_dir
    if state_artifacts is None:
        state_artifacts = config.state_home() / context.project_id / "artifacts"
    return state_artifacts / "platform" / "v1" / "identity.json"


def read_identity(context: config.RuntimeContext) -> IdentityBinding | None:
    """Read a project identity without creating or modifying any state."""
    path = _identity_path(context)
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return IdentityBinding.from_json(raw)
    except (OSError, ValueError, TypeError, json.JSONDecodeError) as error:
        raise IdentityConflict("invalid_identity", str(error)) from error


def _registered_bindings(context: config.RuntimeContext) -> Iterator[IdentityBinding]:
    for project in config.list_projects(context.config_dir):
        name = project["id"]
        try:
            other = config.resolve_context(name, root=context.config_dir)
        except (OSError, ValueError) as error:
            raise IdentityConflict("invalid_registration", str(error)) from error
        binding = read_identity(other)
        if binding is not None:
            yield binding


def _canonical(path: Path) -> Path:
    return path.resolve()


def _fresh_uuid(reserved: set[uuid.UUID]) -> uuid.UUID:
    while True:
        candidate = uuid.uuid4()
        if candidate not in reserved:
            reserved.add(candidate)
            return candidate


def _validate_bindings(bindings: Sequence[IdentityBinding]) -> None:
    projects: dict[uuid.UUID, IdentityBinding] = {}
    workspace_ids: dict[Path, uuid.UUID] = {}
    workspace_locators: dict[uuid.UUID, Path] = {}
    queue_ids: dict[uuid.UUID, Path] = {}
    queue_owners: dict[Path, IdentityBinding] = {}

    for binding in bindings:
        workspace = _canonical(binding.workspace)
        queue = _canonical(binding.queue)
        previous_project = projects.get(binding.project_id)
        if previous_project is not None and previous_project != binding:
            raise IdentityConflict("uuid_conflict", "project_id is already bound to another object")
        projects[binding.project_id] = binding

        previous_workspace_id = workspace_ids.get(workspace)
        if previous_workspace_id is not None and previous_workspace_id != binding.workspace_id:
            raise IdentityConflict("binding_conflict", "workspace already has a different UUID")
        workspace_ids[workspace] = binding.workspace_id

        previous_workspace = workspace_locators.get(binding.workspace_id)
        if previous_workspace is not None and previous_workspace != workspace:
            raise IdentityConflict(
                "uuid_conflict", "workspace_id is already bound to another object"
            )
        workspace_locators[binding.workspace_id] = workspace

        previous_queue = queue_ids.get(binding.queue_id)
        if previous_queue is not None and previous_queue != queue:
            raise IdentityConflict("uuid_conflict", "queue_id is already bound to another object")
        queue_ids[binding.queue_id] = queue

        previous_owner = queue_owners.get(queue)
        if previous_owner is not None and previous_owner != binding:
            raise IdentityConflict("binding_conflict", "queue already has one owner")
        queue_owners[queue] = binding


def plan_binding(
    context: config.RuntimeContext, bindings: Sequence[IdentityBinding] = ()
) -> IdentityBinding:
    """Return an existing binding or an unsaved in-memory binding for this project."""
    existing = read_identity(context)
    candidates = [binding for binding in _registered_bindings(context)]
    candidates.extend(bindings)
    _validate_bindings(candidates)
    if existing is not None:
        return existing

    workspace = _canonical(context.workspace)
    queue = _canonical(context.tasks_file)
    for binding in candidates:
        if _canonical(binding.queue) == queue:
            if (
                binding.project_name == context.project_id
                and _canonical(binding.workspace) == workspace
            ):
                return binding
            raise IdentityConflict("binding_conflict", "queue is owned by another project")

    workspace_id = next(
        (
            binding.workspace_id
            for binding in candidates
            if _canonical(binding.workspace) == workspace
        ),
        None,
    )
    reserved = {
        identifier
        for binding in candidates
        for identifier in (
            binding.project_id,
            binding.workspace_id,
            binding.queue_id,
        )
    }
    if workspace_id is None:
        workspace_id = _fresh_uuid(reserved)
    else:
        reserved.add(workspace_id)
    project_id = _fresh_uuid(reserved)
    queue_id = _fresh_uuid(reserved)
    return IdentityBinding(
        context.project_id,
        project_id,
        workspace_id,
        queue_id,
        workspace,
        queue,
    )
