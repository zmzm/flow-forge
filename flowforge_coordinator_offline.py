"""Shared coordinator journal and policy with an injectable transport."""

from __future__ import annotations

import json
import os
import re
import stat
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol
from uuid import UUID, uuid4

from flowforge_pool import PoolResult, ReadinessEvidence
from flowforge_pool_models import RunRef, TaskRef
from flowforge_profiles import validate_profile
from flowforge_storage import atomic_json, file_transaction

_MAX = 2**63 - 1
_TRANSPORT_TERMINAL = frozenset({"succeeded", "failed", "cancelled"})
_TERMINAL = _TRANSPORT_TERMINAL | {"not_dispatched"}
_STATES = _TERMINAL | {"pending", "running", "unknown"}


def _uint(value: object, minimum: int = 0) -> int:
    if type(value) is not int or not minimum <= value <= _MAX:
        raise ValueError("Invalid coordinator integer")
    return value


def _digest(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[a-f0-9]{64}", value):
        raise ValueError("Invalid coordinator digest")
    return value


def _uuid(value: object) -> UUID:
    if not isinstance(value, str) or str(parsed := UUID(value)) != value:
        raise ValueError("Invalid coordinator UUID")
    return parsed


def _fields(value: object, keys: set[str]) -> Mapping:
    if not isinstance(value, dict) or set(value) != keys:
        raise ValueError("Invalid coordinator fields")
    return value


def _unique_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate coordinator field")
        result[key] = value
    return result


@dataclass(frozen=True)
class Target:
    task: TaskRef
    revision: int
    source_digest: str
    profile: str
    readiness: ReadinessEvidence

    def __post_init__(self) -> None:
        if not isinstance(self.task, TaskRef) or not isinstance(self.readiness, ReadinessEvidence):
            raise ValueError("Invalid coordinator target")
        _uint(self.revision, 1)
        _digest(self.source_digest)
        validate_profile(self.profile)

    def json(self) -> dict:
        return {
            "task": self.task.to_json(),
            "revision": self.revision,
            "source_digest": self.source_digest,
            "profile": self.profile,
            "scope_digest": self.readiness.scope_digest,
            "criteria_digest": self.readiness.criteria_digest,
            "profile_digest": self.readiness.profile_digest,
            "preflight": self.readiness.preflight,
        }

    @classmethod
    def parse(cls, raw: object) -> Target:
        data = _fields(
            raw,
            {
                "task",
                "revision",
                "source_digest",
                "profile",
                "scope_digest",
                "criteria_digest",
                "profile_digest",
                "preflight",
            },
        )
        return cls(
            TaskRef.from_json(data["task"]),
            data["revision"],
            data["source_digest"],
            data["profile"],
            ReadinessEvidence(
                data["scope_digest"],
                data["criteria_digest"],
                data["profile_digest"],
                data["preflight"],
            ),
        )


@dataclass(frozen=True)
class Grant:
    request: UUID
    target: Target
    expires_at: int
    max_seconds: int
    max_cost_micros: int | None
    unknown_cost_one_run: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.request, UUID) or not isinstance(self.target, Target):
            raise ValueError("Invalid coordinator grant")
        _uint(self.expires_at, 1)
        _uint(self.max_seconds, 1)
        if type(self.unknown_cost_one_run) is not bool:
            raise ValueError("Invalid unknown cost consent")
        if self.unknown_cost_one_run:
            if self.max_cost_micros is not None:
                raise ValueError("Unknown cost conflicts with a hard cap")
        else:
            _uint(self.max_cost_micros)

    def json(self) -> dict:
        return {
            "request": str(self.request),
            "target": self.target.json(),
            "expires_at": self.expires_at,
            "max_seconds": self.max_seconds,
            "max_cost_micros": self.max_cost_micros,
            **({"unknown_cost_one_run": True} if self.unknown_cost_one_run else {}),
        }

    @classmethod
    def parse(cls, raw: object) -> Grant:
        keys = {"request", "target", "expires_at", "max_seconds", "max_cost_micros"}
        if isinstance(raw, dict) and raw.get("unknown_cost_one_run") is True:
            keys.add("unknown_cost_one_run")
        data = _fields(raw, keys)
        return cls(
            _uuid(data["request"]),
            Target.parse(data["target"]),
            data["expires_at"],
            data["max_seconds"],
            data["max_cost_micros"],
            data.get("unknown_cost_one_run", False),
        )


