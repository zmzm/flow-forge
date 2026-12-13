from __future__ import annotations

import fcntl
import hashlib
import json
import math
import os
import re
import shutil
import stat
import subprocess
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from flowforge_config import RuntimeContext
from flowforge_pool_models import TaskRef
from flowforge_storage import atomic_json

FIXTURE_MODES = frozenset({"success", "failure", "cancel", "timeout", "neighbor"})
RESERVATION_SCHEMA_VERSION = 1


class WorkspaceError(ValueError):
    pass


@dataclass(frozen=True)
class IsolatedRunSpec:
    task_id: str
    expected_base_commit: str | None = None
    fixture_mode: str = "success"
    timeout: float = 30.0
    request_id: str | None = None
    expected_task: TaskRef | None = None
    expected_revision: int | None = None
    isolation_probe: Path | None = None
    repair_review: str | None = None

    def __post_init__(self) -> None:
        if self.repair_review is not None and self.request_id != self.repair_review:
            raise ValueError("Repair request must use its review key")
        if not self.task_id or "/" in self.task_id or self.task_id.startswith("."):
            raise ValueError("Isolated task id must be a queue-local identifier")
        if self.fixture_mode not in FIXTURE_MODES:
            raise ValueError(f"Unsupported fixture mode: {self.fixture_mode}")
        if self.expected_base_commit is not None:
            if re.fullmatch(r"[a-f0-9]{40}", self.expected_base_commit) is None:
                raise ValueError("expected_base_commit must be a full lowercase SHA-1")
        if not math.isfinite(self.timeout) or self.timeout <= 0:
            raise ValueError("Isolated timeout must be a positive finite duration")
        if self.expected_revision is not None and (
            type(self.expected_revision) is not int or self.expected_revision < 1
        ):
            raise ValueError("Isolated task revision must be positive")
        if self.isolation_probe is not None and (
            self.fixture_mode != "neighbor" or not self.isolation_probe.is_absolute()
        ):
            raise ValueError("An absolute probe path requires the neighbor fixture")
        if self.request_id is not None and str(uuid.UUID(self.request_id)) != self.request_id:
            raise ValueError("Isolated request ID must be a canonical UUID")


@dataclass(frozen=True)
class IsolatedRunWorkspace:
    context: RuntimeContext
    attempt_id: str
    root: Path
    worktree: Path
    artifacts: Path
    staging: Path
    scratch: Path
    logs: Path
    fixture: Path
    base_commit: str
    input_path: Path


@dataclass
class PilotReservation:
    path: Path
    _descriptor: int | None

    @classmethod
    def acquire(
        cls, root: Path, *, owner: dict[str, str], reconcile: bool = False
    ) -> PilotReservation:
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = root / "reservation.json"
        lock_path = root / "reservation.lock"
        descriptor = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            os.close(descriptor)
            if isinstance(error, BlockingIOError):
                raise WorkspaceError("An isolated pilot run is already active") from error
            raise
        reservation = cls(path, descriptor)
        try:
            if path.exists():
                value = json.loads(path.read_text(encoding="utf-8"))
                if (
                    not isinstance(value, dict)
                    or value.get("schema_version") != RESERVATION_SCHEMA_VERSION
                ):
                    raise WorkspaceError("Unrecognized isolated pilot reservation")
                phase = value.get("phase")
                if reconcile:
                    if phase not in {"active", "unknown"} or any(
                        value.get(key) != expected for key, expected in owner.items()
                    ):
                        raise WorkspaceError("No matching isolated pilot reservation")
                    return reservation
                if phase in {"active", "unknown"}:
                    raise WorkspaceError("An isolated pilot reservation requires reconciliation")
                if phase != "terminal":
                    raise WorkspaceError("Invalid isolated pilot reservation phase")
            elif reconcile:
                raise WorkspaceError("No matching isolated pilot reservation")
            atomic_json(
                path, {"schema_version": RESERVATION_SCHEMA_VERSION, "phase": "active", **owner}
            )
            path.chmod(0o600)
            return reservation
        except BaseException:
            os.close(descriptor)
            reservation._descriptor = None
            raise

    def release(self, phase: str) -> None:
        if self._descriptor is None:
            return
        if phase not in {"terminal", "unknown"}:
            raise ValueError("Invalid reservation release phase")
        try:
            if phase == "terminal":
                atomic_json(
                    self.path,
                    {
                        "schema_version": RESERVATION_SCHEMA_VERSION,
                        "phase": "terminal",
                        "task_id": None,
                        "attempt_id": None,
                    },
                )
                self.path.chmod(0o400)
            else:
                value = json.loads(self.path.read_text(encoding="utf-8"))
                value["phase"] = "unknown"
                atomic_json(self.path, value)
                self.path.chmod(0o400)
        finally:
            fcntl.flock(self._descriptor, fcntl.LOCK_UN)
            os.close(self._descriptor)
            self._descriptor = None


