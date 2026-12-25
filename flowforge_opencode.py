"""OpenCode subprocess lifetime, incremental logs and bounded event summaries."""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
import shutil
import signal
import subprocess
import threading
import time
from collections import deque
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING

from flowforge_models import Event, EventCallback, StepResult, ToolFailure
from flowforge_runners import (
    AttemptRef,
    Capability,
    EventSink,
    RunnerEvent,
    RunnerReport,
    RunnerRequest,
    RunnerResult,
    SessionRef,
    process_identity,
    validate_request,
)

if TYPE_CHECKING:
    from flowforge_config import RuntimeContext

MAX_TOOL_FAILURES = 5
# Unknown/custom names are withheld: arbitrary event strings can contain secrets.
SAFE_TOOL_NAMES = frozenset(
    {
        "bash",
        "read",
        "write",
        "edit",
        "apply_patch",
        "glob",
        "grep",
        "list",
        "task",
        "webfetch",
        "websearch",
        "todowrite",
        "todoread",
        "question",
        "skill",
        "patch",
    }
)
PERMISSION_REJECTION = "The user rejected permission to use this specific tool call."
TOOL_ERROR_MESSAGES = {
    "permission_denied": "Tool execution was rejected by OpenCode permissions.",
    "tool_error": "OpenCode reported a tool execution error.",
}
GRACE_SECONDS = 10
logger = logging.getLogger("flowforge.opencode")


def _signal_process(proc: subprocess.Popen[str], sig: int) -> None:
    try:
        os.killpg(proc.pid, sig)
    except ProcessLookupError:
        pass


def _process_group_running(proc: subprocess.Popen[str]) -> bool:
    if proc.poll() is None:
        return True
    try:
        os.killpg(proc.pid, 0)
    except ProcessLookupError:
        return False
    return True


class RunControl:
    def __init__(self, *, spawn_check: Callable[[], None] | None = None) -> None:
        self.spawn_check = spawn_check
        self._lock = threading.Lock()
        self.stop_requested = False
        self._active_proc: subprocess.Popen[str] | None = None
        self._kill_timer: threading.Timer | None = None
        self._terminated_pid: int | None = None
        self._cleanup_confirmed = True
        self._spawned = False
        self._stop_interrupted_process = False
        self._termination_reason: str | None = None
        self._observer_error: BaseException | None = None
        self._adapter_cancel: Callable[[], None] | None = None

    def begin_step(self) -> None:
        with self._lock:
            if self._active_proc is not None:
                raise RuntimeError("RunControl already owns a process")
            self._spawned = False
            self._cleanup_confirmed = True
            self._stop_interrupted_process = False
            self._termination_reason = None
            self._observer_error = None

    def set_active_proc(self, proc: subprocess.Popen[str] | None) -> None:
        with self._lock:
            if self._kill_timer:
                self._kill_timer.cancel()
                self._kill_timer = None
            self._active_proc = proc
            if proc is None:
                return
            self._spawned = True
            self._cleanup_confirmed = False
            self._terminated_pid = None
            self._observer_error = None
            if proc and self.stop_requested:
                if _process_group_running(proc):
                    self._stop_interrupted_process = True
                    self._termination_reason = "cancelled"
                    self._terminate(proc)

    def _terminate(self, proc: subprocess.Popen[str]) -> None:
        if self._terminated_pid == proc.pid:
            return
        self._terminated_pid = proc.pid
        _signal_process(proc, signal.SIGTERM)
        if self._kill_timer is None:
            self._kill_timer = threading.Timer(
                GRACE_SECONDS, _signal_process, (proc, signal.SIGKILL)
            )
            self._kill_timer.daemon = True
            self._kill_timer.start()

    def request_stop(self) -> None:
        with self._lock:
            self.stop_requested = True
            cancel, self._adapter_cancel = self._adapter_cancel, None
            if self._active_proc and _process_group_running(self._active_proc):
                if self._termination_reason is None:
                    self._stop_interrupted_process = True
                    self._termination_reason = "cancelled"
                self._terminate(self._active_proc)
        if cancel is not None:
            cancel()

    def set_adapter_cancel(self, cancel: Callable[[], None] | None) -> None:
        """Forward a stop intent to a typed adapter without owning its process."""
        with self._lock:
            pending = self.stop_requested
            self._adapter_cancel = None if pending else cancel
        if pending and cancel is not None:
            cancel()

    def terminate(self) -> None:
        self.terminate_if_running()

    def terminate_if_running(self) -> bool:
        with self._lock:
            if self._active_proc and _process_group_running(self._active_proc):
                if self._termination_reason is None:
                    self._termination_reason = "timeout"
                self._terminate(self._active_proc)
                return self._termination_reason == "timeout"
            return False

    def process_running(self) -> bool:
        with self._lock:
            return self._active_proc is not None and self._active_proc.poll() is None

    def has_spawned(self) -> bool:
        with self._lock:
            return self._spawned

    def stop_interrupted_process(self) -> bool:
        with self._lock:
            return self._stop_interrupted_process

    def record_cleanup(self, confirmed: bool) -> None:
        with self._lock:
            self._cleanup_confirmed = confirmed

    def cleanup_confirmed(self) -> bool:
        with self._lock:
            return self._cleanup_confirmed

    def record_observer_error(self, exc: BaseException) -> None:
        with self._lock:
            if self._observer_error is None:
                self._observer_error = exc
            if self._active_proc:
                if self._termination_reason is None:
                    self._termination_reason = "observer_error"
                self._terminate(self._active_proc)

    def observer_error(self) -> BaseException | None:
        with self._lock:
            return self._observer_error