@dataclass(frozen=True)
class Admission:
    """Trusted, freshly gathered inputs; queue labels are not authorizations."""

    pool: PoolResult
    target: Target
    required_seconds: int | None
    required_cost_micros: int | None

    def validate(self, grant: Grant) -> None:
        rows = [row for row in self.pool.tasks if row.task == grant.target.task]
        if (
            grant.target != self.target
            or self.pool.project_errors
            or any(row.state == "running" for row in self.pool.tasks)
            or len(rows) != 1
            or rows[0].state != "ready"
            or rows[0].reasons
        ):
            raise ValueError("Coordinator admission not ready or grant changed")
        if _uint(self.required_seconds, 1) > grant.max_seconds or (
            self.required_cost_micros is not None
            if grant.unknown_cost_one_run
            else _uint(self.required_cost_micros) > _uint(grant.max_cost_micros)
        ):
            raise ValueError("Coordinator grant caps insufficient")


@dataclass(frozen=True)
class Plan:
    grant: Grant
    run: RunRef
    claimed_at: int
    deadline: int


@dataclass(frozen=True)
class Observation:
    request: UUID
    run: RunRef
    state: str


class OfflineTransport(Protocol):
    """Trusted transport boundary; methods must be bounded and not reenter the journal."""

    def submit_once(self, plan: Plan) -> Observation | None: ...
    def lookup(self, plan: Plan) -> Observation | None: ...
    def request_stop(self, plan: Plan) -> bool | None:
        """Deliver an idempotent stop for the exact request and RunRef."""
        ...


@dataclass
class Receipt:
    plan: Plan
    state: str = "pending"
    stop_status: str = "none"

    def json(self) -> dict:
        return {
            "grant": self.plan.grant.json(),
            "run": self.plan.run.to_json(),
            "claimed_at": self.plan.claimed_at,
            "deadline": self.plan.deadline,
            "state": self.state,
            "stop_status": self.stop_status,
        }

    @classmethod
    def parse(cls, raw: object) -> Receipt:
        data = _fields(raw, {"grant", "run", "claimed_at", "deadline", "state", "stop_status"})
        grant = Grant.parse(data["grant"])
        run = RunRef.from_json(data["run"])
        claimed_at = _uint(data["claimed_at"])
        deadline = _uint(data["deadline"], 1)
        if (
            run.task != grant.target.task
            or claimed_at >= grant.expires_at
            or deadline != claimed_at + grant.max_seconds
            or not isinstance(data["state"], str)
            or data["state"] not in _STATES
            or not isinstance(data["stop_status"], str)
            or data["stop_status"] not in {"none", "requested", "delivered"}
        ):
            raise ValueError("Invalid coordinator receipt")
        return cls(Plan(grant, run, claimed_at, deadline), data["state"], data["stop_status"])


@dataclass
class _Journal:
    paused: set[UUID]
    consumed: dict[UUID, Receipt]

    @property
    def active(self) -> Receipt | None:
        active = [r for r in self.consumed.values() if r.state not in _TERMINAL]
        if len(active) > 1:
            raise ValueError("Coordinator journal has multiple active slots")
        return active[0] if active else None


