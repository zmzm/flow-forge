"""Durable adapter admission, separate from task progress and native dispatch.

Every mutation requires the canonical execution lease. The queue owns history;
its workspace guard is only a durable dispatch barrier and history locator.
No function here starts a runner or acts on a recorded PID.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from flowforge_config import RuntimeContext
from flowforge_pool_models import RunRef, TaskRef
from flowforge_runners import AttemptRef, RunnerEvent, RunnerRequest, RunnerResult
from flowforge_storage import (
    ExecutionLocks,
    atomic_json,
    read_tasks_jsonl,
    recover_stale_running_tasks,
    require_queue_writable,
    upsert_runner_history,
    validate_queue_rows_for_write,
)

TERMINAL = frozenset({"succeeded", "failed", "cancelled", "timed_out"})


def workspace_guard_path(context: RuntimeContext) -> Path:
    """Pure lookup: aliases and project/state overrides share one durable root."""
    digest = hashlib.sha256(os.fsencode(context.workspace.resolve())).hexdigest()
    return Path.home() / ".local/state/flowforge/coordination/v1" / f"workspace-{digest}.json"


def _ref(ref: AttemptRef) -> dict[str, Any]:
    return {
        "workspace": ref.workspace,
        "queue": ref.queue,
        "task_id": ref.task_id,
        "attempt_id": ref.attempt_id,
        "request_id": ref.request_id,
    }


def _check(context: RuntimeContext, ref: AttemptRef, lease: ExecutionLocks) -> None:
    lease.assert_held(context)
    if (
        ref.workspace != str(context.workspace.resolve())
        or ref.queue != str(context.tasks_file.resolve())
        or not ref.task_id
        or not ref.attempt_id
    ):
        raise ValueError("Runner attempt belongs to another workspace or queue")


def _native_id(value: object, *, optional: bool = False) -> bool:
    return (optional and value is None) or (
        isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.:/-]{1,1024}", value) is not None
    )


def _session_valid(value: Any, workspace: str, runner: str) -> bool:
    return isinstance(value, dict) and (
        value.get("workspace") == workspace
        and value.get("runner") == runner
        and _native_id(value.get("native_id"))
        and "turn_id" in value
        and _native_id(value["turn_id"], optional=True)
        and set(value) == {"workspace", "runner", "native_id", "turn_id"}
    )


def _result_valid(result: Any, workspace: str, runner: str) -> bool:
    return isinstance(result, dict) and (
        isinstance(result.get("outcome"), str)
        and result["outcome"] in TERMINAL | {"unknown"}
        and type(result.get("cleanup_confirmed")) is bool
        and "return_code" in result
        and (result["return_code"] is None or type(result["return_code"]) is int)
        and "error_category" in result
        and (result["error_category"] is None or isinstance(result["error_category"], str))
        and "session" in result
        and (result["session"] is None or _session_valid(result["session"], workspace, runner))
        and set(result)
        == {"outcome", "cleanup_confirmed", "return_code", "error_category", "session"}
    )


def _validate_record(record: dict[str, Any]) -> None:
    """Reject corrupt evidence before it can grant terminal/replay privileges."""
    ref = record["ref"]
    platform_run_id = record.get("platform_run_id")
    if platform_run_id is not None:
        if not isinstance(platform_run_id, str):
            raise ValueError("platform_run_id must be a canonical UUID string")
        try:
            parsed = uuid.UUID(platform_run_id)
        except ValueError as error:
            raise ValueError("platform_run_id must be a canonical UUID string") from error
        if str(parsed) != platform_run_id:
            raise ValueError("platform_run_id must be a canonical UUID string")
    isolated = record.get("run_snapshot")
    runtime_workspace = ref["workspace"]
    if isolated is not None:
        run = RunRef.from_json(isolated["run"])
        runtime_workspace = isolated["worktree"]
        if (
            isolated.get("schema_version") != 1
            or isolated["attempt_id"] != ref["attempt_id"]
            or isolated["request_id"] != ref["request_id"]
            or run.task.local_id != ref["task_id"]
            or str(run.run_id) != platform_run_id
            or not Path(isolated["run_root"]).is_absolute()
            or runtime_workspace != str(Path(isolated["run_root"]) / "worktree")
        ):
            raise ValueError("Invalid isolated run binding")
    seen: set[str] = set()
    if not isinstance(record.get("reconciliation_receipts"), list):
        raise ValueError("Invalid reconciliation receipts")
    for step in record["steps"]:
        snapshot = step.get("snapshot")
        if (
            not isinstance(step.get("step_id"), str)
            or not step["step_id"]
            or step["step_id"] in seen
            or not isinstance(snapshot, dict)
            or not all(
                isinstance(snapshot.get(k), str) and snapshot[k]
                for k in ("role", "runner", "native_binding", "digest")
            )
            or not all(
                k in snapshot and (snapshot[k] is None or isinstance(snapshot[k], str))
                for k in ("model", "instructions_digest", "config_digest")
            )
            or not isinstance(snapshot.get("resolved_from"), dict)
            or not all(
                isinstance(k, str) and isinstance(v, str)
                for k, v in snapshot["resolved_from"].items()
            )
            or not isinstance(snapshot.get("requires", []), list)
            or not all(isinstance(value, str) for value in snapshot.get("requires", []))
            or step.get("phase") not in {"prepared", "spawned", "finished"}
            or not isinstance(step.get("permission_refs"), list)
            or not all(isinstance(p, str) for p in step["permission_refs"])
            or not isinstance(step.get("outputs"), list)
            or not isinstance(step.get("observations"), list)
            or type(step.get("last_sequence")) is not int
            or step["last_sequence"] < 0
        ):
            raise ValueError("Invalid runner step schema")
        seen.add(step["step_id"])
        runner = snapshot["runner"]
        inputs = step.get("inputs", [])
        if not isinstance(inputs, list):
            raise ValueError("Invalid runner inputs")
        for artifact in [*inputs, *step["outputs"]]:
            if (
                not isinstance(artifact, dict)
                or not isinstance(artifact.get("path"), str)
                or not Path(artifact["path"]).is_absolute()
                or type(artifact.get("required")) is not bool
                or "digest" not in artifact
                or not (artifact["digest"] is None or isinstance(artifact["digest"], str))
            ):
                raise ValueError("Invalid runner artifact evidence")
        previous = 0
        for observation in step["observations"]:
            if (
                not isinstance(observation, dict)
                or type(observation.get("sequence")) is not int
                or not previous < observation["sequence"] <= step["last_sequence"]
                or not isinstance(observation.get("timestamp"), str)
                or not isinstance(observation.get("kind"), str)
                or (
                    "session" in observation
                    and not _session_valid(observation["session"], runtime_workspace, runner)
                )
            ):
                raise ValueError("Invalid runner observation evidence")
            previous = observation["sequence"]
        if "session" in step and not _session_valid(step["session"], runtime_workspace, runner):
            raise ValueError("Invalid native session evidence")
        if "process" in step:
            process = step["process"]
            if (
                not isinstance(process, dict)
                or type(process.get("pid")) is not int
                or process["pid"] <= 0
                or not isinstance(process.get("identity"), str)
                or not process["identity"]
            ):
                raise ValueError("Invalid native process evidence")
        if step["phase"] == "spawned" and "process" not in step:
            raise ValueError("Spawned step has no process evidence")
        if step["phase"] == "finished":
            result = step.get("result")
            if not _result_valid(result, runtime_workspace, runner):
                raise ValueError("Invalid native result evidence")
            if (
                result["outcome"] != "unknown" or result["cleanup_confirmed"]
            ) and "process" not in step:
                raise ValueError("Native result has no process evidence")
            if step.get("session") and result["session"] != step["session"]:
                raise ValueError("Native result conflicts with recorded session")
        elif "result" in step:
            raise ValueError("Unfinished step has terminal evidence")
        if "outputs_accepted" in step and (
            step["outputs_accepted"] is not True
            or not _known(step)
            or step["result"]["outcome"] != "succeeded"
            or any(a["required"] and a["digest"] is None for a in step["outputs"])
        ):
            raise ValueError("Invalid artifact acceptance evidence")
    reconciled: dict[str, dict[str, Any]] = {}
    for receipt in record["reconciliation_receipts"]:
        if (
            not isinstance(receipt, dict)
            or set(receipt) != {"step_id", "previous", "result"}
            or not isinstance(receipt.get("step_id"), str)
            or receipt["step_id"] not in seen
        ):
            raise ValueError("Invalid reconciliation receipt schema")
        step = _step(record, receipt["step_id"])
        old, new = receipt["previous"], receipt["result"]
        runner = step["snapshot"]["runner"]
        if (
            not _result_valid(old, runtime_workspace, runner)
            or not _result_valid(new, runtime_workspace, runner)
            or (old["outcome"] in TERMINAL and old["outcome"] != new["outcome"])
            or (old["cleanup_confirmed"] and not new["cleanup_confirmed"])
            or (receipt["step_id"] in reconciled and reconciled[receipt["step_id"]] != old)
        ):
            raise ValueError("Conflicting reconciliation receipt")
        reconciled[receipt["step_id"]] = new
    for step_id, result in reconciled.items():
        if _step(record, step_id).get("result") != result:
            raise ValueError("Reconciliation receipt conflicts with native result")
    if not record["steps"] and (
        isolated is None
        or record["phase"] != "terminal"
        or record.get("outcome") not in {"cancelled", "timed_out"}
        or record.get("dispatch_proven_absent") is not True
    ):
        raise ValueError("Native attempt has no dispatch evidence")
    if record["phase"] == "terminal":
        if record.get("outcome") not in TERMINAL or not all(_known(s) for s in record["steps"]):
            raise ValueError("Invalid terminal runner history")
        if record["outcome"] == "succeeded" and any(
            s["result"]["outcome"] != "succeeded" for s in record["steps"]
        ):
            raise ValueError("Invalid successful runner history")
    elif "outcome" in record:
        raise ValueError("Nonterminal history contains a terminal outcome")


def _save(context: RuntimeContext, ref: AttemptRef, record: dict[str, Any]) -> None:
    _validate_record(record)
    upsert_runner_history(context.tasks_file, ref.task_id, ref.attempt_id, record)


def project_runner_history(
    entry: dict[str, Any], *, queue: Path, task_id: str, request_id: str
) -> dict[str, Any] | None:
    """Project a scoped native attempt without treating its process as task outcome."""
    ref = entry.get("ref")
    if not isinstance(ref, dict) or ref.get("request_id") != request_id:
        return None
    try:
        if (
            type(entry.get("runner_schema_version")) is not int
            or entry["runner_schema_version"] != 1
            or ref.get("queue") != str(queue.resolve())
            or ref.get("task_id") != task_id
            or not Path(ref["workspace"]).is_absolute()
            or not isinstance(ref["attempt_id"], str)
            or not ref["attempt_id"]
            or entry.get("phase") not in {"prepared", "active", "blocked", "terminal"}
        ):
            return None
        _validate_record(entry)
    except (AttributeError, KeyError, TypeError, ValueError):
        return None
    terminal = entry["phase"] == "terminal"
    ok = entry.get("outcome") == "succeeded"
    isolated = entry.get("run_snapshot")
    if isolated is not None and ok:
        from flowforge_run_evidence import verify_result

        ok = verify_result(entry.get("result_evidence"), isolated)
        terminal = terminal and ok
    last_step = entry["steps"][-1] if entry["steps"] else {}
    session = last_step.get("session") or last_step.get("result", {}).get("session") or {}
    return {
        "attempt_id": ref["attempt_id"],
        "terminal": terminal,
        "ok": ok,
        "status": ("done" if ok else "failed") if terminal else None,
        "stage_id": last_step.get("step_id"),
        "session_id": session.get("native_id"),
        **(
            {"outcome": entry["outcome"] if terminal else "unknown", "run": isolated["run"]}
            if isolated is not None
            else {}
        ),
    }


def platform_run_ref(entry: Mapping[str, Any], task_ref: TaskRef) -> RunRef | None:
    """Read one native attempt's platform binding without inventing an ID."""
    value = entry.get("platform_run_id")
    if value is not None:
        if not isinstance(value, str):
            raise ValueError("platform_run_id must be a canonical UUID string")
        try:
            parsed = uuid.UUID(value)
        except ValueError as error:
            raise ValueError("platform_run_id must be a canonical UUID string") from error
        if str(parsed) != value:
            raise ValueError("platform_run_id must be a canonical UUID string")
        return RunRef(task_ref, parsed)
    legacy = entry.get("platform_run_ref")
    if legacy is None:
        return None
    run_ref = RunRef.from_json(legacy)
    if run_ref.task != task_ref:
        raise ValueError("platform_run_ref belongs to another task")
    return run_ref