def parse_session_id_from_json_events(output: str) -> str | None:
    for line in output.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue

        if not isinstance(ev, dict):
            continue
        for key in ("sessionID", "sessionId", "session_id", "session"):
            val = ev.get(key)
            if isinstance(val, str) and val:
                return val

        part = ev.get("part")
        if isinstance(part, dict):
            sid = part.get("sessionID") or part.get("sessionId") or part.get("session_id")
            if isinstance(sid, str) and sid:
                return sid

        meta = ev.get("metadata")
        if isinstance(meta, dict):
            sid = (
                meta.get("sessionID")
                or meta.get("sessionId")
                or meta.get("session_id")
                or meta.get("id")
            )
            if isinstance(sid, str) and sid:
                return sid
    return None


def parse_opencode_error_from_json_events(output: str) -> str | None:
    """Return the most useful error reported by OpenCode's JSON event stream."""
    for line in reversed(output.splitlines()):
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict) or event.get("type") != "error":
            continue

        error = event.get("error")
        if not isinstance(error, dict):
            return str(error or "Unknown OpenCode error")
        data = error.get("data")
        data = data if isinstance(data, dict) else {}
        name = str(error.get("name") or "OpenCode error")
        message = str(data.get("message") or error.get("message") or "").strip()
        reference = str(data.get("ref") or error.get("ref") or "").strip()

        details = f"{name}: {message}" if message else name
        if reference:
            details += f" (ref: {reference})"
        return details
    return None


def tool_failure_from_event(event: Event, session_id: str | None) -> ToolFailure | None:
    """Retain only safe metadata, never tool input/output or arbitrary error text."""
    if event.get("type") != "tool_use":
        return None
    part = event.get("part")
    if not isinstance(part, dict):
        return None
    state = part.get("state")
    if not isinstance(state, dict) or state.get("status") != "error":
        return None
    error = state.get("error")
    permission_denied = isinstance(error, str) and error.strip() == PERMISSION_REJECTION
    tool = part.get("tool")
    safe_tool = tool if isinstance(tool, str) and tool in SAFE_TOOL_NAMES else "unknown"
    safe_session = (
        session_id
        if isinstance(session_id, str) and re.fullmatch(r"ses[_-][A-Za-z0-9_-]{1,96}", session_id)
        else None
    )
    return {
        "tool": safe_tool,
        "category": "permission_denied" if permission_denied else "tool_error",
        "message": TOOL_ERROR_MESSAGES["permission_denied" if permission_denied else "tool_error"],
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "session_id": safe_session,
    }


def format_tool_failure_context(summary: str) -> str:
    """Render safe summary records without copying arbitrary JSON fields into reports."""
    failures: deque[str] = deque(maxlen=MAX_TOOL_FAILURES)
    for line in summary.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict) or event.get("type") != "tool_failure":
            continue
        # Revalidate even synthetic summaries; never render arbitrary record values.
        tool = event.get("tool")
        tool = tool if isinstance(tool, str) and tool in SAFE_TOOL_NAMES else "unknown"
        category = (
            "permission_denied" if event.get("category") == "permission_denied" else "tool_error"
        )
        failures.append(
            f"- Tool: {tool}; Category: {category}; Message: {TOOL_ERROR_MESSAGES[category]}"
        )
    if not failures:
        return ""
    return "\n\nRecent tool failures (preceding events; causation not established):\n" + "\n".join(
        failures
    )


