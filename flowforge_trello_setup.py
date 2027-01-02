"""Local Trello source enrollment; discovery never writes to Trello."""

from __future__ import annotations

import re
import sys
import uuid
from dataclasses import asdict
from pathlib import Path
from typing import Any

import flowforge_pool_migration as migration
from flowforge_config import RuntimeContext, _registration_lock, list_projects, resolve_context
from flowforge_pool_identity import read_valid_identity
from flowforge_storage import atomic_json, file_transaction
from flowforge_trello_client import BoardInfo, TrelloClient
from flowforge_trello_state import (
    SyncError,
    TrelloMapping,
    all_sources,
    mapping_directory,
    registry_path,
    scoped_identity,
    source_alias,
)


def project_context(project: str | None) -> RuntimeContext:
    if project is not None:
        return resolve_context(project)
    cwd = Path.cwd().resolve()
    candidates = []
    for registration in list_projects():
        ctx = resolve_context(registration["id"])
        if cwd.is_relative_to(ctx.workspace.resolve()):
            candidates.append(ctx)
    if len(candidates) != 1:
        raise SyncError(
            "project_required", "Use --project NAME outside a unique registered workspace"
        )
    return candidates[0]


def choose_list(board: BoardInfo, value: str | None, *, interactive: bool) -> str:
    if not board.lists:
        raise SyncError("list_missing", "The board has no open lists")
    choices = "\n".join(f"{i}. {label} ({key})" for i, (key, label) in enumerate(board.lists, 1))
    if value is not None:
        matches = [key for key, label in board.lists if value in (key, label)]
        if len(matches) == 1:
            return matches[0]
        raise SyncError(
            "invalid_list", f"List missing or ambiguous; use --list LIST_ID. Open lists:\n{choices}"
        )
    if not interactive:
        raise SyncError("list_required", f"Specify --list NAME_OR_ID. Open lists:\n{choices}")
    print(
        f"Choose the intake list on {board.name}:\n{choices}\nList number: ",
        file=sys.stderr,
        end="",
        flush=True,
    )
    number = sys.stdin.readline().strip()
    if not re.fullmatch(r"[0-9]{1,6}", number) or not 1 <= int(number) <= len(board.lists):
        raise SyncError("invalid_list", "No valid list selected; nothing was added")
    return board.lists[int(number) - 1][0]


def add_source(
    context: RuntimeContext,
    client: TrelloClient,
    locator: str,
    alias: str | None,
    ready: str | None,
    *,
    interactive: bool,
    project: str | None = None,
) -> dict[str, Any]:
    if alias is not None:
        source_alias(alias)
    board = client.discover_board(locator)
    ready_id = choose_list(board, ready, interactive=interactive)
    if client.list_board(ready_id) != board.board_id:
        raise SyncError("conflict", "Selected list is not open on this board")
    auto_name = re.sub(r"[^a-z0-9]+", "-", board.name.lower()).strip("-")[:63].rstrip("-")
    name = alias or (
        auto_name if auto_name and auto_name != "default" else f"board-{board.board_id}"
    )
    directory = mapping_directory()
    if directory.resolve().is_relative_to(context.workspace.resolve()):
        raise SyncError(
            "invalid_mapping", "Keep Trello configuration outside the project workspace"
        )
    # Serialize source setup across shared config roots, including identity enrollment.
    # Pool migration independently acquires execution -> registry -> queue locks.
    # No lock is held during remote discovery or a human prompt. Fence cwd inference
    # against projects added while waiting, including a new nested registration.
    with (
        _registration_lock((context.config_dir / "projects").resolve() / ".registry"),
        _registration_lock(directory / ".sources"),
    ):
        if project_context(project) != context:
            raise SyncError("conflict", "Project configuration changed; retry with --project NAME")
        registry = all_sources()
        identity = read_valid_identity(context)
        for (project, existing_name), mapping in registry.items():
            if mapping.board_id == board.board_id:
                if (
                    identity is not None
                    and project == str(identity.project_id)
                    and (alias is None or existing_name == alias)
                    and mapping.workspace_id == board.workspace_id
                    and mapping.ready_list_id == ready_id
                ):
                    return {
                        "source": existing_name,
                        "board_id": board.board_id,
                        "ready_list_id": ready_id,
                        "created": False,
                    }
                raise SyncError(
                    "conflict", "Board already registered with different settings; no change made"
                )
        if name == "default":
            raise SyncError("invalid_source", "default is reserved for the legacy mapping")
        if identity is not None and (str(identity.project_id), name) in registry:
            raise SyncError("conflict", "Source name already exists; choose another --source")
        if identity is None:
            report = migration.apply_import(context, actor="trello-add", empty_only=True)
            if report.state != "imported":
                raise SyncError(
                    "identity_unavailable", "Could not enroll project; check flowforge pool import"
                )
        with file_transaction(registry_path()):
            identity = scoped_identity(context)
            registry = all_sources()
            if (str(identity.project_id), name) in registry or any(
                m.board_id == board.board_id for m in registry.values()
            ):
                raise SyncError("conflict", "Board or source is already registered")
            mapping = TrelloMapping(
                str(uuid.uuid4()),
                str(identity.project_id),
                board.workspace_id,
                board.board_id,
                ready_id,
                {},
                False,
            )
            if any(m.binding_id == mapping.binding_id for m in registry.values()):
                raise SyncError("conflict", "Binding identity collision")
            atomic_json(
                directory / f"{identity.project_id}.{name}.json",
                {"schema_version": 1, **asdict(mapping)},
            )
    return {"source": name, "board_id": board.board_id, "ready_list_id": ready_id, "created": True}
