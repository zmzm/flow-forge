"""Explicit project configuration. Reading configuration never creates state."""

from __future__ import annotations

import fcntl
import json
import os
import re
import stat
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from flowforge_models import StepConfig
from flowforge_resources import DEFAULT_WORKFLOW

INSTALL_DIR = Path(__file__).resolve().parent
IDENTIFIER = re.compile(r"^[A-Za-z0-9_-]+$")
PATH_KEYS = {
    "workspace",
    "tasks_file",
    "tasks_dir",
    "runs_dir",
    "artifacts_dir",
    "agents_dir",
    "workflow_file",
    "codex_home",
}


def identifier(value: str) -> str:
    if not isinstance(value, str) or not IDENTIFIER.fullmatch(value):
        raise ValueError(f"Invalid identifier: {value!r}; use letters, digits, '_' or '-'")
    return value


def absolute(value: str, base: Path) -> Path:
    path = Path(value).expanduser()
    return (path if path.is_absolute() else base / path).resolve()


def config_home() -> Path:
    value = Path(
        os.environ.get("FLOWFORGE_CONFIG_DIR", str(Path.home() / ".config/flowforge"))
    ).expanduser()
    if not value.is_absolute():
        raise ValueError("FLOWFORGE_CONFIG_DIR must be absolute")
    return value.resolve()


def state_home() -> Path:
    value = Path(
        os.environ.get("FLOWFORGE_STATE_DIR", str(Path.home() / ".local/state/flowforge"))
    ).expanduser()
    if not value.is_absolute():
        raise ValueError("FLOWFORGE_STATE_DIR must be absolute")
    return value.resolve()


def read_object(path: Path) -> dict:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"Expected JSON object: {path}")
    return value


def path_values(values: dict, base: Path) -> dict:
    result = dict(values)
    for key in PATH_KEYS:
        if key in result and result[key] is None:
            result.pop(key)
        if result.get(key) is not None:
            if key == "codex_home":
                raw_home = Path(str(result[key])).expanduser()
                if not raw_home.is_absolute():
                    raise ValueError("codex_home must be an absolute path")
                result[key] = raw_home.resolve()
                continue
            result[key] = absolute(str(result[key]), base)
    if result.get("opencode_bin") and "/" in result["opencode_bin"]:
        result["opencode_bin"] = str(absolute(result["opencode_bin"], base))
    if result.get("codex_bin") and "/" in result["codex_bin"]:
        result["codex_bin"] = str(absolute(result["codex_bin"], base))
    return result


def positive(value: Any, label: str) -> int | None:
    try:
        if isinstance(value, (bool, float)):
            raise ValueError
        number = int(value)
    except (TypeError, ValueError):
        raise ValueError(f"{label} must be an integer") from None
    return number if number > 0 else None


@dataclass(frozen=True)
class RuntimeContext:
    project_id: str
    workspace: Path
    tasks_file: Path
    runs_dir: Path
    config_dir: Path
    tasks_dir: Path | None = None
    artifacts_dir: Path | None = None
    workflow: str = "default"
    workflow_file: Path | None = None
    workflow_override: str | None = None
    agents_dir: Path | None = None
    project_agents: bool = False
    agent_paths: dict = field(default_factory=dict)
    step_timeout: int | None = 3600
    heartbeat: int | None = 30
    month_gate: bool = False
    max_tasks: int = 1
    stop_on_failure: bool = True
    max_runtime: int = 14400
    opencode: str = "opencode"
    notification_env: dict = field(default_factory=dict, repr=False)
    legacy: bool = False
    config_file: Path | None = None
    codex: str = "codex"
    codex_home: Path | None = None
    codex_source: str = "default"
    codex_home_source: str = "project"
    workflow_profile: str | None = None
    workflow_profile_revision: int = 0

    def workflow_path(self, task: dict | None = None) -> Path:
        selected = self.workflow_override or (task or {}).get("workflow")
        if selected:
            return self.named_workflow(str(selected))
        if self.workflow_file:
            return self.workflow_file
        return self.named_workflow(self.workflow)

    def named_workflow(self, name: str) -> Path:
        identifier(name)
        path = self.config_dir / "workflows" / f"{name}.json"
        if path.exists():
            return path
        if name == "default":
            return DEFAULT_WORKFLOW
        raise ValueError(f"Workflow not found: {name} ({path})")

    def steps(self, task: dict | None = None) -> list[StepConfig]:
        import flowforge_workflows as workflows

        path = self.workflow_path(task)
        if not path.is_file():
            if self.legacy:
                return [step.copy() for step in workflows.DEFAULT_STEP_CONFIGS]
            raise ValueError(f"Workflow file not found: {path}")
        return workflows.read_step_configs(path)

    def public(self) -> dict:
        keys = (
            "project_id",
            "workspace",
            "tasks_file",
            "tasks_dir",
            "runs_dir",
            "artifacts_dir",
            "workflow",
            "workflow_file",
            "workflow_profile",
            "agents_dir",
            "project_agents",
            "step_timeout",
            "heartbeat",
            "month_gate",
            "max_tasks",
            "stop_on_failure",
            "max_runtime",
            "opencode",
            "codex",
            "codex_home",
            "legacy",
            "config_file",
        )
        result = {
            key: str(getattr(self, key))
            if isinstance(getattr(self, key), Path)
            else getattr(self, key)
            for key in keys
        }
        result["workflow_override"] = self.workflow_override
        return result