def _proc_stat_snapshot(pid: int) -> tuple[float, int] | None:
    """Best-effort (cpu_seconds, rss_bytes) for a pid; None when unavailable."""
    try:
        data = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
        fields = data.rsplit(")", 1)[1].split()
        ticks = os.sysconf("SC_CLK_TCK")
        cpu_seconds = (int(fields[11]) + int(fields[12])) / ticks
        rss_bytes = int(fields[21]) * os.sysconf("SC_PAGE_SIZE")
        return cpu_seconds, rss_bytes
    except (OSError, ValueError, IndexError, KeyError, ZeroDivisionError):
        return None


def run_step(
    cmd: list[str],
    *,
    cwd: Path,
    log_path: Path,
    agent: str,
    timeout: float | None,
    heartbeat: int | None,
    callback: EventCallback = None,
    control: RunControl | None = None,
    session_id: str | None = None,
    environment: dict | None = None,
    safe_log: bool = False,
    before_spawn: Callable[[], None] | None = None,
    on_spawn: Callable[[subprocess.Popen[str], str | None], None] | None = None,
) -> StepResult:
    """Run the shared process core; legacy logs remain raw unless safe_log is set.

    Return the compatible four-field result after reaping and observer settlement.
    """

    def emit(event: Event) -> None:
        if callback:
            callback(event)

    active = control or RunControl()
    active.begin_step()
    with log_path.open("a", encoding="utf-8", buffering=1) as log:
        command = "$ " + " ".join(cmd)
        log.write("\n" + ("$ opencode run [arguments withheld]" if safe_log else command) + "\n\n")
        emit({"kind": "command", "text": command})
        if before_spawn:
            before_spawn()
        if active.spawn_check:
            active.spawn_check()
            if active.stop_requested:
                raise ValueError("Native dispatch was cancelled during preparation")
        proc = subprocess.Popen(
            cmd,
            cwd=str(cwd),
            env={**os.environ, **(environment or {}), "PWD": str(cwd)},
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
            start_new_session=True,
        )
        timed_out = threading.Event()
        stop_beat = threading.Event()
        started = time.monotonic()
        last_activity = [started]
        timer = None
        beat_thread = None
        sid = session_id
        error_event = None
        tool_failures: deque[ToolFailure] = deque(maxlen=MAX_TOOL_FAILURES)

        def expire() -> None:
            if active.terminate_if_running():
                timed_out.set()

        def beat() -> None:
            assert heartbeat is not None
            last_beat = started
            previous = None
            while not stop_beat.wait(heartbeat):
                now = time.monotonic()
                if now - last_activity[0] < heartbeat:
                    continue
                alive = proc.poll() is None
                stat = _proc_stat_snapshot(proc.pid) if alive else None
                detail = ""
                if stat and previous and now > last_beat:
                    cpu = (stat[0] - previous[0]) / (now - last_beat) * 100
                    detail = f", cpu {cpu:.1f}%, rss {stat[1] / (1024 * 1024):.0f}MB"
                previous, last_beat = stat, now
                text = (
                    f"[heartbeat] agent '{agent}' {int(now - started)}s in step, "
                    f"no output for {int(now - last_activity[0])}s "
                    f"(pid {proc.pid} {'alive' if alive else 'exited'}{detail})"
                )
                try:
                    with log_path.open("a", encoding="utf-8") as handle:
                        handle.write(
                            ("[heartbeat] OpenCode step active." if safe_log else text) + "\n"
                        )
                    emit({"kind": "line", "text": text})
                except BaseException as exc:
                    logger.error("Heartbeat observer or log unavailable")
                    active.record_observer_error(exc)
                    return

        try:
            identity = process_identity(proc.pid) if on_spawn else None
            active.set_active_proc(proc)
            if on_spawn:
                # The child has been registered for cleanup even if evidence is rejected.
                on_spawn(proc, identity)
            if timeout:
                timer = threading.Timer(timeout, expire)
                timer.daemon = True
                timer.start()
            if heartbeat:
                beat_thread = threading.Thread(target=beat, daemon=True)
                beat_thread.start()
            assert proc.stdout is not None
            for line in proc.stdout:
                last_activity[0] = time.monotonic()
                if not safe_log:
                    log.write(line)
                text = line.rstrip("\n")
                if not text.strip():
                    continue
                try:
                    event = json.loads(text)
                except ValueError:
                    event = None
                if not isinstance(event, dict):
                    if safe_log:
                        log.write("[unstructured output withheld]\n")
                    emit({"kind": "line", "text": text})
                    continue
                found = parse_session_id_from_json_events(text)
                if safe_log:
                    safe_kind, payload = _safe_opencode_event(event, _safe_session_id(found))
                    log.write(json.dumps({"kind": safe_kind, **payload}) + "\n")
                if found and found != sid:
                    sid = found
                    emit({"kind": "session", "session_id": sid})
                failure = tool_failure_from_event(event, sid)
                if failure:
                    tool_failures.append(failure)
                if event.get("type") == "error":
                    error = parse_opencode_error_from_json_events(text)
                    error_event = {
                        "type": "error",
                        "error": (error or "Unknown OpenCode error")[:16384],
                    }
                emit({"kind": "opencode_event", "event": event})
            try:
                rc = proc.wait(timeout=GRACE_SECONDS)
            except subprocess.TimeoutExpired:
                _signal_process(proc, signal.SIGKILL)
                rc = proc.wait()
        finally:
            stop_beat.set()
            if timer:
                timer.cancel()
            cleanup_confirmed = False
            try:
                _signal_process(proc, signal.SIGTERM)
                try:
                    proc.wait(timeout=GRACE_SECONDS)
                except subprocess.TimeoutExpired:
                    _signal_process(proc, signal.SIGKILL)
                    proc.wait()
                cleanup_confirmed = True
            finally:
                try:
                    _signal_process(proc, signal.SIGKILL)
                except OSError:
                    cleanup_confirmed = False
                    raise
                finally:
                    try:
                        if proc.stdout is not None:
                            proc.stdout.close()
                    finally:
                        active.record_cleanup(cleanup_confirmed)
                        active.set_active_proc(None)
                        if beat_thread:
                            beat_thread.join()

    observer_error = active.observer_error()
    if observer_error is not None:
        raise observer_error

    summary = [json.dumps({"sessionID": sid})] if sid else []
    if error_event:
        summary.append(json.dumps(error_event))
    summary.extend(json.dumps({"type": "tool_failure", **item}) for item in tool_failures)
    return StepResult(rc, "\n".join(summary), sid, timed_out.is_set())


