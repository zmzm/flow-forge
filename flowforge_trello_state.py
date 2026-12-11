"""Trusted Trello mapping and versioned, checksummed adapter records."""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any
from uuid import UUID

from flowforge_config import RuntimeContext, config_home, state_home
from flowforge_pool_identity import identity_path, read_valid_identity
from flowforge_pool_models import IdentityBinding, TaskRef
from flowforge_storage import atomic_json
from flowforge_trello_client import trello_id


class SyncError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def digest(value: object) -> str:
    return hashlib.sha256(
        json.dumps(
            value, sort_keys=True, ensure_ascii=True, separators=(",", ":"), allow_nan=False
        ).encode()
    ).hexdigest()


def scoped_identity(context: RuntimeContext) -> IdentityBinding:
    identity = read_valid_identity(context)
    if identity is None:
        raise SyncError(
            "identity_missing", "Initialize the project identity with flowforge pool import"
        )
    return identity


def _uuid(value: Any) -> str:
    parsed = str(UUID(value))
    if parsed != value:
        raise ValueError("Expected a canonical UUID")
    return parsed


@dataclass(frozen=True)
class CardRef:
    workspace_id: str
    board_id: str
    card_id: str
    provider: str = "trello"

    def __post_init__(self) -> None:
        for value in (self.workspace_id, self.board_id, self.card_id):
            trello_id(value)
        if self.provider != "trello":
            raise ValueError("Invalid card provider")

    @property
    def task_id(self) -> str:
        return "trello-" + digest([self.provider, self.workspace_id, self.card_id])


@dataclass(frozen=True)
class TrelloMapping:
    binding_id: str
    project_id: str
    workspace_id: str
    board_id: str
    ready_list_id: str
    status_lists: dict[str, str]
    publish_results: bool

    @classmethod
    def parse(cls, raw: Any) -> TrelloMapping:
        required = {
            "schema_version",
            "binding_id",
            "project_id",
            "workspace_id",
            "board_id",
            "ready_list_id",
        }
        if (
            not isinstance(raw, dict)
            or not required <= raw.keys() <= required | {"status_lists", "publish_results"}
            or type(raw["schema_version"]) is not int
            or raw["schema_version"] != 1
        ):
            raise ValueError("Invalid Trello mapping fields or schema version")
        statuses = raw.get("status_lists", {})
        publish = raw.get("publish_results", False)
        if (
            not isinstance(statuses, dict)
            or statuses.keys() - {"running", "review", "blocked", "done"}
            or type(publish) is not bool
        ):
            raise ValueError("Invalid Trello outbound configuration")
        statuses = {key: trello_id(value) for key, value in statuses.items()}
        ready = trello_id(raw["ready_list_id"])
        if len(set(statuses.values()) | {ready}) != len(statuses) + 1:
            raise ValueError("Trello Ready and outbound list IDs must be distinct")
        return cls(
            _uuid(raw["binding_id"]),
            _uuid(raw["project_id"]),
            trello_id(raw["workspace_id"]),
            trello_id(raw["board_id"]),
            ready,
            statuses,
            publish,
        )

    def card_ref(self, card_id: str) -> CardRef:
        return CardRef(self.workspace_id, self.board_id, card_id)

    def scope(self, identity: IdentityBinding) -> dict[str, str]:
        return {
            "binding_id": self.binding_id,
            "project_id": self.project_id,
            "workspace_id": self.workspace_id,
            "board_id": self.board_id,
            "native_workspace": str(identity.workspace_id),
            "native_queue": str(identity.queue_id),
        }


def read_mapping(context: RuntimeContext) -> TrelloMapping:
    identity = scoped_identity(context)
    directory = config_home() / "trello"
    path = directory / f"{identity.project_id}.json"
    try:
        current = TrelloMapping.parse(json.loads(path.read_text(encoding="utf-8")))
        if current.project_id != str(identity.project_id):
            raise ValueError("Trello mapping project ID does not match the project identity")
        for other_path in directory.glob("*.json"):
            if other_path == path:
                continue
            other = TrelloMapping.parse(json.loads(other_path.read_text(encoding="utf-8")))
            if other_path.stem != other.project_id:
                raise ValueError("Trello mapping filename does not match its project ID")
            if other.board_id == current.board_id or other.binding_id == current.binding_id:
                raise ValueError("Trello board or binding is already mapped to another project")
    except FileNotFoundError:
        raise SyncError("mapping_missing", f"Missing Trello mapping in {directory}") from None
    except (OSError, ValueError, TypeError, AttributeError) as exc:
        raise SyncError("invalid_mapping", "Invalid or conflicting Trello mapping") from exc
    return current


def registry_path() -> Path:
    return state_home() / "platform" / "v1" / "registry.lock"


def owner_path(card_id: str) -> Path:
    return registry_path().parent / "trello-owners" / (trello_id(card_id) + ".json")


def read_record(path: Path) -> dict[str, Any] | None:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        raise SyncError("invalid_state", "Cannot read Trello state record") from None
    if (
        not isinstance(raw, dict)
        or set(raw) != {"schema_version", "data", "digest"}
        or type(raw["schema_version"]) is not int
        or raw["schema_version"] != 1
        or not isinstance(raw["data"], dict)
        or not _matches_digest(raw["data"], raw["digest"])
    ):
        raise SyncError("invalid_state", "Invalid Trello state record")
    return raw["data"]


