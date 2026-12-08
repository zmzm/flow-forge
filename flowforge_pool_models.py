"""Immutable shared-pool references and strict JSON parsing."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from uuid import UUID

DependencyMode = Literal["exact", "latest_accepted"]
SHA256_PATTERN = "0123456789abcdef"
TASK_REF_KEYS = {"project_id", "workspace_id", "queue_id", "local_id"}
RUN_REF_KEYS = {"task", "run_id"}
DEPENDENCY_KEYS = {"target", "selector"}
IDENTITY_KEYS = {
    "schema_version",
    "project_name",
    "project_id",
    "workspace_id",
    "queue_id",
    "workspace_locator",
    "queue_locator",
}


def _object(value: object, label: str) -> Mapping[str, object]:
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be an object")
    return value


def _exact_keys(value: Mapping[str, object], keys: set[str], label: str) -> None:
    if set(value) != keys:
        raise ValueError(f"{label} fields must be exactly {sorted(keys)}")


def _string(value: object, label: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{label} must be a string")
    return value


def _uuid(value: object, label: str) -> UUID:
    raw = _string(value, label)
    try:
        parsed = UUID(raw)
    except ValueError as error:
        raise ValueError(f"{label} must be a UUID") from error
    if str(parsed) != raw:
        raise ValueError(f"{label} must be canonical lowercase UUID")
    return parsed


def _uuid_instance(value: object, label: str) -> UUID:
    if not isinstance(value, UUID):
        raise ValueError(f"{label} must be a UUID instance")
    return value


def _positive_revision(value: object, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{label} must be an integer >= 1")
    return value


def _digest(value: object, label: str) -> str:
    raw = _string(value, label)
    if len(raw) != 64 or any(character not in SHA256_PATTERN for character in raw):
        raise ValueError(f"{label} must be lowercase SHA-256 hex")
    return raw


def _locator(value: object, label: str) -> Path:
    raw = _string(value, label)
    path = Path(raw)
    if not path.is_absolute():
        raise ValueError(f"{label} must be an absolute path")
    return path


@dataclass(frozen=True)
class TaskRef:
    project_id: UUID
    workspace_id: UUID
    queue_id: UUID
    local_id: str

    def __post_init__(self) -> None:
        _uuid_instance(self.project_id, "TaskRef.project_id")
        _uuid_instance(self.workspace_id, "TaskRef.workspace_id")
        _uuid_instance(self.queue_id, "TaskRef.queue_id")
        if not isinstance(self.local_id, str) or not self.local_id:
            raise ValueError("local_id must be a non-empty string")

    @classmethod
    def from_json(cls, value: object) -> TaskRef:
        raw = _object(value, "TaskRef")
        _exact_keys(raw, TASK_REF_KEYS, "TaskRef")
        return cls(
            _uuid(raw["project_id"], "TaskRef.project_id"),
            _uuid(raw["workspace_id"], "TaskRef.workspace_id"),
            _uuid(raw["queue_id"], "TaskRef.queue_id"),
            _string(raw["local_id"], "TaskRef.local_id"),
        )

    def to_json(self) -> dict[str, str]:
        return {
            "project_id": str(self.project_id),
            "workspace_id": str(self.workspace_id),
            "queue_id": str(self.queue_id),
            "local_id": self.local_id,
        }


@dataclass(frozen=True)
class RunRef:
    task: TaskRef
    run_id: UUID

    def __post_init__(self) -> None:
        if not isinstance(self.task, TaskRef):
            raise ValueError("RunRef.task must be a TaskRef")
        _uuid_instance(self.run_id, "RunRef.run_id")

    @classmethod
    def from_json(cls, value: object) -> RunRef:
        raw = _object(value, "RunRef")
        _exact_keys(raw, RUN_REF_KEYS, "RunRef")
        return cls(TaskRef.from_json(raw["task"]), _uuid(raw["run_id"], "RunRef.run_id"))

    def to_json(self) -> dict[str, object]:
        return {"task": self.task.to_json(), "run_id": str(self.run_id)}


@dataclass(frozen=True)
class DependencySelector:
    mode: DependencyMode
    task_revision: int | None = None
    criteria_digest: str | None = None

    def __post_init__(self) -> None:
        if self.mode not in ("exact", "latest_accepted"):
            raise ValueError("DependencySelector.mode must be exact or latest_accepted")
        if self.mode == "exact":
            if self.task_revision is None or self.criteria_digest is None:
                raise ValueError("exact selector requires task_revision and criteria_digest")
            _positive_revision(self.task_revision, "DependencySelector.task_revision")
            _digest(self.criteria_digest, "DependencySelector.criteria_digest")
        elif self.task_revision is not None or self.criteria_digest is not None:
            raise ValueError("latest_accepted selector cannot contain revision or digest")

    @classmethod
    def exact(cls, task_revision: int, criteria_digest: str) -> DependencySelector:
        return cls("exact", task_revision, criteria_digest)

    @classmethod
    def from_json(cls, value: object) -> DependencySelector:
        raw = _object(value, "DependencySelector")
        expected = {"mode"}
        if raw.get("mode") == "exact":
            expected |= {"task_revision", "criteria_digest"}
        _exact_keys(raw, expected, "DependencySelector")
        mode = _string(raw["mode"], "DependencySelector.mode")
        if mode == "latest_accepted":
            return cls("latest_accepted")
        if mode != "exact":
            raise ValueError("DependencySelector.mode must be exact or latest_accepted")
        return cls(
            "exact",
            _positive_revision(raw["task_revision"], "DependencySelector.task_revision"),
            _digest(raw["criteria_digest"], "DependencySelector.criteria_digest"),
        )

    def to_json(self) -> dict[str, object]:
        if self.mode == "latest_accepted":
            return {"mode": self.mode}
        return {
            "mode": self.mode,
            "task_revision": self.task_revision,
            "criteria_digest": self.criteria_digest,
        }


@dataclass(frozen=True)
class Dependency:
    target: TaskRef
    selector: DependencySelector

    def __post_init__(self) -> None:
        if not isinstance(self.target, TaskRef):
            raise ValueError("Dependency.target must be a TaskRef")
        if not isinstance(self.selector, DependencySelector):
            raise ValueError("Dependency.selector must be a DependencySelector")

    @classmethod
    def from_json(cls, value: object) -> Dependency:
        raw = _object(value, "Dependency")
        _exact_keys(raw, DEPENDENCY_KEYS, "Dependency")
        return cls(TaskRef.from_json(raw["target"]), DependencySelector.from_json(raw["selector"]))

    def to_json(self) -> dict[str, object]:
        return {"target": self.target.to_json(), "selector": self.selector.to_json()}


@dataclass(frozen=True)
class IdentityBinding:
    project_name: str
    project_id: UUID
    workspace_id: UUID
    queue_id: UUID
    workspace: Path
    queue: Path
    schema_version: int = 1

    def __post_init__(self) -> None:
        if not isinstance(self.project_name, str) or not self.project_name:
            raise ValueError("project_name must be a non-empty string")
        if isinstance(self.schema_version, bool) or not isinstance(self.schema_version, int):
            raise ValueError("schema_version must be an integer")
        if self.schema_version != 1:
            raise ValueError("unsupported identity schema_version")
        _uuid_instance(self.project_id, "IdentityBinding.project_id")
        _uuid_instance(self.workspace_id, "IdentityBinding.workspace_id")
        _uuid_instance(self.queue_id, "IdentityBinding.queue_id")
        if not isinstance(self.workspace, Path) or not isinstance(self.queue, Path):
            raise ValueError("identity locators must be Path instances")
        if not self.workspace.is_absolute() or not self.queue.is_absolute():
            raise ValueError("identity locators must be absolute")

    def task_ref(self, local_id: str) -> TaskRef:
        return TaskRef(self.project_id, self.workspace_id, self.queue_id, local_id)

    @classmethod
    def from_json(cls, value: object) -> IdentityBinding:
        raw = _object(value, "IdentityBinding")
        _exact_keys(raw, IDENTITY_KEYS, "IdentityBinding")
        if isinstance(raw["schema_version"], bool) or raw["schema_version"] != 1:
            raise ValueError("unsupported identity schema_version")
        return cls(
            _string(raw["project_name"], "IdentityBinding.project_name"),
            _uuid(raw["project_id"], "IdentityBinding.project_id"),
            _uuid(raw["workspace_id"], "IdentityBinding.workspace_id"),
            _uuid(raw["queue_id"], "IdentityBinding.queue_id"),
            _locator(raw["workspace_locator"], "IdentityBinding.workspace_locator"),
            _locator(raw["queue_locator"], "IdentityBinding.queue_locator"),
        )

    def to_json(self) -> dict[str, object]:
        return {
            "schema_version": self.schema_version,
            "project_name": self.project_name,
            "project_id": str(self.project_id),
            "workspace_id": str(self.workspace_id),
            "queue_id": str(self.queue_id),
            "workspace_locator": str(self.workspace),
            "queue_locator": str(self.queue),
        }