def _records(context: RuntimeContext) -> list[tuple[str, dict[str, Any]]]:
    return validated_runner_records(context, read_tasks_jsonl(context.tasks_file))


def validated_runner_records(
    context: RuntimeContext, tasks: list[dict[str, Any]]
) -> list[tuple[str, dict[str, Any]]]:
    """Validate native attempt ownership in one caller-supplied queue snapshot."""
    records: list[tuple[str, dict[str, Any]]] = []
    for task in tasks:
        history = task.get("history", [])
        if not isinstance(history, list):
            raise ValueError("Invalid runner history")
        for entry in history:
            if not isinstance(entry, dict):
                raise ValueError("Invalid runner history entry")
            if "runner_schema_version" not in entry:
                continue  # Preserve legacy terminal history without interpreting it.
            ref = entry.get("ref")
            steps = entry.get("steps")
            if (
                type(entry["runner_schema_version"]) is not int
                or entry["runner_schema_version"] != 1
                or not isinstance(ref, dict)
                or ref.get("workspace") != str(context.workspace.resolve())
                or ref.get("queue") != str(context.tasks_file.resolve())
                or ref.get("task_id") != task.get("id")
                or not isinstance(ref.get("attempt_id"), str)
                or not ref["attempt_id"]
                or "request_id" not in ref
                or not (ref["request_id"] is None or isinstance(ref["request_id"], str))
                or not isinstance(steps, list)
                or not all(isinstance(step, dict) for step in steps)
                or entry.get("phase") not in {"prepared", "active", "blocked", "terminal"}
            ):
                raise ValueError("Unrecognized runner history; reconciliation required")
            _validate_record(entry)
            if any(
                old["ref"]["attempt_id"] == ref["attempt_id"] and owner == task["id"]
                for owner, old in records
            ):
                raise ValueError("Duplicate runner attempt identity")
            records.append((str(task["id"]), entry))
    return records


