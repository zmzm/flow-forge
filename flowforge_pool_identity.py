"""Read-only identity binding planning for registered projects."""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from pathlib import Path

import flowforge_config as config
from flowforge_pool_models import IdentityBinding


@dataclass(frozen=True)
class _RegistrationRecord:
    registration: str
    context: config.RuntimeContext
    binding: IdentityBinding | None


@dataclass(frozen=True)
class RegistrationView:
    """One registered project's identity metadata for read-only pool inspection."""

    registration: str
    context: config.RuntimeContext | None
    binding: IdentityBinding | None = None
    error_reason: str | None = None
    error_detail: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.registration, str) or not self.registration:
            raise ValueError("RegistrationView.registration must be a non-empty string")
        if self.context is not None and not isinstance(self.context, config.RuntimeContext):
            raise ValueError("RegistrationView.context must be a RuntimeContext or None")
        if self.binding is not None and not isinstance(self.binding, IdentityBinding):
            raise ValueError("RegistrationView.binding must be an IdentityBinding or None")
        if self.error_reason is not None and not isinstance(self.error_reason, str):
            raise ValueError("RegistrationView.error_reason must be a string or None")
        if not isinstance(self.error_detail, str):
            raise ValueError("RegistrationView.error_detail must be a string")


_UUIDBinding = tuple[uuid.UUID, str, object, IdentityBinding]


class IdentityConflict(Exception):
    def __init__(self, reason: str, message: str | None = None):
        self.reason = reason
        super().__init__(message or reason)


def _identity_path(context: config.RuntimeContext) -> Path:
    state_artifacts = context.artifacts_dir
    if state_artifacts is None:
        state_artifacts = config.state_home() / context.project_id / "artifacts"
    return state_artifacts / "platform" / "v1" / "identity.json"


def identity_path(context: config.RuntimeContext) -> Path:
    return _identity_path(context)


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


def read_valid_identity(context: config.RuntimeContext) -> IdentityBinding | None:
    """Read a binding while rejecting stale locators used as authority."""
    records = _registered_records(context)
    for record in records:
        _validate_registration(record)
    current = next(
        (record for record in records if record.context.config_file == context.config_file),
        None,
    )
    if current is None:
        raise IdentityConflict("unregistered_project", "context is not a registered project")
    return current.binding


def validate_binding(context: config.RuntimeContext, binding: IdentityBinding) -> IdentityBinding:
    """Validate an unsaved or stored binding against canonical registrations."""
    records = _registered_records(context)
    for record in records:
        _validate_registration(record)
    current = next(
        (record for record in records if record.context.config_file == context.config_file),
        None,
    )
    if current is None:
        raise IdentityConflict("unregistered_project", "context is not a registered project")
    if binding.project_name != context.project_id:
        raise IdentityConflict("binding_conflict", "identity belongs to another registration")
    if _canonical(binding.workspace) != _canonical(context.workspace):
        raise IdentityConflict("workspace_locator_mismatch", "binding workspace does not match")
    if _canonical(binding.queue) != _canonical(context.tasks_file):
        raise IdentityConflict("queue_locator_mismatch", "binding queue does not match")
    others = [record.binding for record in records if record is not current and record.binding]
    _validate_bindings([binding, *others])
    if current.binding is not None and current.binding != binding:
        raise IdentityConflict("binding_mismatch", "stored identity does not match binding")
    return binding


def _registered_records(context: config.RuntimeContext) -> list[_RegistrationRecord]:
    records = []
    for project in config.list_projects(context.config_dir):
        name = project["id"]
        try:
            other = config.resolve_context(name, root=context.config_dir)
        except (OSError, ValueError) as error:
            raise IdentityConflict("invalid_registration", str(error)) from error
        binding = read_identity(other)
        records.append(_RegistrationRecord(name, other, binding))
    return records


