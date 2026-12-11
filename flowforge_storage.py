"""Atomic files, short queue transactions and canonical execution locks."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import tempfile
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import IO, TYPE_CHECKING, Any

if TYPE_CHECKING:
    from flowforge_config import RuntimeContext


def atomic_text(path: Path, text: str) -> None:
    _atomic_text_unchecked(path, text)


def _atomic_text_unchecked(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        if path.exists():
            os.fchmod(fd, path.stat().st_mode & 0o777)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def atomic_json(path: Path, value: object) -> None:
    atomic_text(path, json.dumps(value, ensure_ascii=False, indent=2) + "\n")


class QueueFenceError(ValueError):
    def __init__(self, reason: str, message: str | None = None):
        self.reason = reason
        super().__init__(message or reason)


class QueuePolicyError(ValueError):
    def __init__(self, reason: str, message: str | None = None):
        self.reason = reason
        super().__init__(message or reason)


def _fence_path(path: Path) -> Path:
    queue = path.resolve()
    return queue.with_name(queue.name + ".flowforge-import-fence")


def queue_fence_path(path: Path) -> Path:
    return _fence_path(path)


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def require_queue_writable(queue_path: Path) -> None:
    """Reject ordinary queue writes while an import has published durable intent."""
    queue = queue_path.resolve()
    fence = _fence_path(queue)
    if not fence.exists():
        return
    if not fence.is_file():
        raise QueueFenceError("invalid_fence", f"Import fence is not a file: {fence}")
    try:
        raw = json.loads(fence.read_text(encoding="utf-8"))
        if (
            not isinstance(raw, dict)
            or set(raw) != {"schema_version", "manifest_locator"}
            or type(raw["schema_version"]) is not int
            or raw["schema_version"] != 1
            or not isinstance(raw["manifest_locator"], str)
        ):
            raise ValueError("invalid fence fields")
        manifest_path = Path(raw["manifest_locator"])
        if not manifest_path.is_absolute() or manifest_path != manifest_path.resolve():
            raise ValueError("invalid manifest locator")
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if (
            not isinstance(manifest, dict)
            or type(manifest.get("schema_version")) is not int
            or manifest.get("schema_version") != 1
        ):
            raise ValueError("unsupported manifest")
        queue_record = manifest.get("queue")
        if not isinstance(queue_record, dict):
            raise ValueError("invalid queue record")
        if Path(str(manifest.get("queue_locator", ""))).resolve() != queue:
            raise ValueError("wrong queue locator")
        backup = Path(str(queue_record.get("backup_locator", "")))
        if not backup.is_file():
            raise ValueError("missing backup")
        if _sha256(backup) != queue_record.get("original_hash"):
            raise ValueError("backup hash mismatch")
        target_bytes = queue_record.get("target_bytes")
        if not isinstance(target_bytes, str):
            raise ValueError("invalid queue target blob")
        if hashlib.sha256(target_bytes.encode("utf-8")).hexdigest() != queue_record.get(
            "target_hash"
        ):
            raise ValueError("queue target hash mismatch")
        manifest_id = manifest.get("id")
        for action in ("commit", "rollback"):
            marker = (
                manifest_path.parent / f"{manifest_id}.{action}.json"
                if isinstance(manifest_id, str)
                else None
            )
            if marker is not None and marker.exists():
                marker_raw = json.loads(marker.read_text(encoding="utf-8"))
                if (
                    not isinstance(marker_raw, dict)
                    or type(marker_raw.get("schema_version")) is not int
                    or marker_raw.get("schema_version") != 1
                    or marker_raw.get("manifest_id") != manifest_id
                    or marker_raw.get("action") != action
                ):
                    raise ValueError(f"invalid {action} marker")
        current_hash = _sha256(queue)
        if current_hash not in {
            queue_record.get("original_hash"),
            queue_record.get("target_hash"),
        }:
            raise ValueError("queue hash mismatch")
    except QueueFenceError:
        raise
    except (OSError, ValueError, TypeError, json.JSONDecodeError) as error:
        reason = "unsupported_schema" if "unsupported manifest" in str(error) else "invalid_fence"
        raise QueueFenceError(reason, f"import fence blocks queue writes: {error}") from error

    raise QueueFenceError("import_fence", f"Queue has an active import fence: {fence}")


def _validate_platform_row(task: Mapping[str, Any]) -> None:
    from flowforge_pool_models import TaskRef
    from flowforge_runner_config import decode_task_platform_policy

    try:
        decoded = decode_task_platform_policy(task)
    except ValueError as error:
        raise QueuePolicyError("invalid_platform_policy", str(error)) from error
    has_ref = "platform_task_ref" in task
    has_version = "platform_schema_version" in task
    has_pool = decoded.pool is not None
    if not (has_ref or has_version or has_pool):
        return
    if decoded.pool is None or not has_ref or not has_version:
        raise QueuePolicyError(
            "invalid_platform_policy",
            "platform rows require platform_task_ref, platform_schema_version and pool policy",
        )
    try:
        TaskRef.from_json(task["platform_task_ref"])
        from flowforge_pool_migration import TaskPolicy

        TaskPolicy.from_json(decoded.pool)
    except ValueError as error:
        raise QueuePolicyError("invalid_platform_policy", str(error)) from error


def validate_queue_rows_for_write(tasks: Iterable[Mapping[str, Any]]) -> None:
    for task in tasks:
        _validate_platform_row(task)


def _pool_dependencies(task: Mapping[str, Any]) -> tuple[Any, ...]:
    from flowforge_pool_migration import TaskPolicy
    from flowforge_runner_config import decode_task_platform_policy

    pool = decode_task_platform_policy(task).pool
    if pool is None:
        return ()
    return TaskPolicy.from_json(pool).dependencies


def require_legacy_admission(queue_path: Path, task: Mapping[str, Any]) -> None:
    """Reject pool rows that legacy CLI/TUI/API admission cannot authorize."""
    require_queue_writable(queue_path)
    _validate_platform_row(task)
    if (
        "trello_binding" in task
        or str(task.get("id", "")).startswith("trello-")
        and ("platform_task_ref" in task)
    ):
        raise QueuePolicyError(
            "trello_authorization_required",
            "Trello intake requires platform authorization",
        )
    if _pool_dependencies(task):
        raise QueuePolicyError(
            "pool_dependencies",
            "Task has unresolved platform dependencies; use platform admission",
        )


@contextmanager
def file_transaction(path: Path) -> Iterator[None]:
    path = path.resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_name(path.name + ".mutation.lock").open("a+") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def execution_lock_paths(context: RuntimeContext) -> list[Path]:
    # One lock namespace per OS user, independent of config/state overrides and cwd.
    root = Path("/tmp") / f"flowforge-locks-{os.getuid()}"

    def keyed(kind: str, path: Path) -> Path:
        digest = hashlib.sha256(os.fsencode(path.resolve())).hexdigest()
        return root / f"{kind}-{digest}.lock"

    return [
        keyed("workspace", context.workspace),
        keyed("queue", context.tasks_file),
        context.runs_dir / ".flowforge.lock",
    ]


class ExecutionLocks:
    def __init__(self, handles: list[IO[str]]) -> None:
        self.handles = handles
        self._owner_pid = os.getpid()

    def assert_held(self, context: RuntimeContext) -> None:
        """Validate live canonical handles, including accidental unlock/replacement.

        A caller flag or a PID file is not proof of an execution lease. Probe
        each inode through an independent open description without creating files.
        """
        paths = execution_lock_paths(context)
        if self._owner_pid != os.getpid() or len(self.handles) != len(paths):
            raise ValueError("An active canonical execution lease is required")
        for handle, path in zip(self.handles, paths, strict=True):
            if handle.closed:
                raise ValueError("Execution lease is closed")
            try:
                actual = os.fstat(handle.fileno())
                expected = path.stat()
                if (actual.st_dev, actual.st_ino) != (expected.st_dev, expected.st_ino):
                    raise ValueError("Execution lease belongs to another context")
                if not lock_held(path):
                    raise ValueError("Execution lease was released")
            except OSError as exc:
                raise ValueError("Execution lease cannot be verified") from exc

    def close(self) -> None:
        for handle in reversed(self.handles):
            fcntl.flock(handle, fcntl.LOCK_UN)
            handle.close()
        self.handles.clear()


def acquire_execution(context: RuntimeContext) -> ExecutionLocks | None:
    handles: list[IO[str]] = []
    try:
        for path in execution_lock_paths(context):
            handle = acquire_lock(path)
            if handle is None:
                ExecutionLocks(handles).close()
                return None
            handles.append(handle)
        return ExecutionLocks(handles)
    except BaseException:
        ExecutionLocks(handles).close()
        raise


def lock_held(path: Path) -> bool:
    # Never create a directory, lock file, or truncate a worker's PID during inspection.
    try:
        handle = path.open("r")
    except FileNotFoundError:
        return False
    with handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(handle, fcntl.LOCK_UN)
    return False


def busy(context: RuntimeContext) -> bool:
    return any(lock_held(path) for path in execution_lock_paths(context))


def update_task(
    path: Path, task_id: str, updates: dict[str, Any], remove: Iterable[str] = ()
) -> None:
    with file_transaction(path):
        require_queue_writable(path)
        tasks = read_tasks_jsonl(path)
        validate_queue_rows_for_write(tasks)
        index = find_task_index(tasks, task_id)
        if index is None:
            raise ValueError(f"Task no longer exists: {task_id}")
        row = tasks[index]
        if "outputs" in updates:
            updates = {**updates, "outputs": {**row.get("outputs", {}), **updates["outputs"]}}
        row.update(updates)
        for key in remove:
            row.pop(key, None)
        write_tasks_jsonl(path, tasks)


def append_history(path: Path, task_id: str, attempt: dict) -> None:
    with file_transaction(path):
        require_queue_writable(path)
        tasks = read_tasks_jsonl(path)
        validate_queue_rows_for_write(tasks)
        index = find_task_index(tasks, task_id)
        if index is not None:
            tasks[index].setdefault("history", []).append(attempt)
            write_tasks_jsonl(path, tasks)


def upsert_runner_history(
    path: Path, task_id: str, attempt_id: str, record: Mapping[str, Any]
) -> None:
    """Fresh-read/merge one runner attempt; durable terminal receipts are immutable."""
    if (
        record.get("runner_schema_version") != 1
        or record.get("ref", {}).get("attempt_id") != attempt_id
    ):
        raise ValueError("Invalid runner history identity")
    with file_transaction(path):
        require_queue_writable(path)
        tasks = read_tasks_jsonl(path)
        validate_queue_rows_for_write(tasks)
        index = find_task_index(tasks, task_id)
        if index is None:
            raise ValueError(f"Task no longer exists: {task_id}")
        history = tasks[index].setdefault("history", [])
        if not isinstance(history, list):
            raise ValueError("Invalid attempt history")
        matches = [
            i
            for i, item in enumerate(history)
            if isinstance(item, dict)
            and item.get("runner_schema_version") is not None
            and item.get("ref", {}).get("attempt_id") == attempt_id
        ]
        if len(matches) > 1:
            raise ValueError("Duplicate runner attempt identity")
        if matches:
            old = history[matches[0]]
            if "platform_run_id" in record and record.get("platform_run_id") != old.get(
                "platform_run_id"
            ):
                raise ValueError("platform_run_id is immutable")
            merged = {**old, **record}
            if old.get("phase") == "terminal" and merged != old:
                raise ValueError("Terminal runner history is immutable")
            if merged == old:
                return
            history[matches[0]] = merged
        else:
            history.append(dict(record))
        write_tasks_jsonl(path, tasks)


def read_tasks_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        raise FileNotFoundError(f"Tasks file not found: {path}")
    tasks: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            value = json.loads(line)
            if not isinstance(value, dict):
                raise ValueError(f"Queue line must be a JSON object: {path}")
            tasks.append(value)
    return tasks


def write_tasks_jsonl(path: Path, tasks: list[dict[str, Any]]) -> None:
    require_queue_writable(path)
    validate_queue_rows_for_write(tasks)
    _write_tasks_jsonl_unchecked(path, tasks)


def _write_tasks_jsonl_unchecked(path: Path, tasks: list[dict[str, Any]]) -> None:
    data = "\n".join(json.dumps(t, ensure_ascii=False) for t in tasks) + "\n"
    _atomic_text_unchecked(path, data)


def _write_queue_bytes_unchecked(path: Path, data: bytes) -> None:
    canonical = path.resolve()
    _atomic_text_unchecked(canonical, data.decode("utf-8"))


def _persist_task_update(path: Path, task_id: str, updates: dict[str, Any]) -> None:
    """Merge a task's field updates into a freshly read tasks.jsonl (atomic)."""
    with file_transaction(path):
        require_queue_writable(path)
        tasks = read_tasks_jsonl(path)
        validate_queue_rows_for_write(tasks)
        pos = find_task_index(tasks, task_id)
        if pos is None:
            tasks.append({"id": task_id})
            pos = len(tasks) - 1
        if "outputs" in updates:
            updates = {
                **updates,
                "outputs": {**tasks[pos].get("outputs", {}), **updates["outputs"]},
            }
        tasks[pos].update(updates)
        write_tasks_jsonl(path, tasks)