def _history(context: RuntimeContext, ref: AttemptRef) -> dict[str, Any]:
    matches = [record for _, record in _records(context) if record["ref"] == _ref(ref)]
    if len(matches) != 1:
        raise ValueError("Runner history is missing or ambiguous")
    return matches[0]


def _new_platform_run_id(context: RuntimeContext, task_id: str) -> str | None:
    for task in read_tasks_jsonl(context.tasks_file):
        if task.get("id") != task_id:
            continue
        if not (
            "platform_task_ref" in task
            or "platform_schema_version" in task
            or task.get("platform_policy", {}).get("pool") is not None
        ):
            return None
        return str(uuid.uuid4())
    raise ValueError(f"Task no longer exists: {task_id}")


def _step(record: dict[str, Any], step_id: str) -> dict[str, Any]:
    matches = [step for step in record["steps"] if step.get("step_id") == step_id]
    if len(matches) != 1:
        raise ValueError("Runner step is missing or ambiguous")
    return matches[0]


def _read_guard(context: RuntimeContext) -> dict[str, Any] | None:
    path = workspace_guard_path(context)
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        # A dangling symlink is an unresolved barrier too.
        if path.is_symlink():
            raise ValueError("Unreadable workspace guard") from None
        return None
    except (ValueError, OSError):
        raise ValueError("Unreadable workspace guard; reconciliation required") from None
    if (
        not isinstance(value, dict)
        or value.get("schema_version") != 1
        or value.get("workspace") != str(context.workspace.resolve())
        or not isinstance(value.get("ref"), dict)
        or value.get("phase") not in {"reserved", "intent"}
        or not isinstance(value.get("history_locator"), str)
        or not value.get("step_id")
        or not value.get("snapshot_digest")
    ):
        raise ValueError("Unrecognized workspace guard; reconciliation required")
    return value


