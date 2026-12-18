"""FP-08 local operator decisions on sealed, offline FP-07 attempts."""

from __future__ import annotations

import hashlib
import json
import os
import pwd
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from flowforge_attempts import project_runner_history
from flowforge_config import RuntimeContext, state_home
from flowforge_execution import Execution
from flowforge_isolated import _reservation_root, require_current_profile
from flowforge_pool_identity import read_valid_identity
from flowforge_pool_models import RunRef
from flowforge_run_evidence import digest_mapping, read_regular, verify_result
from flowforge_run_workspace import IsolatedRunSpec, PilotReservation, _task_file, _task_row
from flowforge_storage import atomic_json

TTL = 7 * 86400
MAX_REPAIRS = 2
Record = dict[str, Any]


def _criteria(path: Path) -> Record:
    value = json.loads(read_regular(path))
    if (
        not isinstance(value, dict)
        or set(value) != {"schema_version", "artifacts"}
        or value["schema_version"] != 1
    ):
        raise ValueError("Expected schema_version 1 and artifact criteria")
    artifacts = value["artifacts"]
    if not isinstance(artifacts, dict) or not artifacts:
        raise ValueError("Expected artifact names and SHA-256 digests")
    for name, digest in artifacts.items():
        if Path(name).name != name or not (name.startswith("output-") or name == "result.patch"):
            raise ValueError("Expected a sealed output or result.patch")
        if (
            not isinstance(digest, str)
            or len(digest) != 64
            or any(c not in "0123456789abcdef" for c in digest)
        ):
            raise ValueError("Expected lowercase SHA-256 digest")
    return value


def _target(
    context: RuntimeContext, task_id: str, *, expected_row: Record | None = None
) -> tuple[Record, Record]:
    binding = read_valid_identity(context)
    if binding is None:
        raise ValueError("Review requires a registered project identity")
    row = _task_row(context, task_id)
    if expected_row is not None and row != expected_row:
        raise ValueError("Task changed after snapshot validation")
    if (
        row.get("status") == "running"
        or row.get("source_changed")
        or row.get("source_missing")
        or not row.get("history")
    ):
        raise ValueError("No current successful result")
    entry = row["history"][-1]
    snapshot = entry.get("run_snapshot")
    evidence = entry.get("result_evidence")
    if not isinstance(snapshot, dict) or not verify_result(evidence, snapshot):
        raise ValueError("Missing or invalid isolated evidence")
    require_current_profile(context, row, snapshot)
    projection = project_runner_history(
        entry, queue=context.tasks_file, task_id=task_id, request_id=entry["request_id"]
    )
    task = binding.task_ref(task_id)
    if (
        not projection
        or not projection["terminal"]
        or not projection["ok"]
        or snapshot["run"]["task"] != task.to_json()
    ):
        raise ValueError("Expected successful native history for this task")
    if (
        snapshot["task_revision"] != task_revision(row)
        or hashlib.sha256(read_regular(_task_file(context, row))).hexdigest()
        != snapshot["input_sha256"]
    ):
        raise ValueError("Task input or revision changed")
    target = {
        "run": snapshot["run"],
        "request_id": entry["request_id"],
        "task_revision": snapshot["task_revision"],
        "fingerprint": evidence["implementation_fingerprint"],
        "base": snapshot["base_revision"],
    }
    return target, entry


def task_revision(row: Record) -> int:
    from flowforge_pool_migration import TaskPolicy
    from flowforge_runner_config import decode_task_platform_policy

    pool = decode_task_platform_policy(row).pool
    if pool is None:
        return 1
    policy = TaskPolicy.from_json(pool)
    return policy.revision


def _store(
    context: RuntimeContext, task_id: str, *, canonical_only: bool = False
) -> tuple[Path, Record]:
    binding = read_valid_identity(context)
    if binding is None:
        raise ValueError("Project identity unavailable")
    task = binding.task_ref(task_id).to_json()
    path = state_home() / "review-v1" / (digest_mapping(task) + ".json")
    if canonical_only and path.resolve() != path:
        raise ValueError("Unexpected review store location")
    if path.resolve().is_relative_to(context.workspace):
        raise ValueError("Review authority must be outside the workspace")
    if not path.exists():
        return path, {"schema_version": 1, "task": task, "reviews": []}
    data = json.loads(read_regular(path))
    if (
        not isinstance(data, dict)
        or data.get("schema_version") != 1
        or data.get("task") != task
        or not isinstance(data.get("reviews"), list)
    ):
        raise ValueError("Invalid review history")
    return path, data