def recover_stale_running_tasks(
    path: Path, *, excluded_task_ids: frozenset[str] = frozenset()
) -> list[str]:
    """Mark 'running' tasks (left over from a dead process) as failed so they auto-resume."""
    if not path.exists():
        return []
    with file_transaction(path):
        require_queue_writable(path)
        tasks = read_tasks_jsonl(path)
        validate_queue_rows_for_write(tasks)
        recovered = []
        for task in tasks:
            if (
                task.get("status") == "running"
                and task.get("id") not in excluded_task_ids
                and not _pool_dependencies(task)
            ):
                task["status"] = "failed"
                recovered.append(str(task.get("id") or "-"))
        if recovered:
            write_tasks_jsonl(path, tasks)
        return recovered


def acquire_lock(path: Path) -> IO[str] | None:
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(path, "a+", encoding="utf-8")
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return None
    handle.seek(0)
    handle.truncate()
    handle.write(f"{os.getpid()}\n")
    handle.flush()
    return handle


def release_lock(handle: IO[str]) -> None:
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass
    finally:
        handle.close()


def find_task_index(tasks: list[dict[str, Any]], task_id: str) -> int | None:
    for i, t in enumerate(tasks):
        if (t.get("id") or f"task{i + 1}") == task_id:
            return i
    return None


def validate_queue(tasks: list[dict]) -> None:
    ids, sources = set(), set()
    for row in tasks:
        task_id = row.get("id")
        if not isinstance(task_id, str) or not task_id or task_id in ids:
            raise ValueError(f"Missing, invalid or duplicate task id: {task_id!r}")
        ids.add(task_id)
        for key in ("agents", "outputs", "checkpoints"):
            if key in row and not isinstance(row[key], dict):
                raise ValueError(f"Task {task_id}: {key} must be an object")
        if "history" in row and not isinstance(row["history"], list):
            raise ValueError(f"Task {task_id}: history must be a list")
        if "status" in row and not isinstance(row["status"], str):
            raise ValueError(f"Task {task_id}: status must be a string")
        source = row.get("source_key")
        if source is not None:
            if not isinstance(source, str) or source in sources:
                raise ValueError(f"Invalid or duplicate source_key: {source!r}")
            sources.add(source)
        if "task_file" not in row or not isinstance(row["task_file"], str):
            raise ValueError(f"Task {task_id} requires a task_file string")