def _owned_guard(
    context: RuntimeContext, ref: AttemptRef, record: dict[str, Any]
) -> dict[str, Any] | None:
    guard = _read_guard(context)
    if guard is None:
        if record.get("phase") == "blocked" and _clean(record["steps"][-1]):
            return None  # Known cleanup with unresolved native outcome, no replay.
        if record.get("phase") == "terminal":
            return None  # Idempotent finalization after durable guard removal.
        raise ValueError("Prepared history has no durable dispatch guard")
    if guard["ref"] != _ref(ref) or guard["history_locator"] != ref.queue:
        raise ValueError("Workspace guard belongs to another attempt")
    if guard["phase"] != "intent":
        raise ValueError("Workspace reservation was not sealed for dispatch")
    step = _step(record, guard["step_id"])
    if guard["snapshot_digest"] != step["snapshot"]["digest"]:
        raise ValueError("Workspace guard snapshot differs from history")
    return guard


def _clean(step: dict[str, Any]) -> bool:
    return step.get("result", {}).get("cleanup_confirmed") is True


def _known(step: dict[str, Any]) -> bool:
    return (
        bool(step.get("process"))
        and _clean(step)
        and step.get("result", {}).get("outcome") in TERMINAL
    )


def assert_dispatch_allowed(
    context: RuntimeContext, task_id: str, *, lease: ExecutionLocks
) -> None:
    """Read-only admission; an unknown outcome is never an authorization to replay."""
    lease.assert_held(context)
    if _read_guard(context) is not None:
        raise ValueError("Workspace has an unresolved dispatch guard")
    for owner, record in _records(context):
        if record["phase"] == "terminal":
            if not all(_known(step) for step in record["steps"]):
                raise ValueError("Invalid terminal runner history")
            continue
        if owner == task_id or not all(_clean(step) for step in record["steps"]):
            raise ValueError("Unresolved runner history prevents dispatch")