def _git_bytes(
    source: Path, *args: str, cwd: Path | None = None, git_dir: Path | None = None
) -> bytes:
    command = [
        "/usr/bin/git",
        "--no-pager",
        "-c",
        "core.hooksPath=/dev/null",
        "-c",
        "core.fsmonitor=false",
    ]
    if git_dir is not None:
        command.extend(["--git-dir", str(git_dir), "--work-tree", str(source)])
    command.extend(args)
    completed = subprocess.run(
        command,
        cwd=str(cwd or source),
        check=True,
        capture_output=True,
        timeout=30,
        env={
            "PATH": "/usr/bin:/bin",
            "GIT_AUTHOR_NAME": "FlowForge",
            "GIT_AUTHOR_EMAIL": "flowforge@localhost",
            "GIT_COMMITTER_NAME": "FlowForge",
            "GIT_COMMITTER_EMAIL": "flowforge@localhost",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "HOME": "/nonexistent",
        },
    )
    return completed.stdout


def _git(source: Path, *args: str) -> str:
    return _git_bytes(source, *args).decode().strip()


def workspace_git_bytes(workspace: IsolatedRunWorkspace, *args: str) -> bytes:
    return _git_bytes(workspace.worktree, *args, git_dir=workspace.staging / "git")


def run_workspace_git(workspace: IsolatedRunWorkspace, *args: str) -> str:
    return workspace_git_bytes(workspace, *args).decode().strip()


def _fixture_script() -> str:
    return r"""#!/usr/bin/env python3
import argparse
import pathlib
import os
import signal

parser = argparse.ArgumentParser()
parser.add_argument("--mode", required=True)
parser.add_argument("--input", required=True, type=pathlib.Path)
parser.add_argument("--output", required=True, type=pathlib.Path)
parser.add_argument("--neighbor", required=True, type=pathlib.Path)
args = parser.parse_args()
# A closed supervisor pipe means setup failed or the supervisor exited.
# Each process in the blocking fixtures can observe EOF independently.
if os.read(0, 1) != b"G":
    raise SystemExit(125)
if args.mode == "cancel":
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    if os.fork() == 0:
        os.setsid()
        print("detached-fixture-ready", flush=True)
    os.read(0, 1)
    raise SystemExit(125)
if args.mode == "timeout":
    os.read(0, 1)
    raise SystemExit(125)
if args.mode == "failure":
    raise SystemExit(1)
if args.mode == "neighbor":
    if args.neighbor.exists():
        raise SystemExit("Host path was exposed")
    try:
        (args.neighbor / "flowforge-isolation-probe").write_text("unexpected host write")
    except OSError:
        pass
    else:
        raise SystemExit("Host path accepted a write")
output = args.output
output.parent.mkdir(parents=True, exist_ok=True)
output.write_bytes(args.input.read_bytes() + b"\nfixture result\n")
pathlib.Path("flowforge-fixture-result").mkdir(exist_ok=True)
pathlib.Path("flowforge-fixture-result/deliverable.bin").write_bytes(b"\x00binary-fixture\x00")
"""


