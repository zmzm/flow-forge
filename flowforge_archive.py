"""Read a bounded, identified FlowForge task log; never search for a likely file."""

from __future__ import annotations

import json
import math
import os
import re
import stat
from pathlib import Path
from typing import Any

TAIL_BYTES = 16 * 1024
TAIL_LINES = 100
_SAFE_NAME = re.compile(r"[A-Za-z0-9._:/-]{1,160}")


def _tail(root: Path, task_id: str, attempt: str, reference: str) -> tuple[str, bool]:
    task_suffix = re.sub(r"[^A-Za-z0-9_-]", "_", task_id)
    if not task_id or len(task_id) > 160 or not task_id.isprintable():
        raise ValueError("Invalid task")
    if not re.fullmatch(r"[0-9]{8}_[0-9]{6}_[a-f0-9]{32}_" + re.escape(task_suffix), attempt):
        raise ValueError("Not a pipeline log ID")
    name = attempt + ".log"
    if not root.is_absolute() or ".." in root.parts or reference not in (name, str(root / name)):
        raise ValueError("Not a direct, recorded log")
    # Open components and file relative to pinned descriptors. A rename or symlink
    # swap cannot redirect a subsequent open; nonblocking open cannot wait on a FIFO.
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    directory = os.open(root.anchor, flags)
    try:
        for part in root.parts[1:]:
            child = os.open(part, flags, dir_fd=directory)
            os.close(directory)
            directory = child
        if not stat.S_ISREG(os.stat(name, dir_fd=directory, follow_symlinks=False).st_mode):
            raise ValueError("Not a regular file")
        fd = os.open(
            name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOCTTY, dir_fd=directory
        )
        try:
            meta = os.fstat(fd)
            if not stat.S_ISREG(meta.st_mode) or meta.st_nlink != 1:
                raise ValueError("Not an ordinary project log")
            header = f"Task {task_id}, attempt {attempt}\n".encode()
            if os.pread(fd, len(header), 0) != header:
                raise ValueError("Task/attempt header mismatch")
            start = max(0, meta.st_size - TAIL_BYTES)
            data = os.pread(fd, TAIL_BYTES, start)
            if start:
                data = data.partition(b"\n")[2]  # never render a partial leading record
        finally:
            os.close(fd)
    finally:
        os.close(directory)
    lines = data.decode("utf-8", "replace").split("\n")
    return "\n".join(lines[-TAIL_LINES:]), bool(start or len(lines) > TAIL_LINES)


def _metrics(text: str, sessions: set[str]) -> str:
    """Last explicit observations in the displayed tail, not whole-run totals."""
    usage = model = "not recorded in displayed events"
    for line in text.split("\n"):
        if not line.startswith("{"):
            continue
        try:
            event = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if not isinstance(event, dict):
            continue
        part = event.get("part")
        sid = event.get("sessionID")
        if (
            event.get("type") == "step_finish"
            and isinstance(part, dict)
            and part.get("type") == "step-finish"
            and isinstance(sid, str)
            and sid in sessions
            and part.get("sessionID") == sid
        ):
            tokens = part.get("tokens")
            if isinstance(tokens, dict):
                counts = []
                for key in ("total", "input", "output", "reasoning"):
                    n = tokens.get(key)
                    if type(n) is int and 0 <= n < 2**63:
                        counts.append(f"{key}={n}")
                if counts:
                    usage = ", ".join(counts)
        properties = event.get("properties")
        info = properties.get("info") if isinstance(properties, dict) else None
        if (
            event.get("type") == "message.updated"
            and isinstance(info, dict)
            and info.get("role") == "assistant"
            and isinstance(info.get("sessionID"), str)
            and info["sessionID"] in sessions
        ):
            mid = info.get("modelID")
            if isinstance(mid, str) and _SAFE_NAME.fullmatch(mid):
                model = mid
    return f"Last reported step tokens: {usage}\nLast reported model: {model}"


def archived_log(
    root: Path, task_id: str, attempt: object, reference: object, duration: Any, sessions: set[str]
) -> str:
    if not isinstance(attempt, str) or not isinstance(reference, str):
        return "No saved log is bound to this task/attempt."
    measured = (
        f"{duration:.2f} s"
        if type(duration) in (float, int) and 0 <= duration < 1e18 and math.isfinite(duration)
        else "not recorded"
    )
    try:
        text, truncated = _tail(root, task_id, attempt, reference)
    except FileNotFoundError:
        return f"Saved log is missing. Recorded run duration: {measured}."
    except (OSError, ValueError):
        return "Saved log unavailable: unreadable or ownership could not be verified."
    # Display as literal Text, not markup. Strip terminal/format controls, including
    # C1 CSI, OSC control bytes, bidi overrides and CR; preserve only LF layout.
    clean = "".join(c if c == "\n" or c.isprintable() else " " for c in text)
    scope = "bounded tail" if truncated else "recorded log"
    return (
        f"Attempt: {attempt}\nRecorded run duration: {measured}\n{_metrics(text, sessions)}\n\n"
        f"Saved log ({scope}; up to {TAIL_LINES} lines, {TAIL_BYTES // 1024} KiB)\n"
        + (clean or "[No complete lines in the bounded tail.]")
    )