def recorded_review(
    context: RuntimeContext, task_id: str, target: Record
) -> tuple[str, str] | None:
    """Historical receipt only; never follow criteria paths or infer acceptance."""
    _, data = _store(context, task_id, canonical_only=True)
    for record in reversed(data["reviews"]):
        if record["target"] != target:
            continue
        implementation = RunRef.from_json(target["run"])
        reviewer = RunRef.from_json(record["reviewer_run"])
        if reviewer == implementation or reviewer.task != implementation.task:
            raise ValueError("Mismatched reviewer identity")
        key = str(UUID(record["review_id"]))
        verdict = record["verdict"]
        if key != record["review_id"] or verdict not in {
            "running",
            "passed",
            "changes_requested",
            "inconclusive",
        }:
            raise ValueError("Invalid review receipt")
        return key, verdict
    return None


def _save(path: Path, data: Record) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    atomic_json(path, data)


def _check(payload: Record) -> Record:
    """Fixed reviewer process. Never execute commands or interpret instructions from artifacts."""
    evidence = payload["evidence"]
    snapshot = payload["snapshot"]
    if not verify_result(evidence, snapshot):
        raise ValueError("Bundle failed verification")
    manifest = Path(evidence["manifest"])
    files = json.loads(read_regular(manifest))["artifact_digests"]
    checks = []
    for name, expected in payload["criteria"]["artifacts"].items():
        actual = (
            hashlib.sha256(read_regular(manifest.parent / name)).hexdigest()
            if name in files
            else None
        )
        checks.append(
            {"artifact": name, "expected": expected, "actual": actual, "passed": actual == expected}
        )
    findings = [item for item in checks if not item["passed"]]
    return {
        "binding": digest_mapping(payload),
        "checks": checks,
        "findings": findings,
        "verdict": "changes_requested" if findings else "passed",
    }


def _run(payload: Record) -> Record:
    result = subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            "import sys, json\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "from flowforge_review import _check\n"
            "print(json.dumps(_check(json.load(sys.stdin))))",
            str(Path(__file__).resolve().parent),
        ],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        timeout=60,
        check=True,
        env={},
    )
    output = json.loads(result.stdout)
    if output != _check(payload):
        raise ValueError("Reviewer did not produce the expected independent evidence")
    return output


def _payload(review: Record, entry: Record, rules: Record) -> Record:
    return {
        "review_id": review["review_id"],
        "reviewer_run": review["reviewer_run"],
        "session_id": review["session_id"],
        "criteria": rules,
        "snapshot": entry["run_snapshot"],
        "evidence": entry["result_evidence"],
    }


def _current(review: Record, target: Record) -> bool:
    return (
        review["target"] == target
        and digest_mapping(_criteria(Path(review["criteria_path"]))) == review["criteria_digest"]
    )


def _owner(context: RuntimeContext, task_id: str, key: str) -> dict[str, str]:
    return {
        "kind": "reviewer",
        "workspace": str(context.workspace),
        "queue": str(context.tasks_file),
        "task_id": task_id,
        "request_id": key,
    }