def central_defaults(root: Path) -> dict:
    path = root / "config.json"
    if not path.exists():
        return {}
    raw = read_object(path)
    defaults = raw.get("defaults", {})
    if not isinstance(defaults, dict):
        raise ValueError("Central 'defaults' must be an object")
    return path_values(defaults, path.parent)


def resolve_context(
    project: str | None = None,
    project_config: str | None = None,
    overrides: dict | None = None,
    root: Path | None = None,
) -> RuntimeContext:
    if project and project_config:
        raise ValueError("Choose --project or --project-config, not both")
    if not project and not project_config:
        return legacy_context(overrides=overrides)
    root = (root or config_home()).resolve()
    defaults = central_defaults(root)
    if project_config:
        path = absolute(project_config, Path.cwd())
    else:
        assert project is not None
        path = root / "projects" / f"{identifier(project)}.json"
    if not path.is_file():
        raise ValueError(f"Unknown project configuration: {path}")
    raw = read_object(path)
    name = identifier(str(raw.get("id") or project or path.stem))
    if "workflow" in raw and "workflow_file" not in raw:
        defaults.pop("workflow_file", None)
    if "tasks_file" in raw and "tasks_dir" not in raw:
        defaults.pop("tasks_dir", None)
    cli_values = path_values(
        {k: v for k, v in (overrides or {}).items() if v is not None}, Path.cwd()
    )
    project_values = path_values(raw, path.parent)
    values = {**defaults, **project_values, **cli_values}
    if not values.get("workspace"):
        raise ValueError("Project requires 'workspace'")
    directory = values.get("tasks_dir")
    queue = values.get("tasks_file")
    mode = values.get("source_mode", "directory" if directory else "jsonl")
    if (
        mode not in {"directory", "jsonl"}
        or (mode == "directory" and not directory)
        or (mode == "jsonl" and (not queue or directory))
    ):
        raise ValueError(
            "Choose tasks_dir (directory mode) or tasks_file (JSONL mode); source_mode must agree"
        )
    state = state_home() / name
    boolean_keys = ("project_agents", "month_gate", "stop_on_failure")
    for key in boolean_keys:
        if key in values and not isinstance(values[key], bool):
            raise ValueError(f"{key} must be a JSON boolean")
    try:
        if any(isinstance(values.get(key), (bool, float)) for key in ("max_tasks", "max_runtime")):
            raise ValueError
        max_tasks = int(values.get("max_tasks", 1))
        max_runtime = int(values.get("max_runtime", 14400))
    except (TypeError, ValueError):
        raise ValueError("max_tasks and max_runtime must be integers") from None
    if (
        not isinstance(values.get("opencode_bin", "opencode"), str)
        or not values.get("opencode_bin", "opencode").strip()
    ):
        raise ValueError("opencode_bin must be a non-empty string")
    if (
        not isinstance(values.get("codex_bin", "codex"), str)
        or not values.get("codex_bin", "codex").strip()
    ):
        raise ValueError("codex_bin must be a non-empty string")
    if max_tasks < 1 or max_runtime < 0:
        raise ValueError("max_tasks must be >= 1 and max_runtime >= 0")
    identifier(str(values.get("workflow", "default")))
    from flowforge_profiles import validate_profile

    profile = values.get("workflow_profile")
    if profile is not None:
        profile = validate_profile(profile)
    profile_revision = values.get("workflow_profile_revision", 0)
    if type(profile_revision) is not int or profile_revision < 0:
        raise ValueError("workflow_profile_revision must be a non-negative integer")
    agent_paths = values.get("agent_paths", {})
    if not isinstance(agent_paths, dict) or any(
        not isinstance(k, str) or not k or not isinstance(v, str) for k, v in agent_paths.items()
    ):
        raise ValueError("agent_paths must map non-empty literal references to replacement strings")
    sources = {
        **dict.fromkeys(defaults, "central_defaults"),
        **dict.fromkeys(project_values, "project"),
        **dict.fromkeys(cli_values, "cli"),
    }
    return RuntimeContext(
        name,
        values["workspace"],
        queue or state / "tasks.jsonl",
        values.get("runs_dir", state / "runs"),
        root,
        tasks_dir=directory,
        artifacts_dir=values.get("artifacts_dir", state / "artifacts")
        if directory
        else values.get("artifacts_dir"),
        workflow=str(values.get("workflow", "default")),
        workflow_file=values.get("workflow_file"),
        workflow_override=values.get("workflow_override"),
        workflow_profile=profile,
        workflow_profile_revision=profile_revision,
        agents_dir=values.get("agents_dir", root / "library"),
        project_agents=values.get("project_agents", False),
        agent_paths=agent_paths,
        step_timeout=positive(values.get("step_timeout", 3600), "step_timeout"),
        heartbeat=positive(values.get("heartbeat", 30), "heartbeat"),
        month_gate=values.get("month_gate", False),
        max_tasks=max_tasks,
        stop_on_failure=values.get("stop_on_failure", True),
        max_runtime=max_runtime,
        opencode=values.get("opencode_bin", "opencode"),
        codex=values.get("codex_bin", "codex"),
        codex_home=values.get("codex_home"),
        codex_source=sources.get("codex_bin", "default"),
        codex_home_source=sources.get("codex_home", "unknown"),
        notification_env=notification_settings(root, values),
        config_file=path,
    )


