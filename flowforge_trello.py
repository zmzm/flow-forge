"""Read-only Trello intake plans and recoverable local queue updates."""

from __future__ import annotations

import hashlib
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any

import flowforge_storage as storage
from flowforge_config import RuntimeContext
from flowforge_pool_migration import TaskPolicy, read_task_policy
from flowforge_runner_config import decode_task_platform_policy, encode_task_platform_policy
from flowforge_trello_client import RemoteAction, RemoteCard, RemoteError, TrelloClient
from flowforge_trello_state import (
    Outcome,
    State,
    SyncError,
    SyncReport,
    digest,
    owner_path,
    read_record,
    registry_path,
    write_record,
)

PullPlan = SyncReport


@dataclass(frozen=True)
class Observation:
    card: RemoteCard
    source_action: str | None
    list_action: str | None

    @property
    def source(self) -> dict[str, Any]:
        card = self.card
        return {
            "title": card.title,
            "description": card.description,
            "url": card.url,
            "labels": card.labels,
            "due": card.due,
        }

    @property
    def remote(self) -> dict[str, Any]:
        card = self.card
        return {
            "board_id": card.board_id,
            "list_id": card.list_id,
            "closed": card.closed,
            "list_action": self.list_action,
        }

    @property
    def source_revision(self) -> str:
        return digest([self.source, self.source_action])

    @property
    def token(self) -> str:
        return digest([self.source_revision, self.remote])


def _source_action(action: RemoteAction) -> bool:
    old = action.data.get("old")
    return action.kind in {"createCard", "copyCard", "addLabelToCard", "removeLabelFromCard"} or (
        action.kind == "updateCard"
        and isinstance(old, dict)
        and bool(old.keys() & {"name", "desc", "idLabels", "due"})
    )


def is_list_action(action: RemoteAction) -> bool:
    old = action.data.get("old")
    return action.kind in {"createCard", "copyCard", "moveCardToBoard", "moveCardFromBoard"} or (
        action.kind == "updateCard"
        and isinstance(old, dict)
        and bool(old.keys() & {"idList", "idBoard", "closed"})
    )


def observe(client: TrelloClient, card: RemoteCard) -> Observation:
    source_action = list_action = None
    for action in client.actions(card.id):
        if source_action is None and _source_action(action):
            source_action = action.id
        if list_action is None and is_list_action(action):
            list_action = action.id
        if source_action and list_action:
            break
    return Observation(card, source_action, list_action)


def validate_board(state: State, client: TrelloClient) -> None:
    if client.board_workspace(state.mapping.board_id) != state.mapping.workspace_id:
        raise SyncError("conflict", "Trello board does not belong to the configured workspace")


def _remote_cards(state: State, client: TrelloClient) -> dict[str, Observation | str]:
    validate_board(state, client)
    mapping = state.mapping
    if client.list_board(mapping.ready_list_id) != mapping.board_id:
        raise SyncError("conflict", "Trello Ready list does not belong to the configured board")
    candidates = state.card_ids() | {
        card.id
        for card in client.cards(mapping.board_id)
        if card.board_id == mapping.board_id
        and card.list_id == mapping.ready_list_id
        and not card.closed
    }
    observations: dict[str, Observation | str] = {}
    for card_id in sorted(candidates):
        try:
            card = client.card(card_id)
            if card.board_id != mapping.board_id:
                observations[card_id] = "board_transfer"
            elif card.closed:
                observations[card_id] = "archived"
            else:
                observations[card_id] = observe(client, card)
        except RemoteError as error:
            observations[card_id] = error.code
    return observations


def read_rows(context: RuntimeContext) -> list[dict[str, Any]]:
    rows = storage.read_tasks_jsonl(context.tasks_file)
    storage.validate_queue(rows)
    return rows


@dataclass(frozen=True)
class _Candidate:
    outcome: Outcome
    observation: Observation | str
    generation: int
    row_digest: str
    ledger: dict[str, Any]
    owner: dict[str, Any] | None

    def fingerprint(self) -> list[Any]:
        token = (
            self.observation.token
            if isinstance(self.observation, Observation)
            else self.observation
        )
        return [
            asdict(self.outcome),
            token,
            self.generation,
            self.row_digest,
            self.ledger,
            self.owner,
        ]


def source_path(state: State, card_id: str, generation: int) -> Path:
    return state.root / "inputs" / card_id / str(generation) / "task.md"


def _file_hash(path: Path) -> str | None:
    if not path.is_file() or path.is_symlink():
        return None
    return hashlib.sha256(path.read_bytes()).hexdigest()