CommandFactory = Callable[[RunnerRequest, str], list[str]]


def _executable_available(executable: str) -> bool:
    path = Path(executable).expanduser()
    if os.sep in executable or path.is_absolute():
        return path.is_file() and os.access(path, os.X_OK)
    return shutil.which(executable) is not None


def _safe_path_segment(value: str) -> str:
    candidate = re.sub(r"[^A-Za-z0-9_.-]", "_", value)
    if not candidate or candidate in {".", ".."} or Path(candidate).name != candidate:
        return hashlib.sha256(value.encode("utf-8")).hexdigest()[:16]
    return candidate[:64]


def _timeout_value(timeout: float | None) -> float | None:
    if timeout is not None and not math.isfinite(timeout):
        raise ValueError("Step timeout must be finite")
    return timeout if timeout is not None and timeout > 0 else None


def _heartbeat_value(heartbeat: int | None, context: RuntimeContext | None) -> int | None:
    if heartbeat is not None:
        return heartbeat
    return context.heartbeat if context is not None else None


def _safe_session_id(value: object) -> str | None:
    return (
        value
        if isinstance(value, str) and re.fullmatch(r"ses[_-][A-Za-z0-9_-]{1,96}", value)
        else None
    )


def build_opencode_command(
    request: RunnerRequest,
    executable: str,
    *,
    attach: str | None = None,
    variant: str | None = None,
    share_session: bool = False,
) -> list[str]:
    cmd = [
        executable,
        "run",
        "--format",
        "json",
        "--print-logs",
        "--log-level",
        "ERROR",
        "--dir",
        str(request.workspace),
    ]
    if attach:
        cmd += ["--attach", attach]
    model = request.snapshot.model
    if model:
        cmd += ["--model", model]
    if variant:
        cmd += ["--variant", variant]
    if share_session:
        cmd += ["--share"]
    for artifact in request.inputs:
        cmd += ["--file", str(artifact.path)]
    cmd += ["--agent", request.snapshot.native_binding]
    identity = request.ref.workspace + "\0" + request.ref.queue
    prefix = "flowforge:" + hashlib.sha256(identity.encode()).hexdigest()[:16] + ":"
    cmd += ["--title", f"{prefix}{request.ref.task_id}: {request.step_id}"]
    if request.resume:
        cmd += ["--session", request.resume.native_id]
    cmd.append(request.message)
    return cmd


