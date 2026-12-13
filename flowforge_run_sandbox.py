from __future__ import annotations

import shutil
from collections.abc import Sequence
from pathlib import Path

from flowforge_run_workspace import IsolatedRunWorkspace

BWRAP = "/usr/bin/bwrap"


def build_sandbox_command(
    workspace: IsolatedRunWorkspace, argv: Sequence[str], *, info_fd: int, remaining_input: Path
) -> tuple[str, ...]:
    """Build the fixed offline Bubblewrap mount layout for a prepared attempt."""
    if not argv:
        raise ValueError("A sandbox command is required")
    command: list[str] = [
        BWRAP,
        "--unshare-all",
        "--unshare-user",
        "--disable-userns",
        "--info-fd",
        str(info_fd),
        "--cap-drop",
        "ALL",
        "--die-with-parent",
        "--ro-bind",
        "/usr",
        "/usr",
        "--ro-bind-try",
        "/lib",
        "/lib",
        "--ro-bind-try",
        "/lib64",
        "/lib64",
        "--proc",
        "/proc",
        "--dev",
        "/dev",
        "--tmpfs",
        "/tmp",
        "--ro-bind",
        str(workspace.fixture),
        "/opt/flowforge/fixture.py",
        "--ro-bind",
        str(workspace.staging / "git"),
        "/metadata/git",
        "--ro-bind",
        str(remaining_input),
        f"/run/input/{remaining_input.name}",
        "--bind",
        str(workspace.worktree),
        "/workspace",
        "--bind",
        str(workspace.artifacts),
        "/artifacts",
        "--bind",
        str(workspace.scratch),
        "/scratch",
        "--chdir",
        "/workspace",
        "--clearenv",
        "--setenv",
        "PATH",
        "/usr/bin:/bin",
        "--setenv",
        "HOME",
        "/tmp",
        "--setenv",
        "GIT_CONFIG_NOSYSTEM",
        "1",
        "--setenv",
        "GIT_CONFIG_GLOBAL",
        "/dev/null",
        "--",
        *argv,
    ]
    return tuple(command)


def sandbox_backend_available() -> tuple[bool, str | None]:
    if not shutil.which(BWRAP):
        return False, "Bubblewrap is unavailable at /usr/bin/bwrap"
    return True, None


__all__ = ["BWRAP", "build_sandbox_command", "sandbox_backend_available"]