def read_registration_views(root: Path | None = None) -> tuple[RegistrationView, ...]:
    """Read registrations once without mutating identity or queue state.

    Individual invalid registrations or identities are quarantined as
    diagnostics instead of failing the whole read-only list.  Known bindings
    are then checked for locator and UUID ownership conflicts; affected
    bindings are removed from the healthy set without changing persisted data.
    """

    config_root = root or config.config_home()
    views: list[RegistrationView] = []
    for project in config.list_projects(config_root):
        name = project["id"]
        try:
            context = config.resolve_context(name, root=config_root)
        except (OSError, ValueError, TypeError, RuntimeError) as error:
            views.append(
                RegistrationView(
                    name,
                    None,
                    error_reason="invalid_registration",
                    error_detail=str(error),
                )
            )
            continue
        try:
            binding = read_identity(context)
        except IdentityConflict as error:
            views.append(
                RegistrationView(
                    name,
                    context,
                    error_reason=error.reason,
                    error_detail=str(error),
                )
            )
            continue
        views.append(RegistrationView(name, context, binding))
    return _quarantine_registration_views(tuple(views))


def _quarantine_registration_views(
    views: tuple[RegistrationView, ...],
) -> tuple[RegistrationView, ...]:
    result = list(views)

    for index, view in enumerate(result):
        if view.error_reason is not None or view.binding is None or view.context is None:
            continue
        try:
            _validate_registration(
                _RegistrationRecord(view.registration, view.context, view.binding)
            )
        except IdentityConflict as error:
            result[index] = _view_with_error(view, error)

    valid: dict[int, IdentityBinding] = {
        index: view.binding
        for index, view in enumerate(result)
        if view.error_reason is None and view.binding is not None
    }
    conflicts: dict[int, IdentityConflict] = {}
    uuid_entries: dict[uuid.UUID, list[tuple[int, str, object, IdentityBinding]]] = {}
    for index, binding in valid.items():
        for identifier, kind, locator, owner in (
            (binding.project_id, "project", binding, binding),
            (binding.workspace_id, "workspace", _canonical(binding.workspace), binding),
            (binding.queue_id, "queue", _canonical(binding.queue), binding),
        ):
            uuid_entries.setdefault(identifier, []).append((index, kind, locator, owner))

    for _identifier, entries in uuid_entries.items():
        if len(entries) < 2:
            continue
        kinds = {entry[1] for entry in entries}
        if len(kinds) > 1:
            conflict = IdentityConflict("uuid_conflict", "UUID is bound to different object kinds")
        elif kinds == {"project"} and len({entry[3] for entry in entries}) > 1:
            conflict = IdentityConflict("uuid_conflict", "project UUID is bound to another object")
        elif kinds == {"workspace"} and len({entry[2] for entry in entries}) > 1:
            conflict = IdentityConflict(
                "uuid_conflict", "workspace UUID is bound to another locator"
            )
        elif kinds == {"queue"} and len({entry[3] for entry in entries}) > 1:
            conflict = IdentityConflict("uuid_conflict", "queue UUID is bound to another object")
        else:
            continue
        for index, _, _, _ in entries:
            conflicts[index] = conflict

    for index in conflicts:
        valid.pop(index, None)

    workspace_ids: dict[Path, uuid.UUID] = {}
    queue_owners: dict[Path, IdentityBinding] = {}
    for index in sorted(valid):
        binding = valid[index]
        workspace = _canonical(binding.workspace)
        queue = _canonical(binding.queue)
        previous_workspace_id = workspace_ids.get(workspace)
        if previous_workspace_id is not None and previous_workspace_id != binding.workspace_id:
            conflicts[index] = IdentityConflict(
                "binding_conflict", "workspace already has a different UUID"
            )
            continue
        workspace_ids[workspace] = binding.workspace_id
        previous_owner = queue_owners.get(queue)
        if previous_owner is not None and previous_owner != binding:
            conflicts[index] = IdentityConflict("binding_conflict", "queue already has one owner")
            continue
        queue_owners[queue] = binding

    for index, conflict in conflicts.items():
        view = result[index]
        if view.error_reason is None:
            result[index] = _view_with_error(view, conflict)
    return tuple(result)


def _view_with_error(view: RegistrationView, error: IdentityConflict) -> RegistrationView:
    return replace(
        view,
        binding=None,
        error_reason=error.reason,
        error_detail=str(error),
    )


def _canonical(path: Path) -> Path:
    return path.resolve()


def canonical(path: Path) -> Path:
    return _canonical(path)