def _copy_verified(source: Path, destination: Path) -> None:
    if not source.is_file() or source.is_symlink():
        raise WorkspaceError(f"Isolated input must be a regular file: {source}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, destination)
    if (
        hashlib.sha256(source.read_bytes()).digest()
        != hashlib.sha256(destination.read_bytes()).digest()
    ):
        raise WorkspaceError("Verified input copy differs")


def prepare_run_workspace(
    context: RuntimeContext,
    *,
    task_id: str,
    attempt_id: str,
    spec: IsolatedRunSpec,
    pilot_root: Path,
) -> IsolatedRunWorkspace:
    if not context.workspace.is_dir():
        raise WorkspaceError("Project workspace does not exist")
    status = _git(context.workspace, "status", "--porcelain", "--untracked-files=all")
    if status:
        raise WorkspaceError("Project workspace is dirty; commit or reset before isolated run")
    if (context.workspace / ".gitmodules").exists():
        raise WorkspaceError("Isolated pilot does not support submodules")
    base_commit = _git(context.workspace, "rev-parse", "HEAD")
    if spec.expected_base_commit is not None and base_commit != spec.expected_base_commit:
        raise WorkspaceError("Project base revision differs from the isolated run policy")

    row = _task_row(context, task_id)
    task_file = _task_file(context, row)
    if task_file.stat().st_size > 16 * 1024 * 1024:
        raise WorkspaceError("Task input exceeds the isolated pilot limit")
    source_hash = hashlib.sha256(task_file.read_bytes()).hexdigest()
    if context.tasks_dir is not None and row.get("source_hash") != source_hash:
        raise WorkspaceError("Queued task source hash differs from the task file")

    run_root = pilot_root / "runs" / attempt_id
    if run_root.exists():
        raise WorkspaceError("Isolated run workspace already exists")
    worktree = run_root / "worktree"
    artifacts = run_root / "artifacts"
    inputs = run_root / "inputs"
    staging = run_root / "staging"
    scratch = run_root / "scratch"
    logs = run_root / "logs"
    run_root.mkdir(mode=0o700, parents=True)
    try:
        for path in (artifacts, inputs, staging, scratch, logs):
            path.mkdir(mode=0o700)
        _git(
            context.workspace,
            "clone",
            "--no-local",
            "--no-hardlinks",
            "--quiet",
            str(context.workspace),
            str(worktree),
        )
        git_dir = staging / "git"
        shutil.move(worktree / ".git", git_dir)
        (worktree / ".git").write_text("gitdir: /metadata/git\n", encoding="ascii")
        fixture = run_root / "flowforge-fixture.py"
        fixture.write_text(_fixture_script(), encoding="utf-8")
        fixture.chmod(0o500)
        input_path = inputs / "task.md"
        _copy_verified(task_file, input_path)
        if hashlib.sha256(input_path.read_bytes()).hexdigest() != source_hash:
            raise WorkspaceError("Task input changed during isolated preparation")
        local = IsolatedRunWorkspace(
            context,
            attempt_id,
            run_root,
            worktree,
            artifacts,
            staging,
            scratch,
            logs,
            fixture,
            base_commit,
            input_path,
        )
        for remote in run_workspace_git(local, "remote").splitlines():
            run_workspace_git(local, "remote", "remove", remote)
        run_workspace_git(
            local, "checkout", "--quiet", "-b", f"flowforge/run/{attempt_id}", base_commit
        )
        hooks = git_dir / "hooks"
        if hooks.exists():
            for hook in hooks.iterdir():
                if (
                    hook.is_file()
                    and not hook.is_symlink()
                    and (hook.stat().st_mode & stat.S_IXUSR)
                ):
                    hook.unlink()
        return local
    except BaseException:
        shutil.rmtree(run_root, ignore_errors=True)
        raise


def _task_row(context: RuntimeContext, task_id: str) -> dict[str, Any]:
    from flowforge_storage import read_tasks_jsonl

    for row in read_tasks_jsonl(context.tasks_file):
        if str(row.get("id")) == task_id:
            return row
    raise WorkspaceError(f"Task not found for isolated run: {task_id}")


def _task_file(context: RuntimeContext, row: dict[str, Any]) -> Path:
    from pipeline_runner import resolve_file

    if "task_file" not in row:
        raise WorkspaceError("Isolated task has no task_file")
    raw_path = Path(str(row["task_file"]))
    candidate = context.workspace / raw_path
    path = resolve_file(str(raw_path), context.workspace).resolve()
    if candidate.is_symlink():
        raise WorkspaceError("Isolated task source is a symbolic link")
    if context.tasks_dir is not None:
        source = context.tasks_dir.resolve()
        if not path.is_relative_to(source) or path.is_symlink():
            raise WorkspaceError("Isolated task source escapes the configured tree")
    elif not path.is_relative_to(context.workspace):
        raise WorkspaceError("Isolated task source is outside the workspace")
    if not path.is_file():
        raise WorkspaceError("Isolated task source is missing")
    return path


__all__ = [
    "FIXTURE_MODES",
    "IsolatedRunSpec",
    "IsolatedRunWorkspace",
    "PilotReservation",
    "WorkspaceError",
    "run_workspace_git",
    "prepare_run_workspace",
]