def source_intact(state: State, card_id: str, receipt: dict[str, Any], row: dict[str, Any]) -> bool:
    path = source_path(state, card_id, receipt["generation"])
    return (
        row.get("task_file") == str(path)
        and row.get("title") == receipt["title"]
        and row.get("source_hash") == receipt["file_hash"]
        and _file_hash(path) == receipt["file_hash"]
    )


def _candidate(
    context: RuntimeContext,
    state: State,
    card_id: str,
    observation: Observation | str,
    rows: dict[str, dict[str, Any]],
) -> _Candidate:
    binding = state.binding(card_id)
    row = rows.get(binding.task.local_id)
    ledger = state.read_card(card_id)
    owner = read_record(owner_path(card_id))
    row_digest = digest(row)
    token = observation.token if isinstance(observation, Observation) else digest(observation)
    old = ledger.get("observation", {})
    generation = old.get("generation", 0) + (old.get("token") != token)

    revisions = {
        "row": row_digest,
        "observation_generation": generation,
        "remote": token,
        "policy_revision": None,
    }

    def result(disposition: str, detail: str = "") -> _Candidate:
        outcome = Outcome(card_id, disposition, binding.task.to_json(), detail, revisions=revisions)
        return _Candidate(outcome, observation, generation, row_digest, ledger, owner)

    if owner is not None and owner != binding.to_json():
        return result("conflict", "card_owned_by_another_binding")
    if row is not None and (
        row.get("trello_binding") != state.mapping.binding_id
        or row.get("platform_task_ref") != binding.task.to_json()
    ):
        return result("conflict", "local_id_collision")
    pending = ledger.get("pending")
    receipt = ledger.get("receipt")
    if pending:
        if row_digest == pending["target"]:
            if row is not None and source_intact(state, card_id, pending["receipt"], row):
                return result("recover")
            return result("conflict", "prepared_snapshot_mismatch")
        if row_digest != pending["previous"]:
            return result("conflict", "prepared_queue_mismatch")
    if isinstance(observation, str):
        disposition = "conflict" if observation in {"archived", "board_transfer"} else observation
        return result(disposition, observation)
    if row is None:
        if receipt is not None:
            return result("conflict", "bound_task_missing")
        if observation.card.list_id != state.mapping.ready_list_id:
            return result("skipped", "not_ready")
        return result("import")
    if receipt is None or owner is None:
        return result("conflict", "binding_receipt_missing")
    policy = read_task_policy(context, row)
    revisions["policy_revision"] = policy.revision
    if (
        not source_intact(state, card_id, receipt, row)
        or policy.source_hash != receipt["file_hash"]
    ):
        return result("conflict", "local_source_changed")
    allowed_list = ledger.get("ack_list", receipt["remote"])
    if observation.remote != allowed_list:
        return result("conflict", "unacknowledged_remote_move")
    if digest(observation.source) == receipt["source_digest"]:
        return result("unchanged")
    if row.get("platform_source_override") or decode_task_platform_policy(row).overrides:
        return result("conflict", "local_override")
    if row.get("status") == "running":
        return result("deferred", "task_running")
    return result("update")


def _plan(
    context: RuntimeContext,
    state: State,
    remote: dict[str, Observation | str],
    rows: list[dict[str, Any]],
) -> tuple[PullPlan, tuple[_Candidate, ...]]:
    by_id = {row["id"]: row for row in rows}
    candidates = tuple(
        _candidate(context, state, card_id, observation, by_id)
        for card_id, observation in remote.items()
    )
    fingerprint = digest(
        [
            "pull",
            state.mapping.scope(state.identity),
            asdict(state.mapping),
            [entry.fingerprint() for entry in candidates],
        ]
    )
    return PullPlan(fingerprint, tuple(entry.outcome for entry in candidates)), candidates


def preview_pull(
    context: RuntimeContext, client: TrelloClient, *, source: str | None = None
) -> PullPlan:
    state = State.open(context, source)
    remote = _remote_cards(state, client)
    return _plan(context, state, remote, read_rows(context))[0]


def _write_snapshot(path: Path, text: str, expected_hash: str) -> None:
    if path.exists() or path.is_symlink():
        if _file_hash(path) != expected_hash:
            raise SyncError("conflict", "Immutable Trello input snapshot differs")
        return
    storage.atomic_text(path, text)


def _finish_import(state: State, card_id: str, ledger: dict[str, Any]) -> None:
    ledger["receipt"] = ledger.pop("pending")["receipt"]
    state.write_card(card_id, ledger)