def start_review(
    context: RuntimeContext, task_id: str, request_id: str, criteria: Path, key: str
) -> Record:
    if str(UUID(key)) != key:
        raise ValueError("Use a canonical review UUID")
    criteria = criteria.absolute()
    rules = _criteria(criteria)
    spec = {
        "request_id": request_id,
        "criteria_path": str(criteria),
        "criteria_digest": digest_mapping(rules),
    }
    _, data = _store(context, task_id)
    for old in data["reviews"]:
        if old["review_id"] == key:
            if old["spec"] != spec:
                raise ValueError("Review key conflict")
            return old
    permit = PilotReservation.acquire(_reservation_root(), owner=_owner(context, task_id, key))
    phase = "terminal"
    try:
        with _lease(context):
            path, data = _store(context, task_id)
            target, entry = _target(context, task_id)
            if target["request_id"] != request_id:
                raise ValueError("Target request is stale")
            for old in data["reviews"]:
                if old["review_id"] == key:
                    if old["spec"] != spec:
                        raise ValueError("Review key conflict")
                    return old
            if data["reviews"]:
                latest = data["reviews"][-1]
                if latest["target"] == target:
                    if latest.get("decision") or latest["verdict"] in {
                        "running",
                        "changes_requested",
                    }:
                        raise ValueError("Resolve the existing review before starting another")
                    if latest["verdict"] == "passed" and time.time() < latest["expires_at"]:
                        if _current(latest, target):
                            raise ValueError("A decision is already pending for this result")
            reviewer = RunRef(RunRef.from_json(target["run"]).task, uuid4())
            claim: Record = {
                "review_id": key,
                "reviewer_run": reviewer.to_json(),
                "session_id": str(uuid4()),
                "target": target,
                "spec": spec,
                **spec,
                "verdict": "running",
                "started_at": time.time(),
            }
            data["reviews"].append(claim)
            _save(path, data)
            phase = "unknown"
            payload = _payload(claim, entry, rules)
            try:
                output = _run(payload)
                if not _current(claim, _target(context, task_id)[0]):
                    raise ValueError("Target changed during review")
                claim.update(output)
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                claim.update(verdict="inconclusive", findings=[type(exc).__name__])
            claim["finished_at"] = time.time()
            if claim["verdict"] == "passed":
                claim["decision_id"] = str(uuid4())
                claim["expires_at"] = claim["finished_at"] + TTL
            _save(path, data)
            phase = "terminal"
            return claim
    finally:
        permit.release(phase)


def _lease(context: RuntimeContext) -> Execution:
    lease = Execution.open(context)
    if lease is None:
        raise ValueError("Execution busy")
    return lease


def reconcile_review(context: RuntimeContext, task_id: str, key: str) -> Record:
    permit = PilotReservation.acquire(
        _reservation_root(), owner=_owner(context, task_id, key), reconcile=True
    )
    phase = "unknown"
    try:
        with _lease(context):
            path, data = _store(context, task_id)
            for review in data["reviews"]:
                if review["review_id"] == key and review["verdict"] == "running":
                    review.update(
                        verdict="inconclusive", finished_at=time.time(), findings=["interrupted"]
                    )
                    _save(path, data)
                    phase = "terminal"
                    return review
            phase = "terminal"
            return {"status": "no_unfinished_review"}
    finally:
        permit.release(phase)


def _count(row: Record, revision: int) -> int:
    return sum(
        1
        for entry in row.get("history", [])
        if (snap := entry.get("run_snapshot"))
        and snap.get("kind") == "repair"
        and snap["task_revision"] == revision
    )


def review_status(
    context: RuntimeContext,
    task_id: str,
    *,
    expected_row: Record | None = None,
    canonical_only: bool = False,
) -> Record:
    _, data = _store(context, task_id, canonical_only=canonical_only)
    row = _task_row(context, task_id)
    count = _count(row, task_revision(row))
    result: Record = {
        "reviews": data["reviews"],
        "repairs_started": count,
        "state": "review",
        "action": "review",
    }
    try:
        target, entry = _target(context, task_id, expected_row=expected_row)
        result["target"] = target
        if not data["reviews"]:
            return result
        review = data["reviews"][-1]
        if review["target"] != target:
            return result
        if not _current(review, target):
            return {**result, "action": "stale"}
        if review["verdict"] in {"passed", "changes_requested"}:
            rules = _criteria(Path(review["criteria_path"]))
            reviewer = RunRef.from_json(review["reviewer_run"])
            implementation = RunRef.from_json(target["run"])
            expected = _check(_payload(review, entry, rules))
            if (
                reviewer == implementation
                or reviewer.task != implementation.task
                or any(review.get(k) != v for k, v in expected.items())
            ):
                raise ValueError("Invalid review evidence")
        if review["verdict"] == "passed":
            if review["expires_at"] != review["finished_at"] + TTL:
                raise ValueError("Invalid decision window")
            if "decision" in review:
                issued = review["decision"]["issued_at"]
                if not review["finished_at"] <= issued < review["expires_at"]:
                    raise ValueError("Decision outside its allowed window")
    except (ValueError, OSError, RuntimeError, KeyError, TypeError):
        return {**result, "state": "blocked", "action": "verify_result"}
    verdict = review["verdict"]
    decision = review.get("decision", {}).get("action")
    if decision == "reject":
        result.update(state="blocked", action="rejected")
    elif decision == "return" or verdict == "changes_requested":
        if count >= MAX_REPAIRS:
            result.update(state="blocked", action="repair_limit")
        else:
            result.update(action="repair", repair_id=review["review_id"])
    elif verdict == "passed":
        if decision == "accept":
            result.update(state="done", action=None)
        elif review["finished_at"] <= time.time() < review["expires_at"]:
            result.update(action="decide", decision_id=review["decision_id"])
        else:
            result.update(action="renew_review")
    elif verdict == "running":
        result.update(action="reconcile")
    return result