def recover_stale_attempts(context: RuntimeContext, *, lease: ExecutionLocks) -> list[str]:
    """Recover legacy stale rows only where durable admission permits it."""
    lease.assert_held(context)
    if not context.tasks_file.exists():
        require_queue_writable(context.tasks_file)
        return []
    require_queue_writable(context.tasks_file)
    validate_queue_rows_for_write(read_tasks_jsonl(context.tasks_file))
    if _read_guard(context) is not None:
        return []
    excluded = set()
    for task_id, record in _records(context):
        if record["phase"] == "terminal":
            continue
        if not all(_clean(step) for step in record["steps"]):
            return []
        excluded.add(task_id)
    return recover_stale_running_tasks(context.tasks_file, excluded_task_ids=frozenset(excluded))


def _sync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _durable_directory(path: Path) -> None:
    # Persist newly-created ancestors too: fsync of the leaf alone cannot attest
    # that a fresh coordination hierarchy will survive a power failure.
    if path == Path.home():
        return
    _durable_directory(path.parent)
    path.mkdir(mode=0o700, exist_ok=True)
    _sync_directory(path.parent)


def _write_guard(context: RuntimeContext, request: RunnerRequest, *, phase: str = "intent") -> None:
    path = workspace_guard_path(context)
    _durable_directory(path.parent)
    atomic_json(
        path,
        {
            "schema_version": 1,
            "workspace": request.ref.workspace,
            "ref": _ref(request.ref),
            "phase": phase,
            "step_id": request.step_id,
            "snapshot_digest": request.snapshot.digest,
            "history_locator": request.ref.queue,
            "process": None,
            "session": None,
        },
    )


def _remove_guard(context: RuntimeContext) -> None:
    path = workspace_guard_path(context)
    try:
        path.unlink()
    except FileNotFoundError:
        pass
    # Even on retry after a failed directory fsync, persist the deletion.
    if path.parent.exists():
        _sync_directory(path.parent)


def _verify_outputs(step: dict[str, Any]) -> None:
    if step["outputs"] and not step.get("outputs_accepted"):
        raise ValueError("Previous step outputs were not accepted")
    for artifact in step["outputs"]:
        path = Path(artifact["path"])
        if not path.is_file():
            if artifact["required"]:
                raise ValueError("Previous step required output is missing")
            continue
        if artifact["digest"] is not None:
            if hashlib.sha256(path.read_bytes()).hexdigest() != artifact["digest"]:
                raise ValueError("Previous step output digest differs")


def accept_step_outputs(
    context: RuntimeContext,
    ref: AttemptRef,
    step_id: str,
    digests: Mapping[Path, str],
    *,
    lease: ExecutionLocks,
) -> None:
    """Seal the digests validated by the pipeline before advancing to another step."""
    _check(context, ref, lease)
    record = _history(context, ref)
    guard = _owned_guard(context, ref, record)
    step = _step(record, step_id)
    if (
        guard is None
        or guard["step_id"] != step_id
        or not _known(step)
        or step["result"]["outcome"] != "succeeded"
        or record["phase"] == "terminal"
    ):
        raise ValueError("Only a successful guarded step may accept outputs")
    supplied = {str(path.resolve()): digest for path, digest in digests.items()}
    if supplied.keys() - {artifact["path"] for artifact in step["outputs"]}:
        raise ValueError("Unexpected runner output")
    for artifact in step["outputs"]:
        digest = supplied.get(artifact["path"])
        if digest is not None and not re.fullmatch(r"[a-f0-9]{64}", digest):
            raise ValueError("Invalid output digest")
        if artifact["digest"] is not None and artifact["digest"] != digest:
            raise ValueError("Output digest conflicts with existing evidence")
        artifact["digest"] = digest
    step["outputs_accepted"] = True
    _verify_outputs(step)
    _save(context, ref, record)


