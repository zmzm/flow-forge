"""Durable request/process metadata and read-only native attempt projections.

No queue, stage or checkpoint state is stored in a service record. Only native
attempt history can establish the task outcome for schema 2 records.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import signal
import threading
import time
from pathlib import Path

from flowforge_attempts import project_runner_history
from flowforge_config import RuntimeContext, resolve_context
from flowforge_execution import Execution, preflight
from flowforge_opencode import RunControl
from flowforge_storage import atomic_json, file_transaction, find_task_index, read_tasks_jsonl

RUN_ID = re.compile(r"execution-[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
IDENTIFIER = re.compile(r"[A-Za-z0-9_-]{1,100}")
PROCESS_STATES = {"accepted", "running", "exited", "interrupted", "unknown", "rejected"}


class Failure(Exception):
    def __init__(self, code: str, status: int = 400) -> None:
        super().__init__(code)
        self.code, self.status = code, status


def require(ok: object, code: str = "INVALID_INPUT", status: int = 400) -> None:
    if not ok:
        raise Failure(code, status)


def validate_request(payload: object, projects: set[str]) -> dict:
    if not isinstance(payload, dict):
        raise Failure("INVALID_INPUT")
    require(set(payload) == {"workflow", "input", "request_id"})
    require(payload["workflow"] == "task-execution", "WORKFLOW_NOT_ALLOWED", 403)
    require(isinstance(payload["request_id"], str) and UUID.fullmatch(payload["request_id"]))
    data = payload["input"]
    require(
        isinstance(data, dict)
        and {"project", "task_id", "task_sha256"}
        <= set(data)
        <= {"project", "task_id", "task_sha256", "fresh_session"}
    )
    require(
        isinstance(data["project"], str) and data["project"] in projects, "PROJECT_NOT_ALLOWED", 403
    )
    require(isinstance(data["task_id"], str) and IDENTIFIER.fullmatch(data["task_id"]))
    require(
        isinstance(data["task_sha256"], str) and re.fullmatch("[0-9a-f]{64}", data["task_sha256"])
    )
    require("fresh_session" not in data or type(data["fresh_session"]) is bool)
    return {**data, "fresh_session": data.get("fresh_session", False)}


def checked_task(context: RuntimeContext, data: dict) -> dict:
    rows = read_tasks_jsonl(context.tasks_file)
    index = find_task_index(rows, data["task_id"])
    if index is None:
        raise Failure("TASK_NOT_FOUND", 404)
    task = rows[index]
    source = (context.workspace / task["task_file"]).resolve()
    # Registered directory projects may keep task sources outside the workspace.
    root = context.tasks_dir.resolve() if context.tasks_dir else context.workspace
    require(source.is_relative_to(root), "TASK_OUTSIDE_PROJECT", 403)
    require(source.is_file(), "TASK_SOURCE_MISSING", 409)
    require(task.get("status") in ("todo", "failed"), "TASK_NOT_EXECUTABLE", 409)
    require(
        hashlib.sha256(source.read_bytes()).hexdigest() == data["task_sha256"],
        "TASK_CHANGED_REVIEW_AGAIN",
        409,
    )
    require(
        not data.get("fresh_session") or task.get("status") == "failed",
        "FRESH_SESSION_REQUIRES_FAILED_TASK",
        409,
    )
    return task


def input_fingerprint(context: RuntimeContext, task: dict) -> str:
    """Fence execution configuration changes between acceptance and worker claim."""
    value = {
        "workspace": str(context.workspace),
        "queue": str(context.tasks_file),
        "steps": context.steps(task),
        "agents": task.get("agents"),
        "run_steps": task.get("run_steps"),
        "task_file": task["task_file"],
    }
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def save_record(path: Path, record: dict) -> None:
    atomic_json(path, record)
    if os.getuid() == 0:
        os.chown(path, 1000, 1000)


def load_record(path: Path) -> dict:
    record = json.loads(path.read_text())
    require(
        isinstance(record, dict)
        and type(record.get("schema_version")) is int
        and record["schema_version"] in (1, 2)
        and RUN_ID.fullmatch(str(record.get("run_id", "")))
        and record.get("workflow") == "task-execution",
        "INVALID_EXECUTION_STATE",
        503,
    )
    if record["schema_version"] == 1:
        require(
            record.get("status") in ("RUNNING", "DONE", "FAILED")
            and record.get("project") == "mentory",
            "INVALID_EXECUTION_STATE",
            503,
        )
    else:
        require(
            record.get("process_status") in PROCESS_STATES
            and record.get("run_id") == "execution-" + str(record.get("request_id")),
            "INVALID_EXECUTION_STATE",
            503,
        )
        require(
            isinstance(record.get("native_queue"), str)
            and Path(record["native_queue"]).is_absolute(),
            "INVALID_EXECUTION_STATE",
            503,
        )
        validate_request(
            {
                "workflow": record["workflow"],
                "request_id": record["request_id"],
                "input": {
                    k: record[k] for k in ("project", "task_id", "task_sha256", "fresh_session")
                },
            },
            {record["project"]},
        )
    return record


def native_attempt(record: dict) -> dict | None:
    queue = Path(record["native_queue"])
    rows = read_tasks_jsonl(queue)
    index = find_task_index(rows, record["task_id"])
    if index is None:
        return None
    row = rows[index]
    for attempt in reversed(row.get("history", [])):
        if "runner_schema_version" in attempt:
            projection = project_runner_history(
                attempt, queue=queue, task_id=record["task_id"], request_id=record["request_id"]
            )
            if projection is not None:
                if not projection["terminal"] and row.get("attempt_id") == projection["attempt_id"]:
                    projection["status"] = row.get("status")
                return projection
            continue
        if attempt.get("request_id") == record["request_id"]:
            return {**attempt, "terminal": True}
    if row.get("execution_request_id") == record["request_id"]:
        # A current row without finalized history proves an attempt began, but
        # cannot establish a terminal result (e.g. killed during final persistence).
        return {
            "attempt_id": row.get("attempt_id"),
            "session_id": row.get("session_id"),
            "status": row.get("status"),
            "terminal": False,
        }
    return None


def project_record(record: dict) -> dict:
    if record["schema_version"] == 1:
        if record["status"] == "RUNNING":
            return {
                **record,
                "status": "FAILED",
                "legacy_status": "RUNNING",
                "process_status": "unknown",
                "outcome_known": False,
                "error": "LEGACY_EXECUTION_REVIEW_REQUIRED",
            }
        return {**record, "legacy": True}
    value = {
        k: record[k]
        for k in (
            "schema_version",
            "run_id",
            "workflow",
            "project",
            "task_id",
            "process_status",
            "started_at",
        )
    }
    value.update(
        success=True,
        status="RUNNING",
        completed=0,
        failed=0,
        outputs={},
        outcome_known=False,
        error=record.get("error"),
    )
    attempt = native_attempt(record)
    if attempt:
        value["diagnostics"] = {}
        for key, pattern in (
            ("attempt_id", r"[A-Za-z0-9_-]{1,200}"),
            ("session_id", r"ses[_-][A-Za-z0-9_-]{1,96}"),
        ):
            identifier = attempt.get(key)
            if isinstance(identifier, str) and re.fullmatch(pattern, identifier):
                value["diagnostics"][key] = identifier
        value["task_status"] = attempt.get("status")
        if "run" in attempt:
            value["diagnostics"].update(
                platform_run=attempt["run"], native_outcome=attempt["outcome"]
            )
        if attempt["terminal"]:
            ok = attempt.get("ok") is True
            value.update(
                status="DONE" if ok else "FAILED",
                completed=int(ok),
                failed=int(not ok),
                outcome_known=True,
                error=None if ok else "EXECUTION_PIPELINE_FAILED",
            )
            if not ok:
                value["diagnostics"].update(
                    terminal_category="pipeline_failed",
                    summary="Native attempt failed; review before retrying.",
                )
                stage = attempt.get("stage_id")
                if isinstance(stage, str) and IDENTIFIER.fullmatch(stage):
                    value["diagnostics"]["failed_stage"] = stage
            return value
    if record["process_status"] in {"exited", "interrupted", "unknown", "rejected"}:
        value.update(status="FAILED", error=record.get("error") or "EXECUTION_OUTCOME_UNKNOWN")
    return value


def configure_native(context) -> None:
    if os.environ.get("FLOWFORGE_EXECUTION_SERENA") == "true":
        os.environ["OPENCODE_CONFIG_CONTENT"] = json.dumps(
            {
                "autoupdate": False,
                "provider": {
                    "zai-coding-plan": {
                        "options": {
                            "apiKey": "{env:GLM_API_KEY}",
                            "baseURL": "https://api.z.ai/api/coding/paas/v4",
                        }
                    }
                },
                "mcp": {
                    "serena": {
                        "type": "local",
                        "enabled": True,
                        "command": [
                            "uvx",
                            "--from",
                            "git+https://github.com/oraios/serena",
                            "serena",
                            "start-mcp-server",
                            "--enable-web-dashboard=false",
                            "--project",
                            str(context.workspace),
                        ],
                    }
                },
            }
        )


def run_record(path: Path) -> int:
    """One native execution; service metadata never determines its task outcome."""
    with file_transaction(path):
        record = load_record(path)
        require(
            record["schema_version"] == 2
            and record["process_status"] == "accepted"
            and not record.get("worker_claimed"),
            "EXECUTION_ALREADY_CLAIMED",
            409,
        )
        record.update(worker_claimed=True, process_status="running", worker_pid=os.getpid())
        save_record(path, record)
    control = RunControl()
    old_handler = None
    lease = None
    error_code = None
    process_status = "exited"
    try:
        context = resolve_context(record["project"])
        lease = Execution.open(context)
        if lease is None:
            raise Failure("WORKFLOW_BUSY", 409)
        task = checked_task(context, record)
        require(
            input_fingerprint(context, task) == record["input_fingerprint"],
            "TASK_CHANGED_REVIEW_AGAIN",
            409,
        )
        require(
            preflight(context, record["task_id"], comprehensive=False)["ok"],
            "EXECUTION_PREFLIGHT_FAILED",
            409,
        )
        if threading.current_thread() is threading.main_thread():
            old_handler = signal.signal(
                signal.SIGTERM,
                lambda *_: threading.Thread(target=control.request_stop, daemon=True).start(),
            )
        configure_native(context)
        lease.run_task(
            record["task_id"],
            control=control,
            fresh_session=record["fresh_session"],
            request_id=record["request_id"],
        )
    except Exception as error:
        # Provider exception text, paths and payloads stay inside native logs.
        error_code = error.code if isinstance(error, Failure) else "EXECUTION_WORKER_EXCEPTION"
        if isinstance(error, Failure):
            process_status = "rejected"
    finally:
        try:
            if lease is not None:
                lease.close()
        finally:
            if old_handler is not None:
                signal.signal(signal.SIGTERM, old_handler)
            with file_transaction(path):
                record = load_record(path)
                record.update(
                    process_status=process_status, error=error_code, finished_at=time.time()
                )
                save_record(path, record)
    return 0 if project_record(record)["status"] == "DONE" else 1