def _record_observation(entry: _Candidate, ledger: dict[str, Any]) -> None:
    observation = entry.observation
    token = observation.token if isinstance(observation, Observation) else digest(observation)
    record: dict[str, Any] = {"generation": entry.generation, "token": token}
    if isinstance(observation, Observation):
        record.update(
            source_digest=digest(observation.source),
            remote=observation.remote,
            source_action=observation.source_action,
        )
    ledger["observation"] = record


def _snapshot_text(observation: Observation) -> str:
    card = observation.card
    return f"# {card.title}\n\nTrello card: {card.url}\n\n{card.description}\n"


def _apply_candidate(
    context: RuntimeContext,
    state: State,
    entry: _Candidate,
    rows: list[dict[str, Any]],
    *,
    busy: bool,
) -> Outcome:
    outcome = entry.outcome
    card_id = outcome.card_id
    ledger = dict(entry.ledger)
    if outcome.disposition == "recover":
        if busy:
            return replace(outcome, disposition="deferred", detail="execution_busy")
        _finish_import(state, card_id, ledger)
        return replace(outcome, disposition="recovered")
    if outcome.disposition not in {"import", "update"}:
        if ledger and entry.owner == state.binding(card_id).to_json():
            _record_observation(entry, ledger)
            if ledger != entry.ledger:
                state.write_card(card_id, ledger)
        return outcome
    if busy:
        if ledger:
            _record_observation(entry, ledger)
            if ledger != entry.ledger:
                state.write_card(card_id, ledger)
        return replace(outcome, disposition="deferred", detail="execution_busy")

    observation = entry.observation
    assert isinstance(observation, Observation)
    binding = state.binding(card_id)
    previous = next((row for row in rows if row["id"] == binding.task.local_id), None)
    row = dict(previous or {"id": binding.task.local_id, "status": "todo"})
    text = _snapshot_text(observation)
    file_hash = hashlib.sha256(text.encode()).hexdigest()
    path = source_path(state, card_id, entry.generation)
    policy = TaskPolicy(source_hash=file_hash, actor="trello", reason="intake")
    if previous is not None:
        current = read_task_policy(context, previous)
        policy = replace(
            current,
            revision=current.revision + 1,
            source_hash=file_hash,
            actor="trello",
            reason="source_changed",
        )
        row.update(source_changed=True, observed_source_hash=file_hash)
    row.update(
        title=observation.card.title,
        task_file=str(path),
        source_hash=file_hash,
        platform_schema_version=1,
        platform_task_ref=binding.task.to_json(),
        trello_binding=state.mapping.binding_id,
        platform_policy=encode_task_platform_policy(
            decode_task_platform_policy(row).overrides, policy.to_json()
        ),
    )
    receipt = {
        "generation": entry.generation,
        "source_digest": digest(observation.source),
        "file_hash": file_hash,
        "title": observation.card.title,
        "remote": observation.remote,
    }
    _record_observation(entry, ledger)
    ledger["pending"] = {"previous": entry.row_digest, "target": digest(row), "receipt": receipt}
    if entry.owner is None:
        write_record(owner_path(card_id), binding.to_json())
    state.write_card(card_id, ledger)
    _write_snapshot(path, text, file_hash)
    if previous is None:
        rows.append(row)
    else:
        rows[rows.index(previous)] = row
    storage.write_tasks_jsonl(context.tasks_file, rows)
    _finish_import(state, card_id, ledger)
    return replace(outcome, disposition="imported" if previous is None else "updated")


@contextmanager
def _local_transaction(context: RuntimeContext) -> Iterator[bool]:
    locks = storage.acquire_execution(context)
    try:
        with storage.file_transaction(registry_path()):
            transaction = storage.file_transaction(context.tasks_file) if locks else nullcontext()
            with transaction:
                yield locks is None
    finally:
        if locks is not None:
            locks.close()


def apply_pull(
    context: RuntimeContext, client: TrelloClient, expected_plan: str, *, source: str | None = None
) -> SyncReport:
    state = State.open(context, source)
    remote = _remote_cards(state, client)
    with _local_transaction(context) as busy:
        if state != State.open(context, source):
            raise SyncError("conflict", "Trello mapping changed since preview")
        storage.require_queue_writable(context.tasks_file)
        rows = read_rows(context)
        plan, entries = _plan(context, state, remote, rows)
        if plan.digest != expected_plan:
            raise SyncError("conflict", "Pull preview is stale")
        if not busy and read_record(state.root / "binding.json") is None:
            write_record(state.root / "binding.json", state.mapping.scope(state.identity))
        outcomes = tuple(
            _apply_candidate(context, state, entry, rows, busy=busy) for entry in entries
        )
    return SyncReport(plan.digest, outcomes)