def prepare_step(
    context: RuntimeContext,
    request: RunnerRequest,
    *,
    lease: ExecutionLocks,
    presentation: Mapping[str, str | None] | None = None,
    isolated_snapshot: dict[str, Any] | None = None,
    coordinator_run: RunRef | None = None,
) -> None:
    """Reserve globally, seal history and fsync intent; normal return permits start.

    This is deliberately not idempotent authorization: retrying prepare after a
    lost response must block, even if the previous caller never recorded spawn.
    """
    _check(context, request.ref, lease)
    if coordinator_run is not None:
        rows = read_tasks_jsonl(context.tasks_file)
        refs = [
            row.get("platform_task_ref") for row in rows if row.get("id") == request.ref.task_id
        ]
        if (
            isolated_snapshot is not None
            or not request.ref.request_id
            or refs != [coordinator_run.task.to_json()]
            or coordinator_run.task.local_id != request.ref.task_id
        ):
            raise ValueError("Coordinator run does not match the native task")
    if not request.step_id or not request.snapshot.digest:
        raise ValueError("A sealed step snapshot is required")
    for artifact in request.inputs:
        if not artifact.path.is_file():
            if artifact.required:
                raise ValueError("Required runner input is missing")
        elif artifact.digest is not None:
            if hashlib.sha256(artifact.path.read_bytes()).hexdigest() != artifact.digest:
                raise ValueError("Runner input digest changed before dispatch")
    matching = [record for _, record in _records(context) if record["ref"] == _ref(request.ref)]
    if matching:
        if len(matching) != 1:
            raise ValueError("Duplicate runner history")
        record = matching[0]
        if coordinator_run is not None and record.get("platform_run_id") != str(
            coordinator_run.run_id
        ):
            raise ValueError("Coordinator run changed between steps")
        if record.get("run_snapshot") != isolated_snapshot:
            raise ValueError("Run snapshot changed between steps")
        if record["phase"] not in {"prepared", "active"}:
            raise ValueError("Attempt is not dispatchable")
        _owned_guard(context, request.ref, record)
        if any(step["step_id"] == request.step_id for step in record["steps"]):
            raise ValueError("A prepared step cannot be replayed")
        if not all(
            _known(step) and step["result"]["outcome"] == "succeeded" for step in record["steps"]
        ):
            raise ValueError("Previous step has no successful terminal cleanup evidence")
        _verify_outputs(record["steps"][-1])
    else:
        assert_dispatch_allowed(context, request.ref.task_id, lease=lease)
        platform_run_id = (
            str(RunRef.from_json(isolated_snapshot["run"]).run_id)
            if isolated_snapshot is not None
            else str(coordinator_run.run_id)
            if coordinator_run is not None
            else _new_platform_run_id(context, request.ref.task_id)
        )
        record = {
            "runner_schema_version": 1,
            "ref": _ref(request.ref),
            "phase": "prepared",
            "steps": [],
            "reconciliation_receipts": [],
            "attempt_id": request.ref.attempt_id,
            "request_id": request.ref.request_id,
            "session_id": None,
            "ok": False,
        }
        if platform_run_id is not None:
            record["platform_run_id"] = platform_run_id
        if isolated_snapshot is not None:
            record["run_snapshot"] = isolated_snapshot
        if presentation is not None:
            for key in ("log_path", "previous_session_id", "session_strategy"):
                record[key] = presentation.get(key)
    # Reserve globally before queue-local history: a crash or queue write failure
    # must leave an alternate queue a durable barrier, not an orphan prepared row.
    _write_guard(context, request, phase="reserved")
    snapshot = request.snapshot
    record["steps"].append(
        {
            "step_id": request.step_id,
            "phase": "prepared",
            "snapshot": {
                "role": snapshot.role,
                "runner": snapshot.runner,
                "native_binding": snapshot.native_binding,
                "model": snapshot.model,
                "instructions_digest": snapshot.instructions_digest,
                "config_digest": snapshot.config_digest,
                "resolved_from": dict(snapshot.resolved_from),
                "digest": snapshot.digest,
                "requires": sorted(snapshot.requires),
            },
            "permission_refs": list(request.permission_refs),
            "inputs": [
                {"path": str(a.path.resolve()), "digest": a.digest, "required": a.required}
                for a in request.inputs
            ],
            "outputs": [
                {"path": str(a.path.resolve()), "digest": a.digest, "required": a.required}
                for a in request.outputs
            ],
            "observations": [],
            "last_sequence": 0,
        }
    )
    record["phase"] = "prepared"
    _save(context, request.ref, record)
    _write_guard(context, request)


def record_spawn(
    context: RuntimeContext,
    ref: AttemptRef,
    step_id: str,
    pid: int,
    process_identity: str,
    *,
    lease: ExecutionLocks,
) -> None:
    _check(context, ref, lease)
    record = _history(context, ref)
    guard = _owned_guard(context, ref, record)
    step = _step(record, step_id)
    if guard is None or guard["step_id"] != step_id or record["phase"] == "terminal":
        raise ValueError("No matching dispatch intent")
    if isinstance(pid, bool) or pid <= 0 or not process_identity:
        raise ValueError("A native process identity is required")
    process = {"pid": pid, "identity": process_identity}
    if step.get("process") == process:
        return
    if step.get("phase") != "prepared" or "process" in step:
        raise ValueError("Native process evidence cannot be replaced")
    step.update(process=process, phase="spawned")
    record["phase"] = "active"
    _save(context, ref, record)
    guard["process"] = process
    atomic_json(workspace_guard_path(context), guard)