def _safe_opencode_event(event: Event, session_id: str | None) -> tuple[str, dict[str, object]]:
    event_type = event.get("type")
    if event_type == "error":
        return "error", {"text": "OpenCode reported a provider error."}
    part = event.get("part")
    if event_type == "text":
        text = part.get("text") if isinstance(part, dict) else event.get("text")
        if isinstance(text, str):
            return "output", {"text": text[:16384]}
    failure = tool_failure_from_event(event, session_id)
    if failure is not None:
        return "observation", dict(failure)
    payload: dict[str, object] = {}
    if event_type in ("step_start", "step_finish", "text", "tool_use", "event"):
        payload["event_type"] = event_type
    if session_id:
        payload["session_id"] = session_id
    if not payload:
        payload["event_type"] = "unknown"
    return "observation", payload


class OpenCodeAttempt:
    def __init__(
        self,
        request: RunnerRequest,
        sink: EventSink,
        command: list[str],
        log_path: Path,
        timeout: float | None,
        heartbeat: int | None,
        environment: dict[str, str] | None,
        control: RunControl,
        legacy_callback: EventCallback,
        session_id: str | None,
    ) -> None:
        self._request = request
        self._sink = sink
        self._command = command
        self._log_path = log_path
        self._timeout = timeout
        self._heartbeat = heartbeat
        self._environment = environment
        self._control = control
        self._legacy_callback = legacy_callback
        self._resume_session_id = session_id
        self._observed_session = session_id
        self._callback_failed = False
        self._result: RunnerResult | None = None
        self._sequence = 0
        self._lock = threading.Lock()
        self._event_lock = threading.RLock()
        self._thread = threading.Thread(
            target=self._run,
            name=f"opencode-runner-{request.ref.attempt_id}-{request.step_id}",
            daemon=True,
        )
        self._thread.start()

    def _emit(self, kind: str, payload: dict[str, object]) -> None:
        with self._event_lock:
            self._sequence += 1
            sequence = self._sequence
            timestamp = datetime.now(timezone.utc).isoformat()
            try:
                self._sink(
                    RunnerEvent(
                        self._request.ref,
                        self._request.step_id,
                        sequence,
                        timestamp,
                        kind,
                        payload,
                    )
                )
            except BaseException:
                self._callback_failed = True
                raise

    def _bridge(self, event: Event) -> None:
        kind = event.get("kind")
        if kind == "session":
            session_id = _safe_session_id(event.get("session_id"))
            if session_id:
                self._observed_session = session_id
        if self._legacy_callback:
            try:
                self._legacy_callback(event)
            except BaseException:
                self._callback_failed = True
                raise
        if kind == "command":
            self._emit("command", {"text": "OpenCode step started."})
        elif kind == "session":
            session_id = _safe_session_id(event.get("session_id"))
            if session_id:
                self._emit("session", {"session_id": session_id})
        elif kind == "line":
            text = event.get("text")
            if isinstance(text, str) and text.startswith("[heartbeat]"):
                self._emit("diagnostic", {"text": "OpenCode step is still running."})
            else:
                self._emit("observation", {"event_type": "unstructured_output"})
        elif kind == "opencode_event":
            raw_event = event.get("event")
            if isinstance(raw_event, dict):
                typed_kind, payload = _safe_opencode_event(raw_event, self._observed_session)
                self._emit(typed_kind, payload)

    def _record_spawn(self, proc: subprocess.Popen[str], identity: str | None) -> None:
        self._emit("process", {"pid": proc.pid, "identity": identity})

    def _session_ref(self, session_id: str | None) -> SessionRef | None:
        session_id = _safe_session_id(session_id)
        if not session_id:
            return None
        return SessionRef("opencode", self._request.ref.workspace, session_id, None)

    def _unknown_result(self, category: str, cleanup_confirmed: bool) -> RunnerResult:
        return RunnerResult(
            "unknown" if self._control.has_spawned() else "failed",
            category,
            None,
            self._session_ref(self._observed_session),
            cleanup_confirmed,
            (),
        )

    def _result_from_step(self, step: StepResult) -> RunnerResult:
        cleanup_confirmed = self._control.cleanup_confirmed()
        session_id = step.session_id or self._observed_session
        session = self._session_ref(session_id)
        observations: tuple[dict[str, object], ...] = ()
        if not cleanup_confirmed:
            return RunnerResult(
                "unknown",
                "cleanup_unconfirmed",
                step.return_code,
                session,
                False,
                observations,
            )
        if step.timed_out:
            return RunnerResult(
                "timed_out", "timeout", step.return_code, session, True, observations
            )
        if parse_opencode_error_from_json_events(step.events_summary):
            return RunnerResult(
                "failed",
                "provider_error",
                step.return_code,
                session,
                True,
                observations,
            )
        if self._control.stop_interrupted_process():
            return RunnerResult(
                "cancelled", "cancelled", step.return_code, session, True, observations
            )
        if step.return_code == 0:
            return RunnerResult("succeeded", None, 0, session, True, observations)
        return RunnerResult(
            "failed", "process_error", step.return_code, session, True, observations
        )

    def _publish_observation(self, result: RunnerResult) -> None:
        payload: dict[str, object] = {
            "outcome": result.outcome,
            "cleanup_confirmed": result.cleanup_confirmed,
        }
        if result.error_category:
            payload["error_category"] = result.error_category
        try:
            self._emit("observation", payload)
        except BaseException:
            logger.error("OpenCode observation observer failed")

    def _set_result(self, result: RunnerResult) -> None:
        with self._lock:
            if self._result is None:
                self._result = result

    def _run(self) -> None:
        try:
            step_result = run_step(
                self._command,
                cwd=self._request.workspace,
                log_path=self._log_path,
                agent=self._request.snapshot.native_binding,
                timeout=self._timeout,
                heartbeat=self._heartbeat,
                callback=self._bridge,
                control=self._control,
                session_id=self._resume_session_id,
                environment=self._environment,
                safe_log=True,
                on_spawn=self._record_spawn,
            )
        except BaseException as exc:
            logger.error("OpenCode runner attempt failed")
            cleanup_confirmed = self._control.cleanup_confirmed()
            category = (
                "observer_error"
                if self._callback_failed or self._control.observer_error()
                else "runner_error"
            )
            if not self._control.has_spawned() and isinstance(exc, OSError):
                category = "spawn_error"
            result = self._unknown_result(
                category,
                cleanup_confirmed,
            )
            self._publish_observation(result)
            self._set_result(result)
            return

        observer_error = self._control.observer_error()
        if observer_error is not None:
            result = self._unknown_result(
                "observer_error",
                self._control.cleanup_confirmed(),
            )
            self._publish_observation(result)
            self._set_result(result)
            return

        result = self._result_from_step(step_result)
        if result.outcome == "unknown":
            self._publish_observation(result)
            self._set_result(result)
            return
        try:
            self._emit(
                "terminal",
                {
                    "outcome": result.outcome,
                    "cleanup_confirmed": result.cleanup_confirmed,
                },
            )
        except BaseException:
            logger.error("OpenCode terminal observer failed")
            result = RunnerResult(
                "unknown",
                "observer_error",
                result.return_code,
                result.session,
                result.cleanup_confirmed,
                ({"native_outcome": result.outcome},),
            )
            self._publish_observation(result)
        self._set_result(result)

    def cancel(self) -> None:
        with self._lock:
            if self._result is not None:
                return
        self._control.request_stop()

    def wait(self) -> RunnerResult:
        self._thread.join()
        assert self._result is not None
        return self._result

    def close(self) -> None:
        self.cancel()
        self.wait()

    def __enter__(self) -> OpenCodeAttempt:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()


