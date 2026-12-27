"""Read-only local FP-08 acceptance. A local receipt is never publication authority."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from flowforge_attempts import platform_run_ref, validated_runner_records
from flowforge_config import RuntimeContext, state_home
from flowforge_pool_identity import IdentityConflict, read_valid_identity, validate_binding
from flowforge_pool_models import IdentityBinding, TaskRef
from flowforge_review import current_receipt_digest, review_status
from flowforge_run_evidence import digest_mapping
from flowforge_storage import read_tasks_jsonl, validate_queue

Task = dict[str, Any]


def validate_attempt(task_id: str, entry: Task, binding: IdentityBinding | None) -> None:
    ref = entry["ref"]
    attempt = ref["attempt_id"]
    if entry.get("request_id") != ref["request_id"] or entry.get("attempt_id") != attempt:
        raise ValueError("Request or attempt mismatch")
    snapshot = entry.get("run_snapshot")
    if snapshot is None and entry.get("platform_run_ref") is None:
        return
    if binding is None:
        raise ValueError("Unbound run")
    run = platform_run_ref(entry, binding.task_ref(task_id))
    if not run or (snapshot is not None and snapshot["run"] != run.to_json()):
        raise ValueError("Run mismatch")
    if snapshot is not None:
        # The isolated runtime uses a state-home pilot directory, not the native logs dir.
        if not re.fullmatch(r"iso-[0-9a-f]{32}", attempt):
            raise ValueError("Invalid pilot attempt")
        root = state_home() / "isolated-pilot-v1" / "runs" / attempt
        if snapshot["run_root"] != str(root) or root.resolve() != root:
            raise ValueError("Pilot root outside this attempt")


def validate_scoped_queue(tasks: list[Task], binding: IdentityBinding | None) -> None:
    validate_queue(tasks)
    if any("platform_task_ref" in t or "platform_schema_version" in t for t in tasks):
        if binding is None or any(
            type(t.get("platform_schema_version")) is not int
            or t["platform_schema_version"] != 1
            or t.get("platform_task_ref") != binding.task_ref(t["id"]).to_json()
            for t in tasks
        ):
            raise ValueError("Incomplete or mismatched task identity")


@dataclass(frozen=True)
class LocalDecision:
    # Private paths, criteria, reasons and usernames must not reach sync reports.
    run_id: str
    task_revision: int
    result_fingerprint: str
    review_id: str
    decision_id: str
    receipt_fingerprint: str


def accepted_decision(context: RuntimeContext, task: TaskRef) -> LocalDecision | None:
    """Recheck the sealed pilot, current queue and independent operator decision."""
    try:
        binding = read_valid_identity(context)
        if binding is None or binding.task_ref(task.local_id) != task:
            return None
        validate_binding(context, binding)
        rows = read_tasks_jsonl(context.tasks_file)
        validate_scoped_queue(rows, binding)
        (row,) = (r for r in rows if r["id"] == task.local_id)
        if not row.get("history"):
            return None
        entry = row["history"][-1]
        if not entry.get("run_snapshot"):
            return None
        records = validated_runner_records(context, [row])
        validate_attempt(task.local_id, entry, binding)
        run = platform_run_ref(entry, task)
        if run is None or [
            e
            for _, e in records
            if e.get("request_id") == entry["request_id"]
            or e.get("platform_run_id") == entry.get("platform_run_id")
        ] != [entry]:
            return None
        status = review_status(context, task.local_id, expected_row=row, canonical_only=True)
        if status["state"] != "done":
            return None
        target = status["target"]
        review = status["reviews"][-1]
        decision = review["decision"]
        if (
            target["run"] != run.to_json()
            or review["verdict"] != "passed"
            or decision["action"] != "accept"
            or not isinstance(decision["actor"], str)
            or not decision["actor"].strip()
            or str(UUID(review["review_id"])) != review["review_id"]
            or sum(r["review_id"] == review["review_id"] for r in status["reviews"]) != 1
        ):
            return None
        receipt = current_receipt_digest(status["reviews"], review["decision_id"])
        return LocalDecision(
            str(run.run_id),
            target["task_revision"],
            target["fingerprint"],
            review["review_id"],
            review["decision_id"],
            digest_mapping({"review": receipt, "decision": decision}),
        )
    except (
        ValueError,
        KeyError,
        OSError,
        RuntimeError,
        TypeError,
        IndexError,
        AttributeError,
        OverflowError,
        IdentityConflict,
    ):
        return None