def _matches_digest(value: object, expected: object) -> bool:
    try:
        return digest(value) == expected
    except (ValueError, RecursionError):
        return False


def write_record(path: Path, data: dict[str, Any]) -> None:
    atomic_json(path, {"schema_version": 1, "digest": digest(data), "data": data})


@dataclass(frozen=True)
class SyncBinding:
    card: CardRef
    task: TaskRef
    scope: dict[str, str]

    def to_json(self) -> dict[str, Any]:
        return {"card": asdict(self.card), "task": self.task.to_json(), "scope": self.scope}


def is_digest(value: object) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(character in "0123456789abcdef" for character in value)
    )


def _generation(value: Any) -> bool:
    return type(value) is int and value > 0


def _remote_record(value: Any, board_id: str) -> bool:
    if (
        not isinstance(value, dict)
        or set(value) != {"board_id", "list_id", "closed", "list_action"}
        or value["board_id"] != board_id
        or type(value["closed"]) is not bool
    ):
        return False
    try:
        trello_id(value["list_id"])
        if value["list_action"] is not None:
            trello_id(value["list_action"])
    except ValueError:
        return False
    return True


def _valid_receipt(value: Any, board_id: str) -> bool:
    return (
        isinstance(value, dict)
        and set(value) == {"generation", "source_digest", "file_hash", "title", "remote"}
        and _generation(value["generation"])
        and is_digest(value["source_digest"])
        and is_digest(value["file_hash"])
        and isinstance(value["title"], str)
        and _remote_record(value["remote"], board_id)
    )


def _valid_observation(value: Any, board_id: str) -> bool:
    if (
        not isinstance(value, dict)
        or not _generation(value.get("generation"))
        or not is_digest(value.get("token"))
    ):
        return False
    if set(value) == {"generation", "token"}:
        return True
    if set(value) != {"generation", "token", "source_digest", "remote", "source_action"}:
        return False
    if value["source_action"] is not None:
        try:
            trello_id(value["source_action"])
        except ValueError:
            return False
    return is_digest(value["source_digest"]) and _remote_record(value["remote"], board_id)


def _valid_pending(value: Any, board_id: str) -> bool:
    return (
        isinstance(value, dict)
        and set(value) == {"previous", "target", "receipt"}
        and is_digest(value["previous"])
        and is_digest(value["target"])
        and _valid_receipt(value["receipt"], board_id)
    )


@dataclass(frozen=True)
class State:
    root: Path
    mapping: TrelloMapping
    identity: IdentityBinding

    @classmethod
    def open(cls, context: RuntimeContext) -> State:
        mapping = read_mapping(context)
        identity = scoped_identity(context)
        if str(identity.project_id) != mapping.project_id:
            raise SyncError("conflict", "Project identity changed while loading the mapping")
        root = identity_path(context).parent / "integrations" / mapping.binding_id
        existing = read_record(root / "binding.json")
        if existing is not None and existing != mapping.scope(identity):
            raise SyncError("conflict", "Trello binding already belongs to a different scope")
        if context.tasks_dir is not None and root.resolve().is_relative_to(
            context.tasks_dir.resolve()
        ):
            raise SyncError(
                "invalid_mapping", "Trello snapshots must be outside the directory source"
            )
        return cls(root, mapping, identity)

    def binding(self, card_id: str) -> SyncBinding:
        ref = self.mapping.card_ref(card_id)
        return SyncBinding(
            ref, self.identity.task_ref(ref.task_id), self.mapping.scope(self.identity)
        )

    def card_path(self, card_id: str) -> Path:
        return self.root / "cards" / (trello_id(card_id) + ".json")

    def read_card(self, card_id: str) -> dict[str, Any]:
        data = read_record(self.card_path(card_id))
        if data is None:
            return {}
        board = self.mapping.board_id
        if (
            data.get("binding") != self.binding(card_id).to_json()
            or set(data) - {"binding", "observation", "receipt", "pending", "ack_list"}
            or not _valid_observation(data.get("observation"), board)
            or "receipt" in data
            and not _valid_receipt(data["receipt"], board)
            or "pending" in data
            and not _valid_pending(data["pending"], board)
            or "ack_list" in data
            and not _remote_record(data["ack_list"], board)
        ):
            raise SyncError("invalid_state", "Invalid Trello card binding")
        return data

    def write_card(self, card_id: str, data: dict[str, Any]) -> None:
        write_record(self.card_path(card_id), {**data, "binding": self.binding(card_id).to_json()})

    def card_ids(self) -> set[str]:
        return {trello_id(path.stem) for path in (self.root / "cards").glob("*.json")}


@dataclass(frozen=True)
class Outcome:
    card_id: str
    disposition: str
    task_ref: dict[str, Any] | None = None
    detail: str = ""
    operation: str | None = None
    revisions: dict[str, Any] | None = None


@dataclass(frozen=True)
class SyncReport:
    digest: str
    outcomes: tuple[Outcome, ...]