def record_observation(
    context: RuntimeContext, event: RunnerEvent, *, lease: ExecutionLocks
) -> None:
    if event.kind == "process":
        pid, identity = event.payload.get("pid"), event.payload.get("identity")
        if type(pid) is not int or not isinstance(identity, str):
            raise ValueError("A native process identity is required")
        record_spawn(context, event.ref, event.step_id, pid, identity, lease=lease)
        return
    _check(context, event.ref, lease)
    record = _history(context, event.ref)
    guard = _owned_guard(context, event.ref, record)
    step = _step(record, event.step_id)
    if record["phase"] == "terminal" or step.get("result"):
        raise ValueError("Finalized evidence cannot receive events")
    if type(event.sequence) is not int or event.sequence < 1:
        raise ValueError("Invalid runner observation sequence")
    # Persist bounded identity/evidence only, never raw native content or messages.
    receipt: dict[str, Any] = {
        "sequence": event.sequence,
        "timestamp": event.timestamp,
        "kind": event.kind,
    }
    if event.kind == "session":
        if not step.get("process"):
            raise ValueError("Session requires recorded process evidence")
        session_id = event.payload.get("session_id")
        if not _native_id(session_id) or not _native_id(
            event.payload.get("turn_id"), optional=True
        ):
            raise ValueError("Invalid native session evidence")
        receipt["session"] = {
            "runner": step["snapshot"]["runner"],
            "workspace": record.get("run_snapshot", {}).get("worktree", event.ref.workspace),
            "native_id": session_id,
            "turn_id": event.payload.get("turn_id"),
        }
    observations = step["observations"]
    for old in observations:
        if old["sequence"] == event.sequence:
            if old != receipt:
                raise ValueError("Conflicting runner observation")
            return
    if step["last_sequence"] >= event.sequence:
        raise ValueError("Runner observations are out of order")
    step["last_sequence"] = event.sequence
    if "session" in receipt:
        previous_session = step.get("session")
        if previous_session and previous_session["native_id"] != receipt["session"]["native_id"]:
            raise ValueError("Native session identity cannot change within a step")
        step["session"] = receipt["session"]
        record["session_id"] = receipt["session"]["native_id"]
    # Output deltas are not history. Their sequence still orders later receipts.
    if event.kind in {
        "session",
        "observation",
        "terminal",
        "interaction_required",
        "cancelled",
        "timed_out",
    }:
        observations.append(receipt)
    _save(context, event.ref, record)
    if guard is not None and "session" in receipt:
        guard["session"] = receipt["session"]
        atomic_json(workspace_guard_path(context), guard)


def finish_step(
    context: RuntimeContext,
    ref: AttemptRef,
    step_id: str,
    result: RunnerResult,
    *,
    lease: ExecutionLocks,
) -> None:
    _check(context, ref, lease)
    record = _history(context, ref)
    guard = _owned_guard(context, ref, record)
    step = _step(record, step_id)
    if record["steps"][-1] is not step or (guard is not None and guard["step_id"] != step_id):
        raise ValueError("Only the current guarded step may finish")
    if result.outcome not in TERMINAL | {"unknown"}:
        raise ValueError("Unrecognized runner outcome")
    if not step.get("process") and (result.outcome != "unknown" or result.cleanup_confirmed):
        raise ValueError("Native terminal/cleanup requires recorded process evidence")
    session = result.session
    if session and (
        session.workspace != record.get("run_snapshot", {}).get("worktree", ref.workspace)
        or session.runner != step["snapshot"]["runner"]
    ):
        raise ValueError("Native session belongs to another runner or workspace")
    evidence = {
        "outcome": result.outcome,
        "error_category": result.error_category,
        "return_code": result.return_code,
        "cleanup_confirmed": result.cleanup_confirmed,
        "session": None
        if session is None
        else {
            "runner": session.runner,
            "workspace": session.workspace,
            "native_id": session.native_id,
            "turn_id": session.turn_id,
        },
    }
    if step.get("session") and evidence["session"] != step["session"]:
        raise ValueError("Native result conflicts with recorded session")
    old = step.get("result")
    if old == evidence:
        if record["phase"] == "blocked" and result.cleanup_confirmed:
            _remove_guard(context)
        return
    if _known(step):
        raise ValueError("Completed native step evidence is immutable")
    if record["phase"] == "terminal" or (
        old and old["outcome"] in TERMINAL and old["outcome"] != result.outcome
    ):
        raise ValueError("Native terminal outcome is immutable")
    if old and old["cleanup_confirmed"] and not result.cleanup_confirmed:
        raise ValueError("Confirmed cleanup cannot be revoked")
    if old:
        record["reconciliation_receipts"].append(
            {"step_id": step_id, "previous": old, "result": evidence}
        )
    step.update(result=evidence, phase="finished")
    record["session_id"] = session.native_id if session else None
    record["phase"] = "active" if _known(step) and guard is not None else "blocked"
    _save(context, ref, record)
    if result.outcome == "unknown" and result.cleanup_confirmed:
        _remove_guard(context)


