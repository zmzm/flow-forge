"""Plan and reconcile explicitly authorized status and result delivery."""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import urlsplit

import flowforge_storage as storage
from flowforge_acceptance import LocalDecision, accepted_decision
from flowforge_attempts import platform_run_ref
from flowforge_config import RuntimeContext
from flowforge_pool import (
    PoolProjectSnapshot,
    PoolSnapshot,
    ProductionAcceptanceSource,
    project_pool,
)
from flowforge_pool_migration import read_task_policy
from flowforge_pool_models import RunRef, TaskRef
from flowforge_trello import (
    Observation,
    is_list_action,
    observe,
    read_rows,
    source_intact,
    validate_board,
)
from flowforge_trello_client import RemoteAction, RemoteError, TrelloClient, trello_id
from flowforge_trello_state import (
    Outcome,
    State,
    SyncError,
    SyncReport,
    digest,
    is_digest,
    owner_path,
    read_record,
    registry_path,
    write_record,
)

_HEX_DIGEST = re.compile(r"[0-9a-f]{64}")


@dataclass(frozen=True)
class VerifiedResult:
    """Evidence from a trusted source that has verified the link targets."""

    run: RunRef
    task_revision: int
    current_result: str
    reviewed_result: str
    accepted_result: str
    review_url: str
    acceptance_url: str

    def valid_for(self, task: TaskRef, revision: int, row: dict[str, Any]) -> bool:
        return (
            self.run.task == task
            and self.task_revision == revision
            and _HEX_DIGEST.fullmatch(self.current_result) is not None
            and self.current_result == self.reviewed_result == self.accepted_result
            and all(_safe_link(url) for url in (self.review_url, self.acceptance_url))
            and row.get("status") == "done"
            and not row.get("source_changed")
            and _current_successful_run(task, row) == self.run
        )


def _current_successful_run(task: TaskRef, row: dict[str, Any]) -> RunRef | None:
    for entry in reversed(row.get("history", [])):
        if not isinstance(entry, dict) or entry.get("phase") != "terminal":
            continue
        if entry.get("outcome") != "succeeded":
            return None
        try:
            return platform_run_ref(entry, task)
        except ValueError:
            return None
    return None


def _safe_link(value: str) -> bool:
    if (
        len(value) > 1024
        or not value.isascii()
        or not re.fullmatch(r"https://[A-Za-z0-9./_~%-]+", value)
    ):
        return False
    parsed = urlsplit(value)
    return bool(parsed.hostname and "." in parsed.hostname and "%" not in parsed.netloc)


@dataclass(frozen=True)
class ExportEvidence:
    status: str
    result: VerifiedResult | None = None
    local_decision: LocalDecision | None = None


class ExportEvidenceSource(Protocol):
    def read(self, context: RuntimeContext, task: TaskRef) -> ExportEvidence: ...


class NativeExportEvidence:
    def read(self, context: RuntimeContext, task: TaskRef) -> ExportEvidence:
        state = State.open(context)
        snapshot = PoolProjectSnapshot(
            context.project_id, state.identity, tuple(read_rows(context))
        )
        result = project_pool(PoolSnapshot((snapshot,)), ProductionAcceptanceSource())
        return ExportEvidence(
            next((item.state for item in result.tasks if item.task == task), "pending"),
            local_decision=accepted_decision(context, task),
        )


