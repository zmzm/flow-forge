"""Isolated native attempt records for offline navigation tests."""

from uuid import uuid4

from flowforge_pool_models import RunRef


def cancelled_attempt(context, binding, state, task_id):
    attempt = "iso-" + uuid4().hex
    request = str(uuid4())
    run = RunRef(binding.task_ref(task_id), uuid4())
    root = state / "isolated-pilot-v1" / "runs" / attempt
    return {
        "runner_schema_version": 1,
        "ref": {
            "task_id": task_id,
            "attempt_id": attempt,
            "request_id": request,
            "workspace": str(context.workspace),
            "queue": str(context.tasks_file),
        },
        "phase": "terminal",
        "outcome": "cancelled",
        "dispatch_proven_absent": True,
        "steps": [],
        "reconciliation_receipts": [],
        "attempt_id": attempt,
        "request_id": request,
        "platform_run_id": str(run.run_id),
        "run_snapshot": {
            "schema_version": 1,
            "attempt_id": attempt,
            "request_id": request,
            "run": run.to_json(),
            "run_root": str(root),
            "worktree": str(root / "worktree"),
        },
        "log_path": "secret-from-log",
    }