class OfflineCoordinator:
    """One trusted private journal for one scope, with no background execution."""

    def __init__(
        self,
        root: Path,
        transport: OfflineTransport,
        admission: Callable[[TaskRef], Admission],
        now: Callable[[], int],
    ) -> None:
        self._root_identity = self._inspect_root(root)
        self.path = root / "coordinator.json"
        self.transport, self.admission, self.now = transport, admission, now

    @staticmethod
    def _inspect_root(root: Path) -> tuple[int, int]:
        if not root.is_absolute() or root.resolve() != root:
            raise ValueError("Coordinator state directory must be canonical")
        info = root.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError("Coordinator state directory must be private")
        return info.st_dev, info.st_ino

    @classmethod
    def create(
        cls,
        root: Path,
        transport: OfflineTransport,
        admission: Callable[[TaskRef], Admission],
        now: Callable[[], int],
    ) -> OfflineCoordinator:
        """Explicitly provision a new scope; never initialize an existing directory."""
        if not root.is_absolute() or root.resolve() != root:
            raise ValueError("Coordinator state directory must be canonical")
        root.mkdir(mode=0o700)
        coordinator = cls(root, transport, admission, now)
        with coordinator._lock():
            coordinator._save(_Journal(set(), {}))
        return coordinator

    def _checked_file(self, path: Path) -> bool:
        try:
            info = path.lstat()
        except FileNotFoundError:
            return False
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
            raise ValueError("Unsafe coordinator state file")
        return True

    def _load(self) -> _Journal:
        if not self._checked_file(self.path):
            raise ValueError("Coordinator journal is missing; restore recorded state")
        data = _fields(
            json.loads(self.path.read_text(), object_pairs_hook=_unique_pairs),
            {"version", "paused", "consumed"},
        )
        if (
            type(data["version"]) is not int
            or data["version"] != 1
            or not isinstance(data["paused"], list)
            or not isinstance(data["consumed"], dict)
        ):
            raise ValueError("Invalid coordinator journal")
        paused = {_uuid(value) for value in data["paused"]}
        consumed = {_uuid(key): Receipt.parse(value) for key, value in data["consumed"].items()}
        if (
            len(paused) != len(data["paused"])
            or any(key != value.plan.grant.request for key, value in consumed.items())
            or len({value.plan.run.run_id for value in consumed.values()}) != len(consumed)
        ):
            raise ValueError("Invalid coordinator journal identity")
        journal = _Journal(paused, consumed)
        _ = journal.active
        return journal

    def _save(self, journal: _Journal) -> None:
        atomic_json(
            self.path,
            {
                "version": 1,
                "paused": sorted(map(str, journal.paused)),
                "consumed": {str(k): r.json() for k, r in journal.consumed.items()},
            },
        )

    def _lock(self) -> AbstractContextManager[None]:
        if self._inspect_root(self.path.parent) != self._root_identity:
            raise ValueError("Coordinator state directory changed")
        self._checked_file(self.path)
        self._checked_file(self.path.with_name(self.path.name + ".mutation.lock"))
        return file_transaction(self.path)

    def pause(self, project: UUID, paused: bool = True) -> None:
        if not isinstance(project, UUID) or type(paused) is not bool:
            raise ValueError("Invalid pause request")
        with self._lock():
            journal = self._load()
            if paused:
                journal.paused.add(project)
            else:
                journal.paused.discard(project)
            self._save(journal)

    def is_paused(self, project: UUID) -> bool:
        with self._lock():
            return project in self._load().paused

    def receipt(self, request: UUID) -> Receipt:
        """Read one atomic snapshot without waiting behind a slow admission writer."""
        if self._inspect_root(self.path.parent) != self._root_identity:
            raise ValueError("Coordinator state directory changed")
        receipt = self._load().consumed.get(request)
        if receipt is None:
            raise ValueError("Unknown coordinator request")
        return receipt

    def acknowledge_stop(self, plan: Plan) -> None:
        """The foreground owner has requested cancellation from its RunControl."""
        with self._lock():
            journal = self._load()
            receipt = journal.active
            if receipt and receipt.plan == plan and receipt.stop_status == "requested":
                receipt.stop_status = "delivered"
                self._save(journal)

    def authorize_dispatch(self, plan: Plan, validate: Callable[[], None]) -> bool:
        """Serialize the live claimant's final admission with pause and stop intents."""
        with self._lock():
            journal = self._load()
            receipt = journal.active
            if receipt is None or receipt.plan != plan:
                raise ValueError("Coordinator plan changed")
            try:
                allowed = (
                    plan.run.task.project_id not in journal.paused and receipt.stop_status == "none"
                )
                if allowed:
                    validate()
                    now = _uint(self.now())
                    allowed = plan.claimed_at <= now < min(plan.grant.expires_at, plan.deadline)
            except Exception:
                receipt.state = "not_dispatched"
                self._save(journal)
                raise
            receipt.state = "running" if allowed else "not_dispatched"
            self._save(journal)
            return allowed

    def tick(self, grant: Grant) -> Receipt:
        """Consume permission durably before submit; all retries do lookup only."""
        with self._lock():
            journal = self._load()
            if previous := journal.consumed.get(grant.request):
                if previous.plan.grant != grant:
                    raise ValueError("Coordinator grant ID conflicts")
                return self._reconcile(journal, previous)
            if journal.active:
                raise ValueError("Coordinator slot is active or uncertain")
            if grant.target.task.project_id in journal.paused:
                raise ValueError("Coordinator project is paused")
            self.admission(grant.target.task).validate(grant)
            now = _uint(self.now())
            if now >= grant.expires_at:
                raise ValueError("Coordinator grant expired")
            plan = Plan(
                grant, RunRef(grant.target.task, uuid4()), now, _uint(now + grant.max_seconds, 1)
            )
            receipt = Receipt(plan)
            journal.consumed[grant.request] = receipt
            self._save(journal)
            dispatch_at = _uint(self.now())
            if not plan.claimed_at <= dispatch_at < min(grant.expires_at, plan.deadline):
                # This live lock owner knows no transport call has taken place.
                receipt.state = "not_dispatched"
                self._save(journal)
                return receipt
            try:
                observation = self.transport.submit_once(plan)
            except Exception:
                observation = None
            self._observe(journal, receipt, observation)
            return receipt

    def _observe(
        self,
        journal: _Journal,
        receipt: Receipt,
        observation: Observation | None,
    ) -> None:
        plan = receipt.plan
        if (
            not isinstance(observation, Observation)
            or observation.request != plan.grant.request
            or observation.run != plan.run
            or not isinstance(observation.state, str)
            or observation.state not in (_TRANSPORT_TERMINAL | {"running"})
        ):
            receipt.state = "unknown"
        else:
            receipt.state = observation.state
        self._save(journal)

    def _request_stop(self, journal: _Journal, receipt: Receipt) -> None:
        if receipt.state in _TERMINAL or receipt.stop_status == "delivered":
            return
        if receipt.stop_status == "none":
            receipt.stop_status = "requested"
            self._save(journal)
        try:
            if self.transport.request_stop(receipt.plan) is False:
                return
        except Exception:
            # Unknown stop acknowledgement is not proof of process cleanup.
            return
        receipt.stop_status = "delivered"
        self._save(journal)

    def _reconcile(self, journal: _Journal, receipt: Receipt) -> Receipt:
        if receipt.state not in _TERMINAL:
            try:
                observation = self.transport.lookup(receipt.plan)
            except Exception:
                observation = None
            self._observe(journal, receipt, observation)
            if receipt.stop_status == "requested" or _uint(self.now()) >= receipt.plan.deadline:
                self._request_stop(journal, receipt)
        return receipt

    def reconcile(self, request: UUID) -> Receipt:
        with self._lock():
            journal = self._load()
            if request not in journal.consumed:
                raise ValueError("Unknown coordinator request")
            return self._reconcile(journal, journal.consumed[request])

    def stop(self, run: RunRef) -> None:
        with self._lock():
            journal = self._load()
            receipt = journal.active
            if receipt is None or receipt.plan.run != run:
                raise ValueError("No matching active coordinator run")
            self._request_stop(journal, receipt)