@dataclass(frozen=True)
class ExportIntent:
    intent_id: str
    card_id: str
    operation: str
    desired: str
    binding_revision: int
    mapping_revision: str
    source_token: str
    source_revision: str
    local_revision: str
    expected_remote: dict[str, Any]
    evidence_refs: dict[str, Any] | None

    def record(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class PushPlan(SyncReport):
    operations: tuple[ExportIntent, ...] = ()


@dataclass(frozen=True)
class _Local:
    task: TaskRef
    row: dict[str, Any]
    revision: int
    generation: int
    source_digest: str
    ack_remote: dict[str, Any]
    evidence: ExportEvidence
    approved: VerifiedResult | None

    @property
    def fingerprint(self) -> str:
        result = self.evidence.result
        result_data = None if result is None else {**asdict(result), "run": result.run.to_json()}
        parts = [self.row, self.evidence.status, result_data]
        if self.evidence.local_decision is not None:
            parts.append(asdict(self.evidence.local_decision))
        return digest(parts)


def _local(
    context: RuntimeContext,
    state: State,
    card_id: str,
    evidence: ExportEvidenceSource,
) -> _Local | None:
    binding = state.binding(card_id)
    ledger = state.read_card(card_id)
    receipt = ledger.get("receipt")
    row = next((item for item in read_rows(context) if item["id"] == binding.task.local_id), None)
    if (
        receipt is None
        or ledger.get("pending")
        or row is None
        or row.get("trello_binding") != state.mapping.binding_id
        or row.get("platform_task_ref") != binding.task.to_json()
        or read_record(owner_path(card_id)) != binding.to_json()
        or not source_intact(state, card_id, receipt, row)
    ):
        return None
    policy = read_task_policy(context, row)
    if policy.source_hash != receipt["file_hash"]:
        return None
    projected = evidence.read(context, binding.task)
    approved = projected.result
    if approved and not approved.valid_for(binding.task, policy.revision, row):
        approved = None
    return _Local(
        binding.task,
        row,
        policy.revision,
        receipt["generation"],
        receipt["source_digest"],
        ledger.get("ack_list", receipt["remote"]),
        projected,
        approved,
    )


def _intent_path(state: State, operation: ExportIntent) -> Path:
    return state.root / "exports" / operation.card_id / (operation.intent_id + ".json")


def _intents(state: State, card_id: str) -> dict[str, tuple[ExportIntent, dict[str, Any]]]:
    entries = {}
    for path in sorted((state.root / "exports" / trello_id(card_id)).glob("*.json")):
        record = read_record(path)
        if record is None:
            continue
        try:
            intent = ExportIntent(**record["intent"])
            if (
                intent.card_id != card_id
                or intent.intent_id != path.stem
                or not is_digest(intent.intent_id)
                or not is_digest(intent.mapping_revision)
                or not is_digest(intent.source_token)
                or not is_digest(intent.source_revision)
                or not is_digest(intent.local_revision)
                or type(intent.binding_revision) is not int
                or intent.binding_revision < 1
                or not isinstance(intent.desired, str)
                or not isinstance(intent.expected_remote, dict)
                or intent.operation not in {"move", "comment"}
                or record["scope"] != state.binding(card_id).to_json()
                or record["delivery_state"]
                not in {"prepared", "in_flight", "acknowledged", "conflict", "retired", "rejected"}
            ):
                raise ValueError
        except (KeyError, TypeError, ValueError):
            raise SyncError("invalid_state", "Invalid Trello export intent") from None
        entries[intent.intent_id] = (intent, record)
    return entries


def _remote(state: State, client: TrelloClient, card_id: str) -> Observation:
    card = client.card(card_id)
    if card.board_id != state.mapping.board_id or card.closed:
        raise SyncError("conflict", "Card is archived or belongs to a different Trello board")
    return observe(client, card)


def _operation(
    state: State,
    card_id: str,
    local: _Local,
    current: Observation,
    kind: str,
    desired: str,
) -> ExportIntent:
    accepted = local.approved if kind == "comment" or local.evidence.status == "done" else None
    evidence_refs = (
        None
        if accepted is None
        else {
            "run_ref": accepted.run.to_json(),
            "task_revision": accepted.task_revision,
            "result": accepted.current_result,
            "review_url": accepted.review_url,
            "acceptance_url": accepted.acceptance_url,
        }
    )
    idempotency = digest(
        [
            kind,
            state.binding(card_id).to_json(),
            local.generation,
            desired,
            evidence_refs,
            current.remote if kind == "move" else None,
            local.fingerprint if kind == "move" else None,
        ]
    )
    return ExportIntent(
        idempotency,
        card_id,
        kind,
        desired,
        local.generation,
        digest(asdict(state.mapping)),
        current.token,
        current.source_revision,
        local.fingerprint,
        current.remote,
        evidence_refs,
    )


def _new_operations(
    state: State,
    current: Observation,
    local: _Local,
) -> tuple[list[Outcome], list[ExportIntent]]:
    card_id = current.card.id
    ref = local.task.to_json()
    operations = []
    outcomes = []
    if current.remote != local.ack_remote or digest(current.source) != local.source_digest:
        return [
            Outcome(card_id, "conflict", ref, "remote_changes_require_pull_or_reconciliation")
        ], []
    status = local.evidence.status
    finished = local.row.get("status") == "done"
    if local.approved is None and (
        status == "done"
        or (finished or local.evidence.local_decision is not None)
        and (state.mapping.publish_results or "done" in state.mapping.status_lists)
    ):
        detail = "local_pilot_acceptance_not_publishable" if local.evidence.local_decision else ""
        outcomes.append(Outcome(card_id, "acceptance_unavailable", ref, detail))
    if status == "done" and local.approved is None:
        status = "review"
    target = state.mapping.status_lists.get(status)
    if target and target != current.card.list_id:
        operations.append(_operation(state, card_id, local, current, "move", target))
    if state.mapping.publish_results and local.approved is not None:
        operations.append(
            _operation(
                state,
                card_id,
                local,
                current,
                "comment",
                f"FlowForge accepted result\n\nReview: {local.approved.review_url}\n"
                f"Acceptance: {local.approved.acceptance_url}",
            )
        )
    return outcomes, operations


def preview_push(
    context: RuntimeContext,
    client: TrelloClient,
    evidence: ExportEvidenceSource,
) -> PushPlan:
    state = State.open(context)
    validate_board(state, client)
    outcomes = []
    operations = []
    fingerprints = []
    for card_id in sorted(state.card_ids()):
        ref = state.binding(card_id).task.to_json()
        intents = _intents(state, card_id)
        outstanding = {
            intent.operation: (intent, record)
            for intent, record in intents.values()
            if record["delivery_state"] in {"prepared", "in_flight", "conflict"}
        }
        local = _local(context, state, card_id, evidence)
        try:
            current = _remote(state, client, card_id)
        except (RemoteError, SyncError) as error:
            outcomes.append(Outcome(card_id, error.code, ref, str(error)))
            continue
        fingerprints.append(
            [
                card_id,
                current.token,
                local.fingerprint if local else None,
                [record for _, record in intents.values()],
            ]
        )
        if local is None:
            outcomes.append(Outcome(card_id, "conflict", ref, "unverified_local_binding"))
        else:
            proposed_outcomes, proposed = _new_operations(state, current, local)
            if "move" not in outstanding:
                outcomes.extend(proposed_outcomes)
            for operation in proposed:
                if operation.operation in outstanding:
                    continue
                prior = intents.get(operation.intent_id)
                if prior is not None and prior[1]["delivery_state"] == "acknowledged":
                    outcomes.append(
                        Outcome(card_id, "unchanged", ref, operation=operation.operation)
                    )
                else:
                    operations.append(operation)
                    outcomes.append(Outcome(card_id, "planned", ref, operation=operation.operation))
            if not outstanding and not proposed_outcomes and not proposed:
                outcomes.append(Outcome(card_id, "unchanged", ref))
        for intent, record in outstanding.values():
            if record["delivery_state"] == "conflict":
                outcomes.append(
                    Outcome(card_id, "conflict", ref, "delivery_conflict", intent.operation)
                )
            else:
                operations.append(intent)
                outcomes.append(
                    Outcome(card_id, "needs_reconciliation", ref, operation=intent.operation)
                )
    fingerprint = digest(
        [
            "push",
            asdict(state.mapping),
            state.mapping.scope(state.identity),
            fingerprints,
            [asdict(outcome) for outcome in outcomes],
            [item.record() for item in operations],
        ]
    )
    return PushPlan(fingerprint, tuple(outcomes), tuple(operations))


def _persist(
    state: State,
    operation: ExportIntent,
    record: dict[str, Any],
    status: str,
    **fields: Any,
) -> dict[str, Any]:
    updated = {**record, **fields, "delivery_state": status}
    write_record(_intent_path(state, operation), updated)
    return updated


def _read_intent(state: State, operation: ExportIntent) -> dict[str, Any] | None:
    entry = _intents(state, operation.card_id).get(operation.intent_id)
    return entry[1] if entry else None


def _finish(
    state: State,
    operation: ExportIntent,
    status: str,
    *,
    remote: dict[str, Any] | None = None,
    action_id: str | None = None,
) -> str:
    with storage.file_transaction(registry_path()):
        record = _read_intent(state, operation)
        if record is None:
            raise SyncError("invalid_state", "Trello export claim is missing")
        if record["delivery_state"] != "in_flight":
            return str(record["delivery_state"])
        if status == "acknowledged" and remote is not None:
            ledger = state.read_card(operation.card_id)
            if ledger.get("ack_list", ledger.get("receipt", {}).get("remote")) not in (
                operation.expected_remote,
                remote,
            ):
                status = "conflict"
            else:
                state.write_card(operation.card_id, {**ledger, "ack_list": remote})
        _persist(state, operation, record, status, action_id=action_id)
        return status


def _marker(operation: ExportIntent) -> str:
    return f"[FlowForge delivery {operation.intent_id}]"


def _move_lineage(
    client: TrelloClient,
    operation: ExportIntent,
    current: Observation,
    writer: str,
) -> str:
    expected_action = operation.expected_remote["list_action"]
    if current.list_action == expected_action:
        return "needs_reconciliation"
    actions = (action for action in client.actions(operation.card_id) if is_list_action(action))
    latest = next(actions, None)
    if latest is None or latest.id != current.list_action:
        return "needs_reconciliation"
    previous = next(actions, None)
    previous_id = previous.id if previous else None
    if (
        latest.kind != "updateCard"
        or latest.writer != writer
        or _move_before(latest) != operation.expected_remote["list_id"]
        or previous_id != expected_action
    ):
        return "conflict"
    return "acknowledged"


def _move_before(action: RemoteAction) -> str | None:
    before = action.data.get("listBefore")
    old = action.data.get("old")
    if isinstance(before, dict) and isinstance(before.get("id"), str):
        return before["id"]
    if isinstance(old, dict) and isinstance(old.get("idList"), str):
        return old["idList"]
    return None


def _reconcile(
    state: State,
    client: TrelloClient,
    operation: ExportIntent,
    record: dict[str, Any],
    action_id: str | None = None,
) -> str:
    try:
        current = _remote(state, client, operation.card_id)
        if operation.operation == "move":
            if current.card.list_id == operation.desired:
                status = _move_lineage(client, operation, current, record["writer"])
                if status == "acknowledged":
                    return _finish(
                        state,
                        operation,
                        status,
                        remote=current.remote,
                        action_id=current.list_action,
                    )
                if status == "conflict":
                    return _finish(state, operation, status)
                return status
            if current.remote != operation.expected_remote:
                return _finish(state, operation, "conflict")
        else:
            matches = [
                action
                for action in client.actions(operation.card_id)
                if action.kind == "commentCard"
                and (
                    action.id == (action_id or record.get("action_id"))
                    or action.writer == record.get("writer")
                )
                and action.data.get("text") == f"{operation.desired}\n\n{_marker(operation)}"
            ]
            if len(matches) == 1:
                return _finish(state, operation, "acknowledged", action_id=matches[0].id)
            if len(matches) > 1:
                return _finish(state, operation, "conflict")
    except RemoteError:
        pass
    except SyncError as error:
        if error.code == "conflict":
            return _finish(state, operation, "conflict")
        raise
    return "needs_reconciliation"


def _fresh(
    local: _Local | None,
    operation: ExportIntent,
    current: Observation,
    *,
    own_move: bool,
) -> bool:
    if local is None or local.fingerprint != operation.local_revision:
        return False
    if current.remote != local.ack_remote or digest(current.source) != local.source_digest:
        return False
    return current.token == operation.source_token or (
        own_move
        and operation.operation == "comment"
        and current.source_revision == operation.source_revision
    )


def _deliver(
    context: RuntimeContext,
    state: State,
    client: TrelloClient,
    evidence: ExportEvidenceSource,
    operation: ExportIntent,
    *,
    own_move: bool,
) -> str:
    card_id = operation.card_id
    with storage.file_transaction(registry_path()):
        record = _read_intent(state, operation)
    if record and record["delivery_state"] == "in_flight":
        return _reconcile(state, client, operation, record)
    if record and record["delivery_state"] in {"acknowledged", "conflict"}:
        return str(record["delivery_state"])

    fresh_observation = _remote(state, client, card_id)
    writer = client.writer()
    with storage.file_transaction(registry_path()):
        if State.open(context) != state:
            return "conflict"
        record = _read_intent(state, operation)
        if record and record["delivery_state"] in {"in_flight", "acknowledged", "conflict"}:
            return (
                "needs_reconciliation"
                if record["delivery_state"] == "in_flight"
                else str(record["delivery_state"])
            )
        competing = any(
            existing.intent_id != operation.intent_id
            and existing.operation == operation.operation
            and status["delivery_state"] in {"prepared", "in_flight", "conflict"}
            for existing, status in _intents(state, card_id).values()
        )
        if competing:
            return "needs_reconciliation"
        local = _local(context, state, card_id, evidence)
        authorized = operation.mapping_revision == digest(asdict(state.mapping)) and (
            operation.desired in state.mapping.status_lists.values()
            if operation.operation == "move"
            else state.mapping.publish_results
        )
        if not authorized or not _fresh(local, operation, fresh_observation, own_move=own_move):
            if record:
                _persist(state, operation, record, "retired")
            return "conflict"
        if record is None or record["delivery_state"] != "prepared":
            record = _persist(
                state,
                operation,
                {"scope": state.binding(card_id).to_json(), "intent": operation.record()},
                "prepared",
            )
        record = _persist(state, operation, record, "in_flight", writer=writer)

    try:
        target_mismatch = (
            operation.operation == "move"
            and client.list_board(operation.desired) != state.mapping.board_id
        )
        current = _remote(state, client, card_id)
        if (
            target_mismatch
            or State.open(context) != state
            or current.token != fresh_observation.token
            or not _fresh(
                _local(context, state, card_id, evidence), operation, current, own_move=own_move
            )
        ):
            return _finish(state, operation, "retired")
    except RemoteError as error:
        _finish(state, operation, "retired")
        return error.code
    except SyncError as error:
        _finish(state, operation, "retired")
        if error.code == "invalid_state":
            raise
        return error.code

    action_id = None
    try:
        if operation.operation == "move":
            client.move(card_id, operation.desired)
        else:
            action_id = client.comment(card_id, f"{operation.desired}\n\n{_marker(operation)}")
    except RemoteError as error:
        if not error.ambiguous:
            _finish(state, operation, "rejected")
            return error.code
    if action_id is not None:
        with storage.file_transaction(registry_path()):
            latest = _read_intent(state, operation)
            if latest is not None and latest["delivery_state"] == "in_flight":
                record = _persist(state, operation, latest, "in_flight", action_id=action_id)
    return _reconcile(state, client, operation, record, action_id)


def apply_push(
    context: RuntimeContext,
    client: TrelloClient,
    evidence: ExportEvidenceSource,
    expected_plan: str,
) -> SyncReport:
    state = State.open(context)
    plan = preview_push(context, client, evidence)
    if plan.digest != expected_plan or State.open(context) != state:
        raise SyncError("conflict", "Push preview is stale")
    outcomes = [
        item
        for item in plan.outcomes
        if item.disposition not in {"planned", "needs_reconciliation"}
    ]
    moved: set[str] = set()
    for operation in plan.operations:
        try:
            status = _deliver(
                context, state, client, evidence, operation, own_move=operation.card_id in moved
            )
        except (RemoteError, SyncError) as error:
            if error.code == "invalid_state":
                raise
            status = error.code
        if status == "acknowledged" and operation.operation == "move":
            moved.add(operation.card_id)
        if status in {"retired", "rejected"}:
            status = "conflict"
        outcomes.append(
            Outcome(
                operation.card_id,
                status,
                state.binding(operation.card_id).task.to_json(),
                operation=operation.operation,
            )
        )
    return SyncReport(plan.digest, tuple(outcomes))


def integration_status(state: State) -> dict[str, Any]:
    cards = []
    for card_id in sorted(state.card_ids()):
        ledger = state.read_card(card_id)
        receipts = [
            {
                "intent_id": intent.intent_id,
                "operation": intent.operation,
                "state": record["delivery_state"],
                "action_id": record.get("action_id"),
            }
            for intent, record in _intents(state, card_id).values()
        ]
        cards.append(
            {
                "card_id": card_id,
                "task_ref": state.binding(card_id).task.to_json(),
                "observed_generation": ledger.get("observation", {}).get("generation"),
                "imported_generation": ledger.get("receipt", {}).get("generation"),
                "import_pending": "pending" in ledger,
                "delivery": receipts,
            }
        )
    return {
        "mapping": asdict(state.mapping),
        "confirmed": read_record(state.root / "binding.json") is not None,
        "cards": cards,
    }