def _fresh_uuid(reserved: set[uuid.UUID]) -> uuid.UUID:
    while True:
        candidate = uuid.uuid4()
        if candidate not in reserved:
            reserved.add(candidate)
            return candidate


def _validate_registration(record: _RegistrationRecord) -> None:
    binding = record.binding
    if binding is None:
        return
    if binding.project_name != record.registration:
        raise IdentityConflict("binding_conflict", "identity belongs to another registration")
    if _canonical(binding.workspace) != _canonical(record.context.workspace):
        raise IdentityConflict("binding_conflict", "identity workspace locator is stale")
    if _canonical(binding.queue) != _canonical(record.context.tasks_file):
        raise IdentityConflict("binding_conflict", "identity queue locator is stale")


def _validate_bindings(bindings: Sequence[IdentityBinding]) -> None:
    uuid_bindings: dict[uuid.UUID, list[tuple[str, object, IdentityBinding]]] = {}
    workspace_ids: dict[Path, uuid.UUID] = {}
    queue_owners: dict[Path, IdentityBinding] = {}

    for binding in bindings:
        workspace = _canonical(binding.workspace)
        queue = _canonical(binding.queue)
        entries: list[_UUIDBinding] = [
            (binding.project_id, "project", binding, binding),
            (binding.workspace_id, "workspace", workspace, binding),
            (binding.queue_id, "queue", queue, binding),
        ]
        for identifier, kind, locator, _binding_owner in entries:
            previous_entries = uuid_bindings.setdefault(identifier, [])
            for previous_kind, previous_locator, previous_binding in previous_entries:
                if previous_kind != kind:
                    raise IdentityConflict(
                        "uuid_conflict", "UUID is bound to different object kinds"
                    )
                if kind == "workspace":
                    if previous_locator != locator:
                        raise IdentityConflict(
                            "uuid_conflict", "workspace UUID is bound to another locator"
                        )
                elif previous_binding != binding:
                    raise IdentityConflict(
                        "uuid_conflict", "UUID is bound to another canonical object"
                    )
            previous_entries.append((kind, locator, binding))

        previous_workspace_id = workspace_ids.get(workspace)
        if previous_workspace_id is not None and previous_workspace_id != binding.workspace_id:
            raise IdentityConflict("binding_conflict", "workspace already has a different UUID")
        workspace_ids[workspace] = binding.workspace_id

        previous_owner = queue_owners.get(queue)
        if previous_owner is not None and previous_owner != binding:
            raise IdentityConflict("binding_conflict", "queue already has one owner")
        queue_owners[queue] = binding


def validate_replacement(
    context: config.RuntimeContext,
    expected: IdentityBinding,
    replacement: IdentityBinding,
) -> None:
    """CAS and canonical ownership validation for an explicit identity move."""
    records = _registered_records(context)
    current = next(
        (record for record in records if record.context.config_file == context.config_file),
        None,
    )
    if current is None:
        raise IdentityConflict("unregistered_project", "context is not a registered project")
    if current.binding != expected:
        raise IdentityConflict("binding_mismatch", "stored identity does not match expected")
    others = [record.binding for record in records if record is not current and record.binding]
    for record in records:
        if record is not current:
            _validate_registration(record)
    _validate_bindings([replacement, *others])


def plan_binding(
    context: config.RuntimeContext,
    bindings: Sequence[IdentityBinding] = (),
    reserved_uuids: Iterable[uuid.UUID] = (),
) -> IdentityBinding:
    """Return an existing binding or an unsaved in-memory binding for this project."""
    records = _registered_records(context)
    for record in records:
        _validate_registration(record)
    current_record = next(
        (record for record in records if record.context.config_file == context.config_file),
        None,
    )
    if current_record is None:
        raise IdentityConflict("unregistered_project", "context is not a registered project")
    if current_record.registration != context.project_id:
        raise IdentityConflict(
            "binding_conflict", "context project name does not match registration"
        )

    candidates = [record.binding for record in records if record.binding is not None]
    candidates.extend(bindings)
    _validate_bindings(candidates)
    if current_record.binding is not None:
        return current_record.binding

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
    reserved.update(reserved_uuids)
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
