"""Fresh read-only admission for one explicitly selected native OpenCode task."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

import flowforge_agents as agents
import pipeline_runner as runner
from flowforge_config import RuntimeContext
from flowforge_coordinator import recommend
from flowforge_coordinator_offline import Admission, Target
from flowforge_execution import preflight
from flowforge_pool import (
    PoolProjectSnapshot,
    PoolSnapshot,
    PoolTaskInput,
    ProductionAcceptanceSource,
    ReadinessEvidence,
    project_pool,
)
from flowforge_pool_identity import read_registration_views
from flowforge_pool_migration import TaskPolicy
from flowforge_pool_models import TaskRef
from flowforge_profile_selection import profile_binding
from flowforge_run_workspace import _git
from flowforge_runner_config import decode_task_platform_policy
from flowforge_storage import read_tasks_jsonl, validate_queue


def _digest(value: object) -> str:
    data = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(data.encode()).hexdigest()


def _revision(workspace: Path) -> str:
    try:
        if _git(workspace, "--no-optional-locks", "status", "--porcelain", "--untracked-files=all"):
            raise ValueError("Coordinator requires a clean Git workspace")
        return _git(workspace, "rev-parse", "--verify", "HEAD")
    except subprocess.SubprocessError as error:
        raise ValueError("Coordinator requires a Git workspace with a known revision") from error


def _injected(context: RuntimeContext, directory: Path | None) -> dict[str, str]:
    """Compare the exact generated agent files, independent of the run directory name."""
    if directory is None:
        with tempfile.TemporaryDirectory(prefix="flowforge-grant-") as temp:
            path = Path(temp).resolve()
            agents.prepare_opencode(context, path)
            return _injected(context, path)
    if directory.resolve() != directory or not directory.is_dir():
        raise ValueError("Invalid prepared OpenCode directory")
    result = {}
    for path in directory.rglob("*"):
        if path.is_symlink():
            raise ValueError("Linked prepared OpenCode configuration")
        if path.is_dir():
            continue
        if not path.is_file():
            raise ValueError("Invalid prepared OpenCode file")
        # Keep real substitutions distinct from any literal placeholder in the file.
        chunks = path.read_bytes().split(os.fsencode(directory))
        result[str(path.relative_to(directory))] = _digest(
            [hashlib.sha256(chunk).hexdigest() for chunk in chunks]
        )
    return result


def _native_inputs(context: RuntimeContext) -> dict[str, str]:
    """Bind the runner executable, project instructions and injected library resources."""
    executable = shutil.which(context.opencode)
    if not executable:
        raise ValueError("OpenCode executable not found")
    if os.getenv("OPENCODE_CONFIG") or os.getenv("OPENCODE_CONFIG_CONTENT"):
        raise ValueError("External OpenCode configuration overrides are unsupported")
    paths = [Path(executable).resolve()]
    user_config = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    native_dirs = (
        context.workspace / ".opencode",
        user_config / "opencode",
        Path.home() / ".opencode",
    )
    for base in (context.workspace, *native_dirs):
        if base.is_symlink():
            raise ValueError("Linked OpenCode configuration is unsupported")
        paths.extend(base / name for name in ("opencode.json", "opencode.jsonc", "AGENTS.md"))
    paths.append(user_config / "opencode/config.json")
    settings = {path for path in paths[1:] if path.suffix in {".json", ".jsonc"}}
    # Only native instruction trees and the same library subtrees copied by
    # prepare_opencode. Avoid caches, credentials and installed dependencies.
    roots = list(native_dirs)
    if context.agents_dir is not None:
        roots.append(context.agents_dir)
        paths.append(context.agents_dir / "paths.json")
    for base in roots:
        library = base == context.agents_dir
        names = (
            ("agents", "resources", "prompts", "skills")
            if library
            else ("agent", "agents", "prompts", "skills")
        )
        for name in names:
            root = base / name
            paths.append(root)
            if root.is_symlink():
                raise ValueError("Linked OpenCode configuration is unsupported")
            for parent, directories, files in os.walk(root):
                directories[:] = [d for d in directories if d not in {"node_modules", ".git"}]
                paths.extend(Path(parent) / d for d in directories)
                paths.extend(Path(parent) / f for f in files if library or f.endswith(".md"))
    result = {}
    references: set[Path] = set()
    for path in paths:
        if path.is_symlink():
            raise ValueError("Linked OpenCode configuration is unsupported")
        if path.is_file():
            content = path.read_bytes()
            result[str(path)] = hashlib.sha256(content).hexdigest()
            if path.suffix not in {".md", ".json", ".jsonc"} or path == paths[0]:
                continue
            text = agents.transformed(context, content.decode("utf-8"))
            if path in settings:
                # Match prepare_opencode's decoded JSON and path mapping semantics.
                definitions = agents.jsonc_config(path)
                decoded = json.loads(agents.transformed(context, json.dumps(definitions)))
                text = json.dumps(decoded, ensure_ascii=False)
            if path.suffix == ".md":
                text = agents._relocate_file_references(text, path, context.workspace)
            for ref in agents.FILE_REF.findall(text):
                references.add((path.parent / Path(ref).expanduser()).resolve())
    # Never open arbitrary external files on the authority of an agent prompt.
    if any(str(ref) not in result for ref in references):
        raise ValueError("OpenCode file reference outside verified inputs")
    return result


def _target(
    context: RuntimeContext,
    task: TaskRef,
    row: dict,
    *,
    claimed_scope: str | None = None,
    selected: list[dict] | None = None,
    injected: Path | None = None,
    first_row: dict | None = None,
) -> Target:
    expected_status = "running" if claimed_scope is not None else "todo"
    if row.get("platform_task_ref") != task.to_json() or row.get("id") != task.local_id:
        raise ValueError("Coordinator task identity changed")
    if row.get("status") != expected_status or row.get("run_steps"):
        raise ValueError("Coordinator requires a todo task with its complete workflow")
    decoded = decode_task_platform_policy(row)
    policy = TaskPolicy.from_json(decoded.pool)
    runner.require_live_workflow(context, row)
    source = context.workspace / Path(row["task_file"]).expanduser()
    root = context.tasks_dir or context.workspace
    if source.resolve() != source or not source.is_relative_to(root) or not source.is_file():
        raise ValueError("Task source is missing, linked or outside the configured tree")
    data = source.read_bytes()
    source_digest = hashlib.sha256(data).hexdigest()
    if (
        not data.strip()
        or row.get("source_missing")
        or row.get("source_changed")
        or (context.tasks_dir and (not policy.source_hash or "source_hash" not in row))
        or row.get("source_hash", source_digest) != source_digest
        or policy.source_hash not in (None, source_digest)
    ):
        raise ValueError("Task source is empty or stale")
    steps = runner.build_pipeline_steps(task=row, task_file=source, context=context)
    if not steps or any(
        step["runner"] != "opencode" or step["snapshot"].requires for step in steps
    ):
        raise ValueError("Coordinator supports only native OpenCode without required capabilities")
    if any(
        not step["snapshot"].instructions_digest
        or (decoded.overrides.get("config") and not step["snapshot"].config_digest)
        for step in steps
    ):
        raise ValueError("Unverified OpenCode instructions or configuration")
    if selected is not None and steps != selected:
        raise ValueError("Selected pipeline changed after approval")
    if claimed_scope is None:
        report = preflight(context, task.local_id, comprehensive=False)
        if not report["ok"]:
            raise ValueError("Coordinator preflight failed: " + "; ".join(report["issues"]))
    profile = profile_binding(context, row)
    # The operator grants the complete task document as scope and criteria. Queue
    # extras cannot independently certify either readiness or acceptance.
    readiness = ReadinessEvidence(
        # A running task has native progress fields and can legitimately edit its worktree.
        claimed_scope
        if claimed_scope is not None and first_row is None
        else _digest(
            [context.public(), _revision(context.workspace), task.to_json(), first_row or row]
        ),
        _digest([source_digest, policy.to_json()]),
        _digest(
            [
                profile,
                context.steps(row),
                # Pipeline fingerprints chain each preceding step and its inputs.
                [step["fingerprint"] for step in steps],
                context.agent_paths,
                _native_inputs(context),
                _injected(context, injected),
            ]
        ),
        "valid",
    )
    return Target(task, policy.revision, source_digest, profile["profile"]["profile_id"], readiness)


def validate_pipeline(
    context: RuntimeContext,
    target: Target,
    row: dict,
    steps: list[dict],
    *,
    initial: bool,
    injected: Path | None = None,
    first_row: dict | None = None,
) -> None:
    """Fence the actual selected command inputs before mutation and every native spawn."""
    actual = _target(
        context,
        target.task,
        row,
        selected=steps,
        claimed_scope=None if initial else target.readiness.scope_digest,
        injected=injected,
        first_row=first_row,
    )
    if actual != target:
        raise ValueError("Native pipeline differs from coordinator approval")


def _read(project: str, task_id: str, expected: TaskRef | None) -> Admission:
    view = next((v for v in read_registration_views() if v.registration == project), None)
    if view is None or view.error_reason or view.binding is None or view.context is None:
        raise ValueError("Coordinator requires a registered, pool-imported project")
    task = view.binding.task_ref(task_id)
    if expected is not None and task != expected:
        raise ValueError("Task is outside the selected project scope")
    rows = read_tasks_jsonl(view.context.tasks_file)
    validate_queue(rows)
    if any("platform_task_ref" not in row for row in rows):
        raise ValueError("Coordinator requires a fully imported queue")
    if any(row.get("status") == "running" for row in rows):
        raise ValueError("Task running in scope")
    selected = next((row for row in rows if row["id"] == task_id), None)
    if selected is None or TaskRef.from_json(selected["platform_task_ref"]) != task:
        raise ValueError("Selected task is missing or outside the registered scope")
    target = _target(view.context, task, selected)
    snapshot = PoolProjectSnapshot(
        project, view.binding, tuple(rows), inputs=(PoolTaskInput(task, target.readiness),)
    )
    pool = project_pool(PoolSnapshot((snapshot,)), ProductionAcceptanceSource())
    choice, reason = recommend(pool, (project,))
    if choice is None or choice.task != task:
        raise ValueError(f"Coordinator admission refused: {reason}")
    return Admission(pool, target, required_seconds=1, required_cost_micros=None)


def candidate(project: str, task_id: str) -> Admission:
    """Prepare a scoped target for explicit operator consent, without reserving it."""
    return _read(project, task_id, None)


def admission(project: str, task: TaskRef) -> Admission:
    """Refresh evidence at claim and under the caller's existing execution lease."""
    return _read(project, task.local_id, task)