def finalize_attempt(
    context: RuntimeContext,
    ref: AttemptRef,
    outcome: str,
    *,
    lease: ExecutionLocks,
    result_evidence: dict[str, Any] | None = None,
    before_next_step: bool = False,
) -> None:
    """Pipeline calls after artifact/completion acceptance; native success alone cannot finalize."""
    _check(context, ref, lease)
    record = _history(context, ref)
    _owned_guard(context, ref, record)
    if outcome not in TERMINAL or not all(_known(step) for step in record["steps"]):
        raise ValueError("Finalization requires native terminal and cleanup evidence")
    if record.get("run_snapshot") is not None and outcome == "succeeded":
        from flowforge_run_evidence import verify_result

        if not verify_result(result_evidence, record["run_snapshot"]):
            raise ValueError("Isolated success requires verified result evidence")
        record["result_evidence"] = result_evidence
    if outcome == "succeeded":
        for step in record["steps"]:
            if step["result"]["outcome"] != "succeeded":
                raise ValueError("Unsuccessful native step cannot finalize as success")
            if record["phase"] != "terminal":
                _verify_outputs(step)
    if (
        outcome in {"cancelled", "timed_out"}
        and record["steps"][-1]["result"]["outcome"] != outcome
        and not (
            before_next_step
            and record.get("run_snapshot") is not None
            and record["steps"][-1]["result"]["outcome"] == "succeeded"
        )
    ):
        raise ValueError("Final outcome has no native evidence")
    record.update(phase="terminal", outcome=outcome)
    record["ok"] = outcome == "succeeded"
    record["status"] = "done" if record["ok"] else "failed"
    _save(context, ref, record)
    _remove_guard(context)


def record_isolated_no_dispatch(
    context: RuntimeContext,
    ref: AttemptRef,
    snapshot: dict[str, Any],
    outcome: str,
    *,
    lease: ExecutionLocks,
) -> None:
    """Persist an exact terminal cancellation before any runner is handed work."""
    _check(context, ref, lease)
    assert_dispatch_allowed(context, ref.task_id, lease=lease)
    if any(entry["ref"] == _ref(ref) for _, entry in _records(context)):
        raise ValueError("An existing attempt cannot claim no dispatch")
    _save(
        context,
        ref,
        {
            "runner_schema_version": 1,
            "ref": _ref(ref),
            "phase": "terminal",
            "steps": [],
            "reconciliation_receipts": [],
            "attempt_id": ref.attempt_id,
            "request_id": ref.request_id,
            "platform_run_id": str(RunRef.from_json(snapshot["run"]).run_id),
            "run_snapshot": snapshot,
            "dispatch_proven_absent": True,
            "session_id": None,
            "outcome": outcome,
            "ok": False,
            "status": "failed",
        },
    )


def clear_native_terminal_guard(
    context: RuntimeContext, record: dict[str, Any], *, lease: ExecutionLocks
) -> None:
    """Finish interrupted finalization only for the exact last native process."""
    ref = AttemptRef(**record["ref"])
    _check(context, ref, lease)
    if record.get("run_snapshot") is not None or record["phase"] != "terminal":
        raise ValueError("Native guard cleanup requires terminal history")
    if _history(context, ref) != record:
        raise ValueError("Native evidence changed")
    guard = _owned_guard(context, ref, record)
    if guard is not None:
        last = record["steps"][-1]
        if guard["step_id"] != last["step_id"] or guard.get("process") != last["process"]:
            raise ValueError("Conflicting native guard process")
        _remove_guard(context)


def clear_isolated_terminal_guard(
    context: RuntimeContext,
    ref: AttemptRef,
    *,
    lease: ExecutionLocks,
) -> None:
    _check(context, ref, lease)
    record = _history(context, ref)
    if record.get("run_snapshot") is None or record["phase"] != "terminal":
        raise ValueError("Isolated guard cleanup requires terminal history")
    if _owned_guard(context, ref, record) is not None:
        _remove_guard(context)
