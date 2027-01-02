"""Durable shared-pool import, recovery and policy mutation."""

from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import flowforge_config as config
import flowforge_pool_identity as identity
import flowforge_pool_models as models
import flowforge_runner_config as runner_config
import flowforge_storage as storage


class MigrationError(ValueError):
    def __init__(self, reason: str, message: str | None = None):
        self.reason = reason
        super().__init__(message or reason)


def _validate_digest(value: object, label: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{label} must be a string")
    if len(value) != 64 or any(character not in models.SHA256_PATTERN for character in value):
        raise ValueError(f"{label} must be a lowercase SHA-256 digest")
    return value


def _validate_manifest_digest(value: object, label: str) -> str:
    try:
        return _validate_digest(value, label)
    except ValueError as error:
        raise MigrationError("invalid_manifest", str(error)) from error


@dataclass(frozen=True)
class TaskProfile:
    name: str
    revision: int = 1

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not self.name:
            raise ValueError("TaskProfile.name must be a non-empty string")
        if isinstance(self.revision, bool) or not isinstance(self.revision, int):
            raise ValueError("TaskProfile.revision must be an integer")
        if self.revision < 1:
            raise ValueError("TaskProfile.revision must be >= 1")

    @classmethod
    def from_json(cls, value: object) -> TaskProfile:
        if not isinstance(value, dict) or set(value) != {"name", "revision"}:
            raise ValueError("TaskProfile must contain exactly name and revision")
        return cls(str(value["name"]), value["revision"])

    def to_json(self) -> dict[str, object]:
        return {"name": self.name, "revision": self.revision}


@dataclass(frozen=True)
class TaskAcceptance:
    decision_id: str
    task_revision: int
    criteria_digest: str

    def __post_init__(self) -> None:
        if not isinstance(self.decision_id, str) or not self.decision_id:
            raise ValueError("TaskAcceptance.decision_id must be a non-empty string")
        if isinstance(self.task_revision, bool) or not isinstance(self.task_revision, int):
            raise ValueError("TaskAcceptance.task_revision must be an integer")
        if self.task_revision < 1:
            raise ValueError("TaskAcceptance.task_revision must be >= 1")
        _validate_digest(self.criteria_digest, "TaskAcceptance.criteria_digest")

    @classmethod
    def from_json(cls, value: object) -> TaskAcceptance:
        if not isinstance(value, dict) or set(value) != {
            "decision_id",
            "task_revision",
            "criteria_digest",
        }:
            raise ValueError("TaskAcceptance fields must be exact")
        return cls(value["decision_id"], value["task_revision"], value["criteria_digest"])

    def to_json(self) -> dict[str, object]:
        return {
            "decision_id": self.decision_id,
            "task_revision": self.task_revision,
            "criteria_digest": self.criteria_digest,
        }


class Unset:
    __slots__ = ()


UNSET = Unset()


@dataclass(frozen=True)
class TaskPolicyPatch:
    dependencies: tuple[models.Dependency, ...] | Unset = UNSET
    profile: TaskProfile | None | Unset = UNSET


@dataclass(frozen=True)
class TaskPolicy:
    revision: int = 1
    dependencies: tuple[models.Dependency, ...] = ()
    profile: TaskProfile | None = None
    acceptance: TaskAcceptance | None = None
    source_hash: str | None = None
    actor: str = ""
    reason: str = ""
    profile_epoch: int = 0

    def __post_init__(self) -> None:
        if (
            isinstance(self.revision, bool)
            or not isinstance(self.revision, int)
            or self.revision < 1
        ):
            raise ValueError("TaskPolicy.revision must be an integer >= 1")
        if not isinstance(self.dependencies, tuple) or not all(
            isinstance(item, models.Dependency) for item in self.dependencies
        ):
            raise ValueError("TaskPolicy.dependencies must be typed Dependencies")
        if self.profile is not None and not isinstance(self.profile, TaskProfile):
            raise ValueError("TaskPolicy.profile must be a TaskProfile or None")
        if type(self.profile_epoch) is not int or self.profile_epoch < 0:
            raise ValueError("TaskPolicy.profile_epoch must be a non-negative integer")
        if self.acceptance is not None and not isinstance(self.acceptance, TaskAcceptance):
            raise ValueError("TaskPolicy.acceptance must be a TaskAcceptance or None")

    @classmethod
    def from_json(cls, value: object) -> TaskPolicy:
        if not isinstance(value, dict):
            raise ValueError("platform_policy pool must be an object")
        required = {"revision", "dependencies"}
        optional = {"profile", "acceptance", "source_hash", "actor", "reason", "profile_epoch"}
        if not required <= set(value) or not set(value) <= required | optional:
            raise ValueError("invalid platform_policy fields")
        dependencies = tuple(models.Dependency.from_json(item) for item in value["dependencies"])
        profile = None if "profile" not in value else TaskProfile.from_json(value["profile"])
        acceptance = (
            None if "acceptance" not in value else TaskAcceptance.from_json(value["acceptance"])
        )
        source_hash = value.get("source_hash")
        if source_hash is not None:
            source_hash = _validate_digest(source_hash, "platform_policy.source_hash")
        return cls(
            revision=value["revision"],
            dependencies=dependencies,
            profile=profile,
            acceptance=acceptance,
            source_hash=source_hash,
            actor=str(value.get("actor", "")),
            reason=str(value.get("reason", "")),
            profile_epoch=value.get("profile_epoch", 0),
        )

    def to_json(self) -> dict[str, object]:
        result: dict[str, object] = {
            "revision": self.revision,
            "dependencies": [dependency.to_json() for dependency in self.dependencies],
        }
        if self.profile is not None:
            result["profile"] = self.profile.to_json()
        if self.profile_epoch:
            result["profile_epoch"] = self.profile_epoch
        if self.acceptance is not None:
            result["acceptance"] = self.acceptance.to_json()
        if self.source_hash is not None:
            result["source_hash"] = self.source_hash
        result["actor"] = self.actor
        result["reason"] = self.reason
        return result

    def apply_patch(self, patch: TaskPolicyPatch, *, actor: str, reason: str) -> TaskPolicy:
        dependencies = (
            self.dependencies if isinstance(patch.dependencies, Unset) else patch.dependencies
        )
        profile = self.profile if isinstance(patch.profile, Unset) else patch.profile
        profile_changed = profile != self.profile
        semantic_changed = dependencies != self.dependencies or profile_changed
        return dataclasses.replace(
            self,
            dependencies=dependencies,
            profile=profile,
            revision=self.revision + int(semantic_changed),
            profile_epoch=self.profile_epoch + int(profile_changed),
            actor=actor,
            reason=reason,
        )


@dataclass(frozen=True)
class ImportReport:
    project: str
    state: str
    row_count: int
    attempt_count: int
    reason: str
    manifest_id: str | None = None


def _migration_dir(context: config.RuntimeContext) -> Path:
    return identity.identity_path(context).parent / "migrations"


def _manifest_path(context: config.RuntimeContext, manifest_id: str) -> Path:
    return _migration_dir(context) / f"{manifest_id}.json"


def _marker_path(
    context: config.RuntimeContext, manifest_id: str, action: Literal["commit", "rollback"]
) -> Path:
    return _migration_dir(context) / f"{manifest_id}.{action}.json"


def _registry_lock_path(context: config.RuntimeContext) -> Path:
    return config.state_home() / "platform" / "v1" / "registry.lock"


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _file_digest(path: Path) -> str:
    return _digest(path.read_bytes())


def _atomic_json(path: Path, value: object) -> None:
    storage._atomic_text_unchecked(path, json.dumps(value, ensure_ascii=False, indent=2) + "\n")


def _serialize_tasks(tasks: list[dict[str, object]]) -> bytes:
    return ("\n".join(json.dumps(task, ensure_ascii=False) for task in tasks) + "\n").encode(
        "utf-8"
    )


def _identity_bytes(binding: models.IdentityBinding) -> bytes:
    return (json.dumps(binding.to_json(), ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def _identity_state(context: config.RuntimeContext) -> bytes | None:
    path = identity.identity_path(context)
    return path.read_bytes() if path.is_file() else None


def _write_identity_target(context: config.RuntimeContext, manifest: dict[str, object]) -> None:
    record = manifest["identity"]
    assert isinstance(record, dict)
    data = _verified_blob(record, "target_bytes", record["target_hash"])
    storage._atomic_text_unchecked(identity.identity_path(context), data.decode("utf-8"))


def _write_queue_target(context: config.RuntimeContext, manifest: dict[str, object]) -> None:
    record = manifest["queue"]
    assert isinstance(record, dict)
    data = _verified_blob(record, "target_bytes", record["target_hash"])
    storage._write_queue_bytes_unchecked(context.tasks_file, data)


def _unlink(path: Path) -> None:
    try:
        path.unlink()
    except FileNotFoundError:
        return
    directory = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def _attempt_items(tasks: list[dict[str, object]]) -> list[tuple[str, dict[str, object]]]:
    items = []
    for task in tasks:
        history = task.get("history", [])
        if not isinstance(history, list):
            raise MigrationError("invalid_history", "task history must be a list")
        for item in history:
            if not isinstance(item, dict):
                continue
            reference = item.get("ref", {})
            if not isinstance(reference, dict):
                continue
            attempt_id = reference.get("attempt_id")
            if isinstance(attempt_id, str) and attempt_id:
                items.append((attempt_id, item))
    return items


def _attempt_count(tasks: list[dict[str, object]]) -> int:
    identifiers = [identifier for identifier, _ in _attempt_items(tasks)]
    return len(set(identifiers))


def _attempt_bindings(
    tasks: list[dict[str, object]], binding: models.IdentityBinding
) -> dict[str, models.RunRef]:
    bindings: dict[str, models.RunRef] = {}
    seen: set[str] = set()
    for task in tasks:
        task_ref = binding.task_ref(str(task["id"]))
        history = task.get("history", [])
        assert isinstance(history, list)
        for item in history:
            if not isinstance(item, dict):
                continue
            reference = item.get("ref", {})
            if not isinstance(reference, dict):
                continue
            attempt_id = reference.get("attempt_id")
            if not isinstance(attempt_id, str) or not attempt_id:
                continue
            if attempt_id in seen:
                raise MigrationError("duplicate_attempt_id", attempt_id)
            seen.add(attempt_id)
            existing = item.get("platform_run_ref")
            if existing is None:
                bindings[attempt_id] = models.RunRef(task_ref, uuid.uuid4())
            else:
                run_ref = models.RunRef.from_json(existing)
                if run_ref.task != task_ref:
                    raise MigrationError("attempt_binding_mismatch", attempt_id)
                bindings[attempt_id] = run_ref
    return bindings


def _initial_policy(row: dict[str, object]) -> TaskPolicy:
    source_hash = row.get("source_hash")
    if (
        not isinstance(source_hash, str)
        or len(source_hash) != 64
        or any(character not in models.SHA256_PATTERN for character in source_hash)
    ):
        source_hash = None
    return TaskPolicy(source_hash=source_hash)


def encode_row_policy(row: dict[str, object], policy: TaskPolicy) -> dict[str, object]:
    overrides = runner_config.decode_task_platform_policy(row).overrides
    standalone = overrides.pop("profile", None)
    if standalone is not None:
        # The migration changes the policy schema, not the operator's choice.
        # Preserve its epoch even when the last selection cleared an override.
        selection = standalone["name"]
        policy = dataclasses.replace(
            policy,
            profile=TaskProfile(selection) if selection is not None else None,
            revision=max(policy.revision, standalone["epoch"] + 1),
            profile_epoch=standalone["epoch"],
        )
    return runner_config.encode_task_platform_policy(overrides, policy.to_json())


def _build_target_rows(
    tasks: list[dict[str, object]],
    binding: models.IdentityBinding,
    runs: dict[str, models.RunRef],
) -> list[dict[str, object]]:
    target = []
    for row in tasks:
        updated = dict(row)
        local_id = str(row["id"])
        updated["platform_schema_version"] = 1
        updated["platform_task_ref"] = binding.task_ref(local_id).to_json()
        updated["platform_policy"] = encode_row_policy(row, _initial_policy(row))
        history = updated.get("history", [])
        if isinstance(history, list):
            updated["history"] = [
                {
                    **item,
                    "platform_run_ref": runs[str(item["ref"]["attempt_id"])].to_json(),
                }
                if isinstance(item, dict)
                and isinstance(item.get("ref"), dict)
                and isinstance(item["ref"].get("attempt_id"), str)
                and item["ref"]["attempt_id"] in runs
                else item
                for item in history
            ]
        target.append(updated)
    return target


def _manifest_uuids(manifest: dict[str, object]) -> set[str]:
    values: set[str] = set()
    try:
        binding = models.IdentityBinding.from_json(manifest["binding"])
    except (ValueError, TypeError) as error:
        raise MigrationError("invalid_manifest", str(error)) from error
    values.update(str(binding.project_id), str(binding.workspace_id), str(binding.queue_id))
    runs = manifest.get("runs", {})
    assert isinstance(runs, dict)
    for value in runs.values():
        assert isinstance(value, dict)
        values.add(str(value["run_id"]))
    return values


def _record_reservation(context: config.RuntimeContext, manifest: dict[str, object]) -> None:
    path = _migration_dir(context) / "reservations.json"
    records = {"schema_version": 1, "uuids": []}
    if path.is_file():
        raw = json.loads(path.read_text(encoding="utf-8"))
        if (
            not isinstance(raw, dict)
            or type(raw.get("schema_version")) is not int
            or raw.get("schema_version") != 1
            or not isinstance(raw.get("uuids"), list)
        ):
            raise MigrationError("invalid_reservation", "invalid UUID reservations")
        records = raw
    raw_uuids = records["uuids"]
    if not isinstance(raw_uuids, list):
        raise MigrationError("invalid_reservation", "invalid UUID reservations")
    uuids = {str(value) for value in raw_uuids}
    uuids.update(_manifest_uuids(manifest))
    records["uuids"] = sorted(uuids)
    _atomic_json(path, records)


def _record_decision(
    context: config.RuntimeContext,
    manifest: dict[str, object],
    action: Literal["commit", "rollback"],
    actor: str,
) -> None:
    path = _migration_dir(context) / "decisions.json"
    records = {"schema_version": 1, "records": []}
    if path.is_file():
        raw = json.loads(path.read_text(encoding="utf-8"))
        if (
            not isinstance(raw, dict)
            or type(raw.get("schema_version")) is not int
            or raw.get("schema_version") != 1
            or not isinstance(raw.get("records"), list)
        ):
            raise MigrationError("invalid_decision", "invalid migration decisions")
        records = raw
    manifest_id = str(manifest["id"])
    raw_entries = records["records"]
    if not isinstance(raw_entries, list):
        raise MigrationError("invalid_decision", "invalid migration decisions")
    entries = [
        item
        for item in raw_entries
        if not (isinstance(item, dict) and item.get("manifest_id") == manifest_id)
    ]
    entries.append(
        {
            "manifest_id": manifest_id,
            "action": action,
            "actor": actor,
            "schema_version": 1,
        }
    )
    records["records"] = entries
    _atomic_json(path, records)


def _publish_fence(context: config.RuntimeContext, manifest: dict[str, object]) -> None:
    manifest_path = _manifest_path(context, str(manifest["id"]))
    storage._atomic_text_unchecked(
        storage.queue_fence_path(context.tasks_file),
        json.dumps(
            {"schema_version": 1, "manifest_locator": str(manifest_path.resolve())},
            ensure_ascii=False,
        )
        + "\n",
    )


def _validate_manifest(context: config.RuntimeContext, manifest: object) -> dict[str, object]:
    if not isinstance(manifest, dict):
        raise MigrationError("invalid_manifest", "migration manifest must be an object")
    if type(manifest.get("schema_version")) is not int or manifest.get("schema_version") != 1:
        raise MigrationError("unsupported_schema", "unsupported migration schema_version")
    expected = {
        "schema_version",
        "id",
        "project",
        "binding",
        "queue_locator",
        "identity",
        "queue",
        "runs",
    }
    if not expected <= set(manifest) or not set(manifest) <= expected:
        raise MigrationError("invalid_manifest", "invalid migration manifest fields")
    manifest_id = manifest["id"]
    if not isinstance(manifest_id, str):
        raise MigrationError("invalid_manifest", "invalid manifest id")
    try:
        if str(uuid.UUID(manifest_id)) != manifest_id:
            raise ValueError
    except ValueError as error:
        raise MigrationError("invalid_manifest", "invalid manifest id") from error
    if manifest["project"] != context.project_id:
        raise MigrationError("project_mismatch", "manifest belongs to another project")
    try:
        binding = models.IdentityBinding.from_json(manifest["binding"])
    except (ValueError, TypeError) as error:
        raise MigrationError("invalid_manifest", str(error)) from error
    try:
        identity.validate_binding(context, binding)
    except identity.IdentityConflict as error:
        raise MigrationError(error.reason, str(error)) from error
    if identity.canonical(Path(str(manifest["queue_locator"]))) != identity.canonical(
        context.tasks_file
    ):
        raise MigrationError("queue_locator_mismatch", "manifest queue locator mismatch")
    manifest_identity = manifest["identity"]
    queue = manifest["queue"]
    if not isinstance(queue, dict) or not isinstance(manifest_identity, dict):
        raise MigrationError("invalid_manifest", "invalid phase records")
    queue_keys = {
        "locator",
        "backup_locator",
        "original_hash",
        "target_hash",
        "target_bytes",
    }
    identity_keys = {
        "locator",
        "backup_locator",
        "original_hash",
        "target_hash",
        "target_bytes",
    }
    if set(queue) != queue_keys or set(manifest_identity) != identity_keys:
        raise MigrationError("invalid_manifest", "invalid hash records")
    if identity.canonical(Path(str(manifest_identity["locator"]))) != identity.canonical(
        identity.identity_path(context)
    ):
        raise MigrationError("identity_locator_mismatch", "manifest identity locator mismatch")
    queue_hash = queue["original_hash"]
    queue_target_hash = queue["target_hash"]
    identity_hash = manifest_identity["original_hash"]
    identity_target_hash = manifest_identity["target_hash"]
    if not isinstance(queue_hash, str) or not isinstance(queue_target_hash, str):
        raise MigrationError("invalid_manifest", "invalid queue hashes")
    _validate_manifest_digest(queue_hash, "manifest queue original_hash")
    _validate_manifest_digest(queue_target_hash, "manifest queue target_hash")
    if identity_hash is not None:
        _validate_manifest_digest(identity_hash, "manifest identity original_hash")
    _validate_manifest_digest(identity_target_hash, "manifest identity target_hash")
    backup = Path(str(queue["backup_locator"]))
    identity_backup = Path(str(manifest_identity["backup_locator"]))
    if not backup.is_file() or _file_digest(backup) != queue_hash:
        raise MigrationError("manifest_hash_mismatch", "manifest hash mismatch: queue backup")
    if not identity_backup.is_file():
        raise MigrationError("manifest_hash_mismatch", "manifest hash mismatch: identity backup")
    identity_backup_bytes = identity_backup.read_bytes()
    if (identity_hash is None and identity_backup_bytes != b"") or (
        identity_hash is not None and _digest(identity_backup_bytes) != identity_hash
    ):
        raise MigrationError("manifest_hash_mismatch", "manifest hash mismatch: identity backup")
    _verified_blob(queue, "target_bytes", queue_target_hash)
    _verified_blob(manifest_identity, "target_bytes", identity_target_hash)
    if not isinstance(manifest["runs"], dict):
        raise MigrationError("invalid_manifest", "invalid run records")
    return manifest


def _verified_blob(record: dict[str, object], key: str, expected_hash: object) -> bytes:
    value = record.get(key)
    if not isinstance(value, str):
        raise MigrationError("manifest_hash_mismatch", f"manifest hash mismatch: invalid {key}")
    data = value.encode("utf-8")
    if _digest(data) != expected_hash:
        raise MigrationError("manifest_hash_mismatch", f"manifest hash mismatch: {key}")
    return data


def _load_manifest_from_fence(context: config.RuntimeContext) -> dict[str, object]:
    fence_path = storage.queue_fence_path(context.tasks_file)
    try:
        raw = json.loads(fence_path.read_text(encoding="utf-8"))
        if (
            not isinstance(raw, dict)
            or set(raw) != {"schema_version", "manifest_locator"}
            or type(raw["schema_version"]) is not int
            or raw["schema_version"] != 1
            or not isinstance(raw["manifest_locator"], str)
        ):
            raise MigrationError("invalid_fence", "invalid import fence")
        manifest_path = Path(raw["manifest_locator"])
        if not manifest_path.is_absolute() or manifest_path != manifest_path.resolve():
            raise MigrationError("invalid_fence", "invalid manifest locator")
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except MigrationError:
        raise
    except (OSError, ValueError, TypeError, json.JSONDecodeError) as error:
        raise MigrationError("invalid_fence", str(error)) from error
    return _validate_manifest(context, manifest)


def _load_marker(
    context: config.RuntimeContext, manifest: dict[str, object]
) -> Literal["commit", "rollback"] | None:
    present = [
        action
        for action in ("commit", "rollback")
        if _marker_path(context, str(manifest["id"]), action).exists()
    ]
    if len(present) > 1:
        raise MigrationError("invalid_marker", "manifest has both commit and rollback markers")
    for action in ("commit", "rollback"):
        path = _marker_path(context, str(manifest["id"]), action)
        if not path.exists():
            continue
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if (
                not isinstance(raw, dict)
                or type(raw.get("schema_version")) is not int
                or raw.get("schema_version") != 1
                or raw.get("manifest_id") != manifest["id"]
                or raw.get("action") != action
                or not isinstance(raw.get("actor"), str)
            ):
                raise MigrationError("invalid_marker", f"invalid {action} marker")
            return action
        except (OSError, ValueError, TypeError, json.JSONDecodeError) as error:
            raise MigrationError("invalid_marker", str(error)) from error
    return None


def _queue_stats(tasks: list[dict[str, object]]) -> tuple[int, int]:
    return len(tasks), _attempt_count(tasks)


def _is_imported(
    context: config.RuntimeContext, tasks: list[dict[str, object]]
) -> models.IdentityBinding | None:
    binding = identity.read_valid_identity(context)
    platform_rows = [
        row for row in tasks if "platform_task_ref" in row or "platform_schema_version" in row
    ]
    if binding is None:
        if platform_rows:
            raise MigrationError("partial_platform_queue", "identity is missing")
        return None
    if not platform_rows:
        return None
    if len(platform_rows) != len(tasks):
        raise MigrationError("partial_platform_queue", "queue is partially imported")
    for row in platform_rows:
        task_ref = models.TaskRef.from_json(row.get("platform_task_ref"))
        if (
            type(row.get("platform_schema_version")) is not int
            or row.get("platform_schema_version") != 1
        ):
            raise MigrationError("unsupported_schema", "queue row platform schema is unsupported")
        if task_ref != binding.task_ref(str(row["id"])):
            raise MigrationError("partial_platform_queue", "queue row is not imported")
        read_task_policy(context, row)
    return binding


def _all_reserved_uuids(context: config.RuntimeContext) -> set[uuid.UUID]:
    reserved: set[uuid.UUID] = set()
    for project in config.list_projects(context.config_dir):
        try:
            other = config.resolve_context(project["id"], root=context.config_dir)
        except (OSError, ValueError):
            continue
        path = _migration_dir(other) / "reservations.json"
        if not path.is_file():
            continue
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if (
                not isinstance(raw, dict)
                or type(raw.get("schema_version")) is not int
                or raw.get("schema_version") != 1
            ):
                continue
            for value in raw.get("uuids", []):
                if isinstance(value, str):
                    reserved.add(uuid.UUID(value))
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            continue
    return reserved


def _incomplete_manifests(context: config.RuntimeContext) -> list[dict[str, object]]:
    directory = _migration_dir(context)
    manifests = []
    if not directory.is_dir():
        return []
    for path in sorted(directory.glob("*.json")):
        if path.name in {"reservations.json", "decisions.json"} or path.name.count(".") != 1:
            continue
        try:
            manifest = _validate_manifest(context, json.loads(path.read_text(encoding="utf-8")))
        except MigrationError:
            raise
        except (OSError, ValueError, TypeError, json.JSONDecodeError) as error:
            raise MigrationError("invalid_manifest", str(error)) from error
        if _load_marker(context, manifest) is None:
            manifests.append(manifest)
    return manifests


def _phase(
    context: config.RuntimeContext, manifest: dict[str, object]
) -> Literal["original", "identity", "queue", "mismatch"]:
    identity_record = manifest["identity"]
    queue_record = manifest["queue"]
    assert isinstance(identity_record, dict) and isinstance(queue_record, dict)
    identity_data = _identity_state(context)
    identity_hash = None if identity_data is None else _digest(identity_data)
    queue_hash = _file_digest(context.tasks_file)
    identity_original = identity_record["original_hash"]
    identity_target = identity_record["target_hash"]
    queue_original = queue_record["original_hash"]
    queue_target = queue_record["target_hash"]
    if identity_hash == identity_target and queue_hash == queue_target:
        return "queue"
    if identity_hash == identity_target and queue_hash == queue_original:
        return "identity"
    if identity_hash == identity_original and queue_hash == queue_original:
        return "original"
    return "mismatch"


def _assert_hash(path: Path, expected: str | None, actual: str | None, label: str) -> None:
    if expected != actual:
        raise MigrationError(
            f"{label}_hash_mismatch", f"exact {label} bytes do not match the manifest"
        )


def _verified_backup(path: Path, expected_hash: str | None) -> bytes:
    data = path.read_bytes()
    actual_hash = None if expected_hash is None and data == b"" else _digest(data)
    if actual_hash != expected_hash:
        raise MigrationError("manifest_hash_mismatch", f"invalid backup bytes: {path}")
    return data


def _write_commit_marker(
    context: config.RuntimeContext,
    manifest: dict[str, object],
    actor: str,
    action: Literal["commit", "rollback"],
) -> None:
    _atomic_json(
        _marker_path(context, str(manifest["id"]), action),
        {
            "schema_version": 1,
            "manifest_id": manifest["id"],
            "action": action,
            "actor": actor,
        },
    )


def _finish_commit(context: config.RuntimeContext, manifest: dict[str, object], actor: str) -> None:
    identity_record = manifest["identity"]
    queue_record = manifest["queue"]
    assert isinstance(identity_record, dict) and isinstance(queue_record, dict)
    phase = _phase(context, manifest)
    if phase == "mismatch":
        raise MigrationError(
            "queue_hash_mismatch", "queue hash mismatch: current bytes do not match the manifest"
        )
    if phase == "original":
        _write_identity_target(context, manifest)
        phase = _phase(context, manifest)
    if phase == "identity":
        _assert_hash(
            identity.identity_path(context),
            str(identity_record["target_hash"]),
            _digest(_identity_state(context) or b""),
            "identity",
        )
        _assert_hash(
            context.tasks_file,
            str(queue_record["original_hash"]),
            _file_digest(context.tasks_file),
            "queue",
        )
        _write_queue_target(context, manifest)
        phase = _phase(context, manifest)
    if phase != "queue":
        raise MigrationError("phase_mismatch", "import recovery phase is invalid")
    _assert_hash(
        identity.identity_path(context),
        str(identity_record["target_hash"]),
        _digest(_identity_state(context) or b""),
        "identity",
    )
    _assert_hash(
        context.tasks_file,
        str(queue_record["target_hash"]),
        _file_digest(context.tasks_file),
        "queue",
    )
    _write_commit_marker(context, manifest, actor, "commit")
    _record_decision(context, manifest, "commit", actor)
    _unlink(storage.queue_fence_path(context.tasks_file))


def _finish_rollback(
    context: config.RuntimeContext, manifest: dict[str, object], actor: str
) -> None:
    identity_record = manifest["identity"]
    queue_record = manifest["queue"]
    assert isinstance(identity_record, dict) and isinstance(queue_record, dict)
    phase = _phase(context, manifest)
    if phase == "mismatch":
        raise MigrationError(
            "queue_hash_mismatch", "queue hash mismatch: current bytes do not match the manifest"
        )
    if phase == "queue":
        _assert_hash(
            identity.identity_path(context),
            str(identity_record["target_hash"]),
            _digest(_identity_state(context) or b""),
            "identity",
        )
        _assert_hash(
            context.tasks_file,
            str(queue_record["target_hash"]),
            _file_digest(context.tasks_file),
            "queue",
        )
        backup = _verified_backup(
            Path(str(queue_record["backup_locator"])), str(queue_record["original_hash"])
        )
        storage._write_queue_bytes_unchecked(context.tasks_file, backup)
        phase = _phase(context, manifest)
    if phase == "identity":
        _assert_hash(
            identity.identity_path(context),
            str(identity_record["target_hash"]),
            _digest(_identity_state(context) or b""),
            "identity",
        )
        _assert_hash(
            context.tasks_file,
            str(queue_record["original_hash"]),
            _file_digest(context.tasks_file),
            "queue",
        )
        if identity_record["original_hash"] is None:
            _unlink(identity.identity_path(context))
        else:
            original = _verified_backup(
                Path(str(identity_record["backup_locator"])),
                str(identity_record["original_hash"]),
            )
            storage._atomic_text_unchecked(
                identity.identity_path(context), original.decode("utf-8")
            )
        phase = _phase(context, manifest)
    if phase != "original":
        raise MigrationError("phase_mismatch", "rollback phase is invalid")
    _write_commit_marker(context, manifest, actor, "rollback")
    _record_decision(context, manifest, "rollback", actor)
    _unlink(storage.queue_fence_path(context.tasks_file))


def _apply_locked(context: config.RuntimeContext, *, actor: str) -> ImportReport:
    if not context.tasks_file.is_file():
        raise MigrationError("queue_missing", "queue does not exist")
    tasks = storage.read_tasks_jsonl(context.tasks_file)
    storage.validate_queue(tasks)
    row_count, attempt_count = _queue_stats(tasks)

    if storage.queue_fence_path(context.tasks_file).exists():
        active_manifest = _load_manifest_from_fence(context)
        marker = _load_marker(context, active_manifest)
        if marker == "commit":
            if _phase(context, active_manifest) != "queue":
                raise MigrationError("queue_hash_mismatch", "committed bytes changed")
            _record_decision(context, active_manifest, "commit", actor)
            _unlink(storage.queue_fence_path(context.tasks_file))
            return ImportReport(
                context.project_id,
                "imported",
                row_count,
                attempt_count,
                "already_decided",
                str(active_manifest["id"]),
            )
        if marker == "rollback":
            if _phase(context, active_manifest) != "original":
                raise MigrationError("queue_hash_mismatch", "rolled-back bytes changed")
            _record_decision(context, active_manifest, "rollback", actor)
            _unlink(storage.queue_fence_path(context.tasks_file))
            return ImportReport(
                context.project_id,
                "rolled_back",
                row_count,
                attempt_count,
                "already_decided",
                str(active_manifest["id"]),
            )
        _finish_commit(context, active_manifest, actor)
        return ImportReport(
            context.project_id,
            "imported",
            row_count,
            attempt_count,
            "recovered",
            str(active_manifest["id"]),
        )

    binding = _is_imported(context, tasks)
    if binding is not None:
        return ImportReport(
            context.project_id, "imported", row_count, attempt_count, "already_imported"
        )

    original_queue = context.tasks_file.read_bytes()
    original_identity = _identity_state(context)
    candidates = _incomplete_manifests(context)
    manifest: dict[str, object] | None = None
    if candidates:
        if len(candidates) > 1:
            raise MigrationError("ambiguous_manifest", "multiple incomplete manifests")
        candidate = candidates[0]
        candidate_queue = candidate["queue"]
        candidate_identity = candidate["identity"]
        assert isinstance(candidate_queue, dict) and isinstance(candidate_identity, dict)
        if (
            _digest(original_queue) != candidate_queue["original_hash"]
            or (None if original_identity is None else _digest(original_identity))
            != candidate_identity["original_hash"]
        ):
            raise MigrationError(
                "queue_hash_mismatch", "queue changed before the import fence was published"
            )
        manifest = candidate
    else:
        binding = identity.plan_binding(context, reserved_uuids=_all_reserved_uuids(context))
        runs = _attempt_bindings(tasks, binding)
        target_rows = _build_target_rows(tasks, binding, runs)
        target_queue = _serialize_tasks(target_rows)
        target_identity = _identity_bytes(binding)
        manifest_id = str(uuid.uuid4())
        manifest = {
            "schema_version": 1,
            "id": manifest_id,
            "project": context.project_id,
            "binding": binding.to_json(),
            "queue_locator": str(identity.canonical(context.tasks_file)),
            "identity": {
                "locator": str(identity.identity_path(context)),
                "backup_locator": str(_migration_dir(context) / f"{manifest_id}.identity.backup"),
                "original_hash": None if original_identity is None else _digest(original_identity),
                "target_hash": _digest(target_identity),
                "target_bytes": target_identity.decode("utf-8"),
            },
            "queue": {
                "locator": str(identity.canonical(context.tasks_file)),
                "backup_locator": str(_migration_dir(context) / f"{manifest_id}.queue.backup"),
                "original_hash": _digest(original_queue),
                "target_hash": _digest(target_queue),
                "target_bytes": target_queue.decode("utf-8"),
            },
            "runs": {key: value.to_json() for key, value in runs.items()},
        }

    manifest_id = str(manifest["id"])
    backup = _migration_dir(context) / f"{manifest_id}.queue.backup"
    identity_backup = _migration_dir(context) / f"{manifest_id}.identity.backup"
    if not backup.exists():
        storage._atomic_text_unchecked(backup, original_queue.decode("utf-8"))
    if not identity_backup.exists():
        storage._atomic_text_unchecked(
            identity_backup,
            original_identity.decode("utf-8") if original_identity is not None else "",
        )
    _atomic_json(_manifest_path(context, manifest_id), manifest)
    manifest = _validate_manifest(context, manifest)
    _record_reservation(context, manifest)
    _publish_fence(context, manifest)
    _finish_commit(context, manifest, actor)
    return ImportReport(
        context.project_id, "imported", row_count, attempt_count, "completed", manifest_id
    )


def inspect_import(context: config.RuntimeContext) -> ImportReport:
    try:
        tasks = storage.read_tasks_jsonl(context.tasks_file) if context.tasks_file.is_file() else []
        row_count, attempt_count = _queue_stats(tasks)
    except (OSError, ValueError, TypeError, json.JSONDecodeError) as error:
        raise MigrationError("invalid_queue", str(error)) from error
    if storage.queue_fence_path(context.tasks_file).exists():
        active_manifest = _load_manifest_from_fence(context)
        _load_marker(context, active_manifest)
        return ImportReport(
            context.project_id,
            "recovering",
            row_count,
            attempt_count,
            "import_fence",
        )
    if _is_imported(context, tasks) is not None:
        return ImportReport(context.project_id, "imported", row_count, attempt_count, "imported")
    return ImportReport(context.project_id, "pending", row_count, attempt_count, "not_imported")


def apply_import(
    context: config.RuntimeContext, *, actor: str, empty_only: bool = False
) -> ImportReport:
    lease = storage.acquire_execution(context)
    if lease is None:
        try:
            tasks = storage.read_tasks_jsonl(context.tasks_file)
            row_count, attempt_count = _queue_stats(tasks)
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            row_count, attempt_count = 0, 0
        return ImportReport(context.project_id, "busy", row_count, attempt_count, "execution_busy")
    try:
        with storage.file_transaction(_registry_lock_path(context)):
            with storage.file_transaction(context.tasks_file):
                if empty_only and (
                    context.tasks_file.is_symlink()
                    or not context.tasks_file.is_file()
                    or storage.queue_fence_path(context.tasks_file).exists()
                    or _incomplete_manifests(context)
                    or storage.read_tasks_jsonl(context.tasks_file)
                ):
                    raise MigrationError(
                        "explicit_import_required",
                        "Inspect and enroll this queue with flowforge pool import first",
                    )
                return _apply_locked(context, actor=actor)
    finally:
        lease.close()


def recover_import(
    context: config.RuntimeContext,
    *,
    action: Literal["resume", "rollback"],
    actor: str,
) -> ImportReport:
    if not actor.strip():
        raise ValueError("pool recover requires a non-blank actor")
    lease = storage.acquire_execution(context)
    if lease is None:
        raise MigrationError("execution_busy", "cannot recover while execution is active")
    try:
        with storage.file_transaction(_registry_lock_path(context)):
            with storage.file_transaction(context.tasks_file):
                tasks = storage.read_tasks_jsonl(context.tasks_file)
                row_count, attempt_count = _queue_stats(tasks)
                fence = storage.queue_fence_path(context.tasks_file)
                if not fence.exists():
                    markers = list(_migration_dir(context).glob("*.commit.json")) + list(
                        _migration_dir(context).glob("*.rollback.json")
                    )
                    if markers:
                        state = (
                            "imported"
                            if any(path.name.endswith("commit.json") for path in markers)
                            else "rolled_back"
                        )
                        reason = "already_decided"
                    else:
                        state, reason = "rolled_back", "no_durable_intent"
                    return ImportReport(context.project_id, state, row_count, attempt_count, reason)
                manifest = _load_manifest_from_fence(context)
                marker = _load_marker(context, manifest)
                if marker is not None:
                    phase = _phase(context, manifest)
                    if marker == "commit" and phase != "queue":
                        raise MigrationError("queue_hash_mismatch", "committed bytes changed")
                    if marker == "rollback" and phase != "original":
                        raise MigrationError("queue_hash_mismatch", "rolled-back bytes changed")
                    _record_decision(context, manifest, marker, actor)
                    _unlink(fence)
                    state = "imported" if marker == "commit" else "rolled_back"
                    return ImportReport(
                        context.project_id,
                        state,
                        row_count,
                        attempt_count,
                        "already_decided",
                        str(manifest["id"]),
                    )
                if action == "resume":
                    _finish_commit(context, manifest, actor)
                    state, reason = "imported", "recovered"
                else:
                    _finish_rollback(context, manifest, actor)
                    state, reason = "rolled_back", "recovered"
                return ImportReport(
                    context.project_id,
                    state,
                    row_count,
                    attempt_count,
                    reason,
                    str(manifest["id"]),
                )
    finally:
        lease.close()


def read_task_policy(context: config.RuntimeContext, row: dict[str, object]) -> TaskPolicy:
    binding = identity.read_valid_identity(context)
    task_ref = models.TaskRef.from_json(row.get("platform_task_ref"))
    if binding is None:
        raise MigrationError("identity_missing", "task policy requires a project identity")
    if task_ref != binding.task_ref(str(row["id"])):
        raise MigrationError("task_ref_mismatch", "task identity does not match queue owner")
    if (
        type(row.get("platform_schema_version")) is not int
        or row.get("platform_schema_version") != 1
    ):
        raise MigrationError("unsupported_schema", "unsupported task platform schema")
    decoded = runner_config.decode_task_platform_policy(row)
    if decoded.pool is None:
        raise MigrationError("missing_pool_policy", "imported task has no pool policy")
    return TaskPolicy.from_json(decoded.pool)


def update_task_policy(
    context: config.RuntimeContext,
    task: models.TaskRef,
    expected_revision: int,
    patch: TaskPolicyPatch,
    *,
    actor: str,
    reason: str,
) -> TaskPolicy:
    if not actor or not reason:
        raise ValueError("policy mutation requires actor and reason")
    lease = storage.acquire_execution(context)
    if lease is None:
        raise MigrationError("execution_busy", "execution busy while policy CAS is active")
    try:
        with storage.file_transaction(_registry_lock_path(context)):
            with storage.file_transaction(context.tasks_file):
                storage.require_queue_writable(context.tasks_file)
                tasks = storage.read_tasks_jsonl(context.tasks_file)
                index = next(
                    (
                        position
                        for position, row in enumerate(tasks)
                        if models.TaskRef.from_json(row.get("platform_task_ref")) == task
                    ),
                    None,
                )
                if index is None:
                    raise MigrationError("task_not_found", "task reference is not in this queue")
                policy = read_task_policy(context, tasks[index])
                if policy.revision != expected_revision:
                    raise MigrationError(
                        "revision_mismatch",
                        f"policy revision mismatch: is {policy.revision}, expected {expected_revision}",
                    )
                updated = policy.apply_patch(patch, actor=actor, reason=reason)
                tasks[index]["platform_policy"] = encode_row_policy(tasks[index], updated)
                storage.write_tasks_jsonl(context.tasks_file, tasks)
                return updated
    finally:
        lease.close()


def _record_rebind(
    context: config.RuntimeContext,
    expected: models.IdentityBinding,
    replacement: models.IdentityBinding,
    *,
    actor: str,
    reason: str,
) -> None:
    path = identity.identity_path(context).parent / "identity-rebinds.json"
    records: dict[str, object] = {"schema_version": 1}
    entries: list[object] = []
    if path.is_file():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError, json.JSONDecodeError) as error:
            raise MigrationError(
                "invalid_rebind_record", "invalid identity rebind records"
            ) from error
        if (
            not isinstance(raw, dict)
            or type(raw.get("schema_version")) is not int
            or raw.get("schema_version") != 1
            or not isinstance(raw.get("records"), list)
        ):
            raise MigrationError("invalid_rebind_record", "invalid identity rebind records")
        records = raw
        raw_entries = raw.get("records")
        if not isinstance(raw_entries, list):
            raise MigrationError("invalid_rebind_record", "invalid identity rebind records")
        entries = list(raw_entries)
    intent = {
        "schema_version": 1,
        "actor": actor,
        "reason": reason,
        "expected": expected.to_json(),
        "replacement": replacement.to_json(),
        "state": "intent",
    }
    intent_keys = set(intent)
    exact_intent = False
    for entry in entries:
        if not isinstance(entry, dict) or set(entry) != intent_keys:
            raise MigrationError("invalid_rebind_record", "invalid identity rebind intent")
        if (
            type(entry.get("schema_version")) is not int
            or entry.get("schema_version") != 1
            or not isinstance(entry.get("actor"), str)
            or not entry.get("actor")
            or not isinstance(entry.get("reason"), str)
            or not entry.get("reason")
            or entry.get("state") != "intent"
        ):
            raise MigrationError("invalid_rebind_record", "invalid identity rebind intent")
        try:
            models.IdentityBinding.from_json(entry.get("expected"))
            models.IdentityBinding.from_json(entry.get("replacement"))
        except (ValueError, TypeError) as error:
            raise MigrationError("invalid_rebind_record", str(error)) from error
        exact_intent = exact_intent or entry == intent
    if exact_intent:
        return
    entries.append(dict(intent))
    _atomic_json(path, {**records, "records": entries})


def _assert_destination_rows(
    context: config.RuntimeContext, replacement: models.IdentityBinding
) -> None:
    if not context.tasks_file.is_file():
        raise MigrationError("destination_queue_missing", "rebind destination queue is missing")
    tasks = storage.read_tasks_jsonl(context.tasks_file)
    platform_rows = [row for row in tasks if "platform_task_ref" in row]
    if tasks and not platform_rows:
        raise MigrationError("destination_data_mismatch", "destination queue is unbound")
    if not platform_rows:
        return
    if len(platform_rows) != len(tasks):
        raise MigrationError("destination_data_mismatch", "destination queue is partial")
    for row in platform_rows:
        if models.TaskRef.from_json(row.get("platform_task_ref")) != replacement.task_ref(
            str(row["id"])
        ):
            raise MigrationError(
                "destination_data_mismatch", "destination task refs do not preserve identity"
            )


def rebind_identity(
    context: config.RuntimeContext,
    *,
    expected: models.IdentityBinding,
    actor: str,
    reason: str,
) -> models.IdentityBinding:
    if not actor or not reason:
        raise ValueError("identity rebind requires actor and reason")
    lease = storage.acquire_execution(context)
    if lease is None:
        raise MigrationError("execution_busy", "cannot rebind while execution is active")
    try:
        with storage.file_transaction(_registry_lock_path(context)):
            with storage.file_transaction(context.tasks_file):
                current = identity.read_identity(context)
                if current != expected:
                    raise MigrationError(
                        "binding_mismatch", "identity belongs to another registration"
                    )
                destination = models.IdentityBinding(
                    context.project_id,
                    expected.project_id,
                    expected.workspace_id,
                    expected.queue_id,
                    identity.canonical(context.workspace),
                    identity.canonical(context.tasks_file),
                )
                if destination == expected:
                    raise MigrationError(
                        "binding_mismatch", "rebind destination matches the old binding"
                    )
                try:
                    identity.validate_replacement(context, expected, destination)
                except identity.IdentityConflict as error:
                    raise MigrationError(error.reason, str(error)) from error
                _assert_destination_rows(context, destination)
                storage.require_queue_writable(context.tasks_file)
                _record_rebind(
                    context,
                    expected,
                    destination,
                    actor=actor,
                    reason=reason,
                )
                storage.atomic_json(identity.identity_path(context), destination.to_json())
                return destination
    finally:
        lease.close()