class OpenCodeRunner:
    """Bind execution context without probing or dispatching in the constructor.

    Typed events and new adapter logs use filtered metadata. Only the explicit
    legacy_callback receives raw native events and command arguments, matching
    the existing pipeline wrapper. Consumers must treat that lane as private.
    """

    def __init__(
        self,
        context: RuntimeContext | None = None,
        *,
        log_path: Path | None = None,
        legacy_callback: EventCallback = None,
        environment: dict[str, str] | None = None,
        heartbeat: int | None = None,
        command_factory: CommandFactory | None = None,
    ) -> None:
        self._context = context
        self._log_path = log_path
        self._legacy_callback = legacy_callback
        self._environment = environment
        self._heartbeat_override = heartbeat
        self._command_factory = command_factory

    def probe(self, context: RuntimeContext) -> RunnerReport:
        executable = context.opencode
        available = _executable_available(executable)
        capabilities = {
            "streaming": Capability(
                "supported", "existing run_step JSONL parser; offline evidence only", None
            ),
            "cancel": Capability(
                "supported", "existing run_step process-group TERM/KILL cleanup", None
            ),
            "timeout": Capability(
                "supported", "existing run_step timer and process-group reap", None
            ),
            "native": Capability(
                "unverified", "binary presence only; model/auth/capabilities not verified", None
            ),
        }
        if not available:
            return RunnerReport(
                False,
                ("OpenCode executable not found",),
                capabilities,
                None,
            )
        return RunnerReport(True, (), capabilities, None)

    def preflight(self, request: RunnerRequest) -> RunnerReport:
        validate_request(request, "opencode")
        if self._context and (
            request.workspace != self._context.workspace.resolve()
            or request.ref.queue != str(self._context.tasks_file.resolve())
        ):
            raise ValueError("Request belongs to another workspace or queue")
        _timeout_value(request.timeout)
        if request.resume and not _safe_session_id(request.resume.native_id):
            raise ValueError("Invalid OpenCode session identity")
        if not request.snapshot.native_binding.strip():
            return RunnerReport(False, ("OpenCode native_binding (agent) is required",), {}, None)
        if self._command_factory is None:
            executable = self._context.opencode if self._context else "opencode"
            if not _executable_available(executable):
                return RunnerReport(
                    False,
                    (f"opencode executable not found: {executable}",),
                    {},
                    None,
                )
        return RunnerReport(True, (), {}, None)

    def _log_path_for(self, request: RunnerRequest) -> Path:
        if self._log_path is not None:
            return self._log_path
        if self._context is None:
            raise ValueError("OpenCodeRunner requires explicit log_path or context.runs_dir")
        runs_dir = self._context.runs_dir
        runs_dir.mkdir(parents=True, exist_ok=True)
        attempt = _safe_path_segment(request.ref.attempt_id)
        step = _safe_path_segment(request.step_id)
        return runs_dir / f"{attempt}_{step}.log"

    def start(self, request: RunnerRequest, sink: EventSink) -> OpenCodeAttempt:
        report = self.preflight(request)
        if not report.available:
            raise RuntimeError("; ".join(report.reasons) or "OpenCode runner unavailable")
        executable = self._context.opencode if self._context else "opencode"
        if self._command_factory:
            command = self._command_factory(request, executable)
        else:
            command = build_opencode_command(request, executable)
        log_path = self._log_path_for(request)
        log_path.parent.mkdir(parents=True, exist_ok=True)
        timeout = _timeout_value(request.timeout)
        heartbeat = _heartbeat_value(self._heartbeat_override, self._context)
        resume_session_id = request.resume.native_id if request.resume else None
        return OpenCodeAttempt(
            request,
            sink,
            command,
            log_path,
            timeout,
            heartbeat,
            self._environment,
            RunControl(),
            self._legacy_callback,
            resume_session_id,
        )

    def inspect(self, ref: AttemptRef, session: SessionRef | None) -> RunnerResult:
        if self._context and (
            ref.workspace != str(self._context.workspace.resolve())
            or ref.queue != str(self._context.tasks_file.resolve())
        ):
            raise ValueError("Attempt belongs to another workspace or queue")
        if session and (
            session.runner != "opencode"
            or session.workspace != ref.workspace
            or not _safe_session_id(session.native_id)
        ):
            raise ValueError("Session belongs to another runner or workspace")
        return RunnerResult("unknown", "no_evidence", None, session, False, ())