def dotenv(path: Path) -> dict:
    values = {}
    if path.is_file():
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip() or line.lstrip().startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            values[key.strip()] = value.strip().strip("\"'")
    return values


def notification_settings(root: Path, values: dict) -> dict:
    # Credentials stay in the process environment or a separate private file.
    settings = dotenv(root / "notifications.env")
    settings.update({k: v for k, v in os.environ.items() if k.startswith("TELEGRAM_")})
    if values.get("notifications") is False:
        settings["TELEGRAM_ENABLED"] = "false"
    return settings


def legacy_context(overrides: dict | None = None, load_dotenv: bool = True) -> RuntimeContext:
    import pipeline_runner as pr

    env = {**(dotenv(Path.cwd() / ".env") if load_dotenv else {}), **os.environ}
    values = {k: v for k, v in (overrides or {}).items() if v is not None}
    # Module attributes are retained only for old Python callers/tests, never project selection.
    workspace = values.get("workspace") or (
        pr.PROJECT_DIR if not load_dotenv else env.get("PROJECT_DIR")
    )
    queue = values.get("tasks_file") or (
        pr.TASKS_FILE if not load_dotenv else env.get("TASKS_FILE")
    )
    if workspace is None or queue is None or str(workspace) == "" or str(queue) == "":
        raise ValueError("Legacy mode requires PROJECT_DIR and TASKS_FILE, or select --project")
    base = Path.cwd()
    queue = absolute(str(queue), base)
    return RuntimeContext(
        "legacy",
        absolute(str(workspace), base),
        queue,
        absolute(
            str(
                values.get("runs_dir")
                or (pr.RUNS_DIR if not load_dotenv else env.get("FLOWFORGE_RUNS_DIR", "runs"))
            ),
            base,
        ),
        config_home(),
        workflow_file=absolute(
            str(
                values.get("workflow_file")
                or (
                    pr.STEPS_FILE
                    if not load_dotenv and pr.STEPS_FILE
                    else queue.with_name("steps.json")
                )
            ),
            base,
        ),
        step_timeout=positive(
            values.get("step_timeout", env.get("FLOWFORGE_STEP_TIMEOUT_SECONDS", 3600)),
            "step_timeout",
        )
        if load_dotenv
        else pr.STEP_TIMEOUT_SEC,
        heartbeat=positive(env.get("FLOWFORGE_HEARTBEAT_SECONDS", 30), "heartbeat")
        if load_dotenv
        else pr.HEARTBEAT_SEC,
        month_gate=True,
        opencode=env.get("OPENCODE_BIN", "opencode"),
        notification_env=env,
        legacy=True,
    )


def list_projects(root: Path | None = None) -> list[dict]:
    root = root or config_home()
    return [
        {"id": path.stem, "config_file": str(path)}
        for path in sorted((root / "projects").glob("*.json"))
    ]


