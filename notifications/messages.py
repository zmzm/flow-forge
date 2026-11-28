"""Shared plain-text lifecycle messages for notification providers."""

from __future__ import annotations

from abc import abstractmethod
from typing import Any

from .base import Notifier

MAX_MESSAGE_CHARS = 2000
MAX_ERROR_CHARS = 500


def format_duration(seconds: float) -> str:
    seconds = max(0, int(round(seconds)))
    hours, rem = divmod(seconds, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}h {minutes:02d}m"
    if minutes:
        return f"{minutes}m {secs:02d}s"
    return f"{secs}s"


def task_line(task: dict[str, Any]) -> str:
    task_id = str(task.get("id") or "-")
    if task.get("project"):
        task_id = f"[{task['project']}] {task_id}"
    title = str(task.get("title") or "").strip()
    return f"{task_id} — {title}" if title else task_id


class LifecycleNotifier(Notifier):
    @abstractmethod
    def _send(self, body: str) -> None:
        raise NotImplementedError

    def task_started(self, task: dict[str, Any]) -> None:
        lines = ["🔵 FlowForge task started", f"Task: {task_line(task)}"]
        started_at = str(task.get("started_at") or "").strip()
        if started_at:
            lines.append(f"Started: {started_at}")
        self._send("\n".join(lines))

    def task_completed(self, task: dict[str, Any], result: dict[str, Any]) -> None:
        lines = ["🟢 FlowForge task completed", f"Task: {task_line(task)}"]
        if result.get("duration_sec") is not None:
            lines.append(f"Duration: {format_duration(float(result['duration_sec']))}")
        status = str(result.get("status") or "").strip()
        if status:
            lines.append(f"Status: {status}")
        self._send("\n".join(lines))

    def task_failed(self, task: dict[str, Any], error: dict[str, Any]) -> None:
        lines = ["🔴 FlowForge task failed", f"Task: {task_line(task)}"]
        stage = str(error.get("stage") or "").strip()
        if stage:
            lines.append(f"Stage: {stage}")
        if error.get("duration_sec") is not None:
            lines.append(f"Duration: {format_duration(float(error['duration_sec']))}")
        message = str(error.get("message") or "unknown error").strip()
        lines.append("Error:")
        lines.append(message[:MAX_ERROR_CHARS])
        log_path = str(error.get("log_path") or "").strip()
        if log_path:
            lines.append("Log:")
            lines.append(log_path)
        self._send("\n".join(lines))

    def run_completed(self, summary: dict[str, Any]) -> None:
        lines = ["🌙 FlowForge run finished"]
        if summary.get("project"):
            lines.append(f"Project: {summary['project']}")
        for item in summary.get("results", []):
            mark = "✅" if item.get("ok") else "❌"
            lines.append(f"{mark} {task_line(item)}")
        message = str(summary.get("message") or "").strip()
        if message:
            lines.append(message)
        lines.append(f"Completed: {summary.get('completed', 0)}")
        lines.append(f"Failed: {summary.get('failed', 0)}")
        if summary.get("duration_sec") is not None:
            lines.append(f"Duration: {format_duration(float(summary['duration_sec']))}")
        self._send("\n".join(lines))