def current_receipt_digest(reviews: list[Record], decision_id: str) -> str:
    """Bind the opportunity, not a later decision, and reject ambiguous receipts."""
    if not isinstance(decision_id, str) or str(UUID(decision_id)) != decision_id:
        raise ValueError("Invalid decision identifier")
    matches = [r for r in reviews if r.get("decision_id") == decision_id]
    if len(matches) != 1 or matches[0] is not reviews[-1]:
        raise ValueError("Ambiguous or stale decision identifier")
    return digest_mapping({k: v for k, v in matches[0].items() if k != "decision"})


@dataclass(frozen=True)
class DecisionPin:
    target_digest: str
    receipt_digest: str
    read_selected_row: Callable[[], Record]


def decide(
    context: RuntimeContext,
    task_id: str,
    decision_id: str,
    action: str,
    reason: str = "",
    *,
    pin: DecisionPin | None = None,
) -> Record:
    if action not in {"accept", "return", "reject"} or (action != "accept" and not reason.strip()):
        raise ValueError("Return and rejection require a reason")
    with _lease(context):
        # A retained TUI selection is not authority: verify it under the same lease
        # as the write, including the idempotent (already decided) branch.
        row = pin.read_selected_row() if pin is not None else None
        path, data = _store(context, task_id, canonical_only=pin is not None)
        checked = (
            review_status(context, task_id, expected_row=row, canonical_only=True)
            if pin is not None
            else None
        )
        if pin is not None and (
            checked is None
            or not checked.get("target")
            or digest_mapping(checked["target"]) != pin.target_digest
            or current_receipt_digest(data["reviews"], decision_id) != pin.receipt_digest
            or current_receipt_digest(checked["reviews"], decision_id) != pin.receipt_digest
            or not (checked.get("action") == "decide" or checked.get("state") == "done")
        ):
            raise ValueError("Selected decision is no longer current")
        decision = {"action": action, "reason": reason, "actor": pwd.getpwuid(os.getuid()).pw_name}
        for review in data["reviews"]:
            if review.get("decision_id") != decision_id:
                continue
            if "decision" in review:
                if any(review["decision"][k] != v for k, v in decision.items()):
                    raise ValueError("Conflicting decision")
                return review
            status = checked if checked is not None else review_status(context, task_id)
            if status.get("decision_id") != decision_id or status["action"] != "decide":
                raise ValueError("Stale, expired or superseded decision")
            issued = time.time()
            if not review["finished_at"] <= issued < review["expires_at"]:
                raise ValueError("Decision time outside the allowed window")
            review["decision"] = {**decision, "issued_at": issued}
            _save(path, data)
            return review
        raise ValueError("Decision not found")


def repair_input(context: RuntimeContext, task_id: str, key: str) -> Record:
    status = review_status(context, task_id)
    if status.get("repair_id") != key:
        raise ValueError("Repair requires a current return or findings and remaining allowance")
    review = status["reviews"][-1]
    return {
        "parent_run": review["target"]["run"],
        "parent_fingerprint": review["target"]["fingerprint"],
        "review_id": key,
        "findings": review["findings"],
        "reason": review.get("decision", {}).get("reason"),
    }


def start_repair(context: RuntimeContext, task_id: str, key: str) -> Record:
    _, data = _store(context, task_id)
    for review in data["reviews"]:
        if review["review_id"] == key:
            target = review["target"]
            return Execution.run_isolated(
                context,
                IsolatedRunSpec(
                    task_id,
                    expected_base_commit=target["base"],
                    expected_revision=target["task_revision"],
                    expected_task=RunRef.from_json(target["run"]).task,
                    request_id=key,
                    repair_review=key,
                ),
            )
    raise ValueError("Unknown repair request")
