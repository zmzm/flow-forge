"""Read-only project discovery for navigation; never synchronizes or recovers queues."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from flowforge_config import RuntimeContext, config_home, list_projects, resolve_context
from flowforge_storage import read_tasks_jsonl, validate_queue


@dataclass(frozen=True)
class ProjectScope:
    config_file: Path | None
    workspace: Path
    tasks_file: Path
    runs_dir: Path


def project_scope(context: RuntimeContext) -> ProjectScope:
    return ProjectScope(
        context.config_file.resolve() if context.config_file else None,
        context.workspace.resolve(),
        context.tasks_file.resolve(),
        context.runs_dir.resolve(),
    )


@dataclass(frozen=True)
class ProjectOverview:
    project_id: str
    config_file: Path
    context: RuntimeContext | None
    task_count: int | None
    error: str | None


@dataclass(frozen=True)
class ProjectListing:
    projects: tuple[ProjectOverview, ...]
    error: str | None = None


def inspect_project(context: RuntimeContext) -> tuple[int | None, str | None]:
    """Probe actual read access, without requiring run history or writable state."""
    try:
        next(context.workspace.iterdir(), None)
        if context.tasks_dir:
            next(context.tasks_dir.iterdir(), None)
        if context.tasks_dir and not context.tasks_file.exists():
            return None, "Queue not synchronized; use flowforge sync for this project"
        tasks = read_tasks_jsonl(context.tasks_file)
        validate_queue(tasks)
        return len(tasks), None
    except (OSError, ValueError, RuntimeError) as exc:
        return None, str(exc)


def load_project_overview(root: Path | None = None) -> ProjectListing:
    try:
        root = root or config_home()
        registry = root / "projects"
        try:
            # glob can hide access errors: probe explicitly before using the registry API.
            list(registry.iterdir())
        except FileNotFoundError:
            return ProjectListing(())
        entries = list_projects(root)
    except (OSError, ValueError, RuntimeError) as exc:
        return ProjectListing((), str(exc))

    rows = []
    for entry in entries:
        path = Path(entry["config_file"])
        try:
            context = resolve_context(project_config=str(path), root=root)
        except (OSError, ValueError, TypeError, RuntimeError) as exc:
            rows.append(ProjectOverview(entry["id"], path, None, None, str(exc)))
            continue
        count, error = inspect_project(context)
        rows.append(ProjectOverview(entry["id"], path, context, count, error))
    return ProjectListing(tuple(rows))