@contextmanager
def _registration_lock(path: Path) -> Iterator[None]:
    """Lock a registry entry without following a symlink at the lock pathname."""
    path.parent.mkdir(parents=True, exist_ok=True)
    lock = path.with_name(path.name + ".mutation.lock")
    fd = os.open(lock, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError(f"Invalid registry lock: {lock}")
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def add_project(name: str, values: dict, root: Path | None = None) -> Path:
    identifier(name)

    root = root or config_home()
    with _registration_lock((root / "projects").resolve() / ".registry"):
        return _write_registration(name, values, root)


def _write_registration(name: str, values: dict, root: Path) -> Path:
    from flowforge_storage import atomic_json

    path = (root / "projects").resolve() / f"{identifier(name)}.json"
    raw = {
        "id": name,
        **{
            k: str(v) if isinstance(v, Path) else v
            for k, v in path_values(values, Path.cwd()).items()
            if v is not None
        },
    }
    with _registration_lock(path):
        if path.exists() or path.is_symlink():
            raise ValueError(f"Project already registered: {name}")
        atomic_json(path, raw)
    return path


def add_current_project(name: str | None, tasks_dir: Path | None) -> Path:
    """Register cwd without importing workspace configuration or launching anything."""
    workspace = Path.cwd().resolve()
    if name is None:
        name = re.sub(r"[^A-Za-z0-9_-]+", "-", workspace.name).strip("-")
        if not name:
            raise ValueError("Directory has no usable project identifier; supply --name")
    identifier(name)
    root = config_home()
    state = state_home() / name
    registry = (root / "projects").resolve()
    if (
        root.is_relative_to(workspace)
        or registry.is_relative_to(workspace)
        or state.resolve().is_relative_to(workspace)
    ):
        raise ValueError("Choose config and state directories outside the project workspace")
    if tasks_dir is not None:
        tasks_dir = tasks_dir.expanduser().resolve(strict=True)
        if not tasks_dir.is_dir():
            raise ValueError("--tasks-dir must be an existing directory")
    with _registration_lock(registry / ".registry"):
        # Unlike glob(), iterdir() propagates a registry access failure.
        for path in sorted(registry.iterdir()):
            if path.suffix != ".json":
                continue
            if path.stem == name:
                raise ValueError(f"Project already registered: {name}")
            if path.is_symlink() or not path.is_file():
                raise ValueError(f"Cannot safely inspect non-regular registration: {path}")
            try:
                raw = read_object(path)
            except (OSError, ValueError) as exc:
                raise ValueError(f"Invalid registration: {path}") from exc
            existing = raw.get("workspace")
            if existing is None:
                existing = central_defaults(root).get("workspace")
            if existing and absolute(str(existing), path.parent) == workspace:
                raise ValueError(f"Workspace already registered as {path.stem}")
        if state.exists() or state.is_symlink():
            raise ValueError(f"Project state already exists for {name}; choose another --name")
        queue = state / "tasks.jsonl"
        values = {
            "workspace": workspace,
            "tasks_dir": tasks_dir or state / "tasks",
            "tasks_file": queue,
            "source_mode": "directory",
        }
        if tasks_dir is not None:
            return _write_registration(name, values, root)
        # A new empty queue can be inspected immediately, without a sync or run.
        # Claim only new state: never truncate an existing queue or adopt stale tasks.
        with ExitStack() as rollback:
            state.mkdir(parents=True, mode=0o700)
            rollback.callback(state.rmdir)
            (state / "tasks").mkdir(mode=0o700)
            rollback.callback((state / "tasks").rmdir)
            queue.touch(mode=0o600, exist_ok=False)
            rollback.callback(queue.unlink)
            try:
                path = _write_registration(name, values, root)
            except OSError:
                # The atomic replace may have succeeded before fsync failed.
                # Never remove the files needed by a published registration.
                registration = registry / f"{name}.json"
                if registration.exists() or registration.is_symlink():
                    rollback.pop_all()
                raise
            rollback.pop_all()
            return path


def save_project_steps(context: RuntimeContext, steps: list[StepConfig]) -> RuntimeContext:
    """TUI edits fork the selected workflow into this project's configuration."""
    import flowforge_workflows as workflows
    from flowforge_storage import atomic_json, file_transaction

    if context.legacy:
        workflows.write_step_configs(steps, context.workflow_file)
        return context
    if context.config_file is None:
        raise ValueError("Project configuration file is required to save workflow edits")
    target = (
        context.config_file.parent / (context.config_file.stem + ".flowforge") / "workflow.json"
    )
    with file_transaction(context.config_file):
        raw = read_object(context.config_file)
        atomic_json(target, {"steps": workflows.normalize_step_configs(steps)})
        raw["workflow_file"] = str(target)
        atomic_json(context.config_file, raw)
    return replace(context, workflow_file=target, workflow_override=None)
