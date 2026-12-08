"""Codex App Server stdio runner adapter.

The adapter is deliberately one-shot: every attempt owns one native process,
one thread and one turn. It never retries accepted work or interprets an
unknown native state as success.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import queue
import re
import selectors
import shutil
import signal
import subprocess
import threading
import time
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Protocol

from flowforge_runner_config import fingerprint_native_inputs, snapshot_reusable
from flowforge_runners import (
    AttemptRef,
    Capability,
    EventSink,
    Outcome,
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


CODEX_VERSION = "0.174.0"
DEFAULT_TIMEOUT_SECONDS = 3600.0
DEFAULT_INTERRUPT_GRACE_SECONDS = 10.0
MAX_LINE_BYTES = 1024 * 1024
STDIO_WRITE_TIMEOUT = 1.0
QUEUE_LIMIT = 256
METHOD_NOT_FOUND = -32601
APPROVAL_REQUESTS = frozenset(
    {
        "item/commandExecution/requestApproval",
        "item/fileChange/requestApproval",
        "item/permissions/requestApproval",
        "applyPatchApproval",
        "execCommandApproval",
    }
)
QUESTION_REQUESTS = frozenset(
    {
        "item/tool/requestUserInput",
        "mcpServer/elicitation/request",
    }
)


def _protocol_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate Codex protocol message key")
        result[key] = value
    return result


def decode_message(line: str) -> Mapping[str, Any]:
    """Decode one newline-delimited JSON-RPC message without guessing shapes."""
    stripped = line.strip()
    if not stripped or len(stripped.encode("utf-8")) > MAX_LINE_BYTES:
        raise ValueError("empty or oversize Codex protocol line")
    try:
        message = json.loads(stripped, object_pairs_hook=_protocol_object)
    except (json.JSONDecodeError, UnicodeError) as error:
        raise ValueError("malformed Codex JSON") from error
    if not isinstance(message, dict) or not all(isinstance(key, str) for key in message):
        raise ValueError("Codex protocol message must be an object")
    return MappingProxyType(message)


def encode_message(message: Mapping[str, Any]) -> str:
    """Encode one JSON-RPC message with a terminating newline."""
    if not isinstance(message, Mapping):
        raise TypeError("Codex protocol message must be a mapping")
    if not all(isinstance(key, str) for key in message):
        raise TypeError("Codex protocol message keys must be strings")
    try:
        return json.dumps(dict(message), separators=(",", ":"), allow_nan=False) + "\n"
    except (TypeError, ValueError) as error:
        raise ValueError("Codex protocol message is not valid JSON") from error


def classify_server_request(method: str) -> str:
    if method in APPROVAL_REQUESTS:
        return "approval"
    if method in QUESTION_REQUESTS:
        return "question"
    return "unknown"


class CodexProcess(Protocol):
    def send(self, message: Mapping[str, Any]) -> None: ...
    def read_line(self, timeout: float) -> str | None: ...
    def read_stderr_line(self, timeout: float) -> str | None: ...
    def terminate(self) -> None: ...
    def kill(self) -> None: ...
    def wait(self, timeout: float) -> int | None: ...
    def close(self) -> None: ...


class CodexProcessFactory(Protocol):
    def spawn(self, argv: list[str], cwd: Path, env: Mapping[str, str]) -> CodexProcess: ...


class SubprocessCodexProcess:
    """Bounded stdio transport around one process-group owner."""

    def __init__(
        self,
        proc: subprocess.Popen[str],
        *,
        close_grace_seconds: float,
    ) -> None:
        self._proc = proc
        self.spawn_evidence = (proc.pid, process_identity(proc.pid))
        self._close_grace_seconds = close_grace_seconds
        self._send_lock = threading.Lock()
        self._closed = False
        self.cleanup_confirmed = False
        self.stream_failure = False
        self.stderr_overflow = False
        self.stderr_lines_received = 0
        self._stdout: queue.Queue[str | None] = queue.Queue(maxsize=QUEUE_LIMIT)
        self._stderr: queue.Queue[str | None] = queue.Queue(maxsize=QUEUE_LIMIT)
        self._stdout_thread = threading.Thread(
            target=self._drain_stdout, name="codex-stdout", daemon=True
        )
        self._stderr_thread = threading.Thread(
            target=self._drain_stderr, name="codex-stderr", daemon=True
        )
        self._stdout_thread.start()
        self._stderr_thread.start()

    def _drain_stdout(self) -> None:
        assert self._proc.stdout is not None
        while True:
            try:
                line = self._proc.stdout.readline(MAX_LINE_BYTES + 1)
            except (OSError, ValueError):
                self.stream_failure = True
                break
            if not line:
                break
            if len(line.encode("utf-8")) > MAX_LINE_BYTES:
                self.stream_failure = True
                break
            try:
                self._stdout.put_nowait(line)
            except queue.Full:
                self.stream_failure = True
                break
        self._put_end(self._stdout)
        if self.stream_failure:
            self.terminate()

    def _drain_stderr(self) -> None:
        assert self._proc.stderr is not None
        while True:
            try:
                line = self._proc.stderr.readline(MAX_LINE_BYTES + 1)
            except (OSError, ValueError):
                self.stderr_overflow = True
                break
            if not line:
                break
            self.stderr_lines_received += 1
            try:
                self._stderr.put_nowait(line)
            except queue.Full:
                self.stderr_overflow = True

    @staticmethod
    def _put_end(output: queue.Queue[str | None]) -> None:
        try:
            output.put_nowait(None)
        except queue.Full:
            pass

    def send(self, message: Mapping[str, Any]) -> None:
        if self._closed or self.stream_failure:
            raise BrokenPipeError("Codex stdio is closed")
        pending = memoryview(encode_message(message).encode("utf-8"))
        if len(pending) > MAX_LINE_BYTES:
            raise ValueError("Codex protocol request is too large")
        with self._send_lock, selectors.DefaultSelector() as selector:
            assert self._proc.stdin is not None
            fd = self._proc.stdin.fileno()
            os.set_blocking(fd, False)
            selector.register(fd, selectors.EVENT_WRITE)
            deadline = time.monotonic() + STDIO_WRITE_TIMEOUT
            while pending:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not selector.select(remaining):
                    raise TimeoutError("Codex stdio write timed out")
                try:
                    pending = pending[os.write(fd, pending) :]
                except BlockingIOError:
                    continue

    def read_line(self, timeout: float) -> str | None:
        try:
            return self._stdout.get(timeout=max(0.01, timeout))
        except queue.Empty:
            return None

    def read_stderr_line(self, timeout: float) -> str | None:
        try:
            return self._stderr.get(timeout=max(0.01, timeout))
        except queue.Empty:
            return None

    def _signal_group(self, signal_number: int) -> None:
        try:
            os.killpg(self._proc.pid, signal_number)
        except ProcessLookupError:
            pass

    def terminate(self) -> None:
        self._signal_group(signal.SIGTERM)

    def kill(self) -> None:
        self._signal_group(signal.SIGKILL)

    def wait(self, timeout: float) -> int | None:
        if self._proc.poll() is not None:
            return self._proc.returncode
        try:
            return self._proc.wait(timeout=max(0.01, timeout))
        except subprocess.TimeoutExpired:
            return None

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            assert self._proc.stdin is not None
            self._proc.stdin.close()
        except (OSError, ValueError, BrokenPipeError):
            pass
        self.wait(0.5)
        if self._proc.poll() is None:
            self.terminate()
            self.wait(self._close_grace_seconds)
        # A reaped group leader can leave descendants with open inherited pipes.
        self.kill()
        self.cleanup_confirmed = self.wait(self._close_grace_seconds) is not None
        self._put_end(self._stdout)
        self._put_end(self._stderr)
        self._stdout_thread.join(timeout=0.5)
        self._stderr_thread.join(timeout=0.5)
        self.cleanup_confirmed &= not (
            self._stdout_thread.is_alive() or self._stderr_thread.is_alive()
        )
        if self.cleanup_confirmed:
            for stream in (self._proc.stdout, self._proc.stderr):
                if stream is not None:
                    stream.close()


class SubprocessCodexProcessFactory:
    def __init__(self, close_grace_seconds: float = DEFAULT_INTERRUPT_GRACE_SECONDS) -> None:
        self.close_grace_seconds = close_grace_seconds

    def spawn(self, argv: list[str], cwd: Path, env: Mapping[str, str]) -> CodexProcess:
        process = subprocess.Popen(
            argv,
            cwd=str(cwd),
            env=dict(env),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            start_new_session=True,
        )
        return SubprocessCodexProcess(process, close_grace_seconds=self.close_grace_seconds)


def _timestamp() -> str:
    return datetime.now(timezone.utc).isoformat()


def _dict(value: object, label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"invalid {label}")
    return value


def _string(value: object, label: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError(f"invalid {label}")
    return value


def _rpc_id(value: object) -> bool:
    return type(value) in {int, str}


def _context_codex(context: object) -> str:
    value = getattr(context, "codex", "codex")
    if not isinstance(value, str) or not value:
        raise ValueError("RuntimeContext codex must be a non-empty path")
    return value


def _context_codex_home(context: object) -> Path:
    value = getattr(context, "codex_home", None)
    if not isinstance(value, Path):
        raise ValueError("RuntimeContext codex_home must be an explicit absolute Path")
    value = value.expanduser()
    if not value.is_absolute():
        raise ValueError("RuntimeContext codex_home must be absolute")
    return value.resolve()


def _verify_initialize(result: Mapping[str, Any], context: object) -> None:
    home = Path(_string(result.get("codexHome"), "codexHome"))
    if home != _context_codex_home(context):
        raise ValueError("Codex server reported an unexpected CODEX_HOME")
    for key in ("platformFamily", "platformOs"):
        _string(result.get(key), key)
    agent = _string(result.get("userAgent"), "userAgent")
    if not re.search(rf"(?<![\d.]){re.escape(CODEX_VERSION)}(?![\d.])", agent[:512]):
        raise ValueError("Codex protocol version does not match the pinned schema")


def _config_fingerprint(config: Mapping[str, Any]) -> str:
    payload = json.dumps(dict(config), sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _safe_observations(values: Mapping[str, object]) -> Mapping[str, object]:
    return MappingProxyType(dict(values))


class _NativeOutcome:
    def __init__(
        self,
        outcome: Outcome,
        category: str,
        session: SessionRef,
        reported_model: str | None,
        reported_model_provider: str | None,
    ) -> None:
        self.outcome = outcome
        self.category = category
        self.session = session
        self.reported_model = reported_model
        self.reported_model_provider = reported_model_provider


class CodexAttempt:
    def __init__(
        self,
        request: RunnerRequest,
        sink: EventSink,
        process: CodexProcess,
        context: object,
        timeout: float,
        grace_seconds: float,
    ) -> None:
        self._request = request
        self._sink = sink
        self._process = process
        self._context = context
        self._timeout = timeout
        self._grace_seconds = grace_seconds
        self._thread = threading.Thread(
            target=self._run, name=f"codex-attempt-{request.ref.attempt_id}", daemon=True
        )
        self._deadline = time.monotonic() + timeout
        self._cancel_intent = threading.Event()
        self._completed = threading.Event()
        self._result: RunnerResult | None = None
        self._native_outcome: _NativeOutcome | None = None
        self._pending_id: int | None = None
        self._pending_response: Mapping[str, Any] | None = None
        self._pending_error: bool = False
        self._next_id = 1
        self._sequence = 0
        self._thread_id: str | None = None
        self._turn_id: str | None = None
        self._turn_dispatched = False
        self._early_events: list[tuple[str, dict[str, Any]]] = []
        self._early_event_bytes = 0
        self._interrupt_sent = False
        self._observer_error = False
        self._reported_model: str | None = None
        self._reported_model_provider: str | None = None
        self._thread.start()

    def cancel(self) -> None:
        self._cancel_intent.set()

    def wait(self) -> RunnerResult:
        self._thread.join()
        if self._result is None:
            self._finish("unknown", "lost_terminal")
        assert self._result is not None
        return self._result

    def close(self) -> None:
        if not self._completed.is_set():
            self.cancel()
        self.wait()

    def __enter__(self) -> CodexAttempt:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def _emit(self, kind: str, payload: Mapping[str, object]) -> None:
        if self._result is not None:
            return
        self._sequence += 1
        event = RunnerEvent(
            self._request.ref,
            self._request.step_id,
            self._sequence,
            _timestamp(),
            kind,
            dict(payload),
        )
        try:
            self._sink(event)
        except BaseException:
            self._observer_error = True
            self._cancel_intent.set()

    def _write(self, message: Mapping[str, Any]) -> None:
        try:
            self._process.send(message)
        except (BrokenPipeError, OSError, ValueError):
            self._finish("failed", "native_stream_error")

    def _send_request(self, method: str, params: Mapping[str, Any]) -> Mapping[str, Any] | None:
        request_id = self._next_id
        self._next_id += 1
        self._pending_id = request_id
        self._pending_response = None
        self._pending_error = False
        self._write({"id": request_id, "method": method, "params": dict(params)})
        while (
            self._result is None
            and self._pending_response is None
            and not self._pending_error
            and not self._cancel_intent.is_set()
        ):
            remaining = self._deadline - time.monotonic()
            if remaining <= 0:
                self._finish("timed_out", "timeout")
                return None
            line = self._process.read_line(min(0.05, remaining))
            if getattr(self._process, "stream_failure", False):
                self._finish("failed", "protocol_error")
                return None
            if line is None:
                if self._process.wait(0) is not None:
                    self._finish("unknown", "lost_terminal")
                    return None
                continue
            if not line.endswith("\n"):
                self._finish("failed", "protocol_error")
                return None
            try:
                message = decode_message(line)
            except ValueError:
                self._finish("failed", "protocol_error")
                return None
            self._dispatch(message)
        return self._pending_response

    def _dispatch(self, message: Mapping[str, Any]) -> None:
        message_id = message.get("id")
        method = message.get("method")
        if message_id is not None and isinstance(method, str):
            self._handle_server_request(message_id, method)
            return
        if message_id is not None and ("result" in message or "error" in message):
            if not _rpc_id(message_id) or ("result" in message) == ("error" in message):
                self._finish("failed", "protocol_error")
                return
            if message_id == self._pending_id:
                if "result" in message:
                    self._pending_response = message
                else:
                    self._pending_error = True
            return
        if not isinstance(method, str):
            self._finish("failed", "protocol_error")
            return
        self._handle_notification(method, message.get("params"))

    def _handle_server_request(self, message_id: object, method: str) -> None:
        request_kind = classify_server_request(method)
        if not isinstance(message_id, (str, int)) or isinstance(message_id, bool):
            self._finish("failed", "protocol_error")
            return
        self._emit(
            "interaction_required",
            {"method": method, "request_kind": request_kind},
        )
        response: dict[str, Any] = {"id": message_id}
        if method == "item/permissions/requestApproval":
            response["result"] = {"permissions": {}, "scope": "turn"}
        elif method in {"applyPatchApproval", "execCommandApproval"}:
            response["result"] = {"decision": "abort"}
        elif request_kind == "approval":
            response["result"] = {"decision": "decline"}
        else:
            response["error"] = {
                "code": METHOD_NOT_FOUND,
                "message": "FlowForge has no authorized interaction handler",
            }
        self._write(response)
        category = "interaction_unavailable" if request_kind != "unknown" else "protocol_error"
        self._finish("failed", category)

    def _handle_notification(self, method: str, params: object) -> None:
        if method not in {"item/agentMessage/delta", "turn/completed", "error"}:
            return
        values = _dict(params, "notification params")
        if self._turn_dispatched and self._turn_id is None:
            if values.get("threadId") == self._thread_id:
                self._early_event_bytes += len(encode_message(values).encode("utf-8"))
                if (
                    self._early_event_bytes > MAX_LINE_BYTES
                    or len(self._early_events) >= QUEUE_LIMIT
                ):
                    self._finish("failed", "protocol_error")
                    return
                self._early_events.append((method, values))
            return
        if method == "item/agentMessage/delta":
            thread_id = values.get("threadId")
            turn_id = values.get("turnId")
            delta = values.get("delta")
            if thread_id == self._thread_id and turn_id == self._turn_id and isinstance(delta, str):
                self._emit("output", {"text": delta})
            return
        if method == "turn/completed":
            self._complete_turn(values)
            return
        if method == "error":
            self._auth_or_native_error(values)
            return

    def _auth_or_native_error(self, values: Mapping[str, Any]) -> None:
        if values.get("willRetry") is True or values.get("threadId") != self._thread_id:
            return
        if self._turn_id is not None and values.get("turnId") != self._turn_id:
            return
        error = _dict(values.get("error"), "turn error")
        is_auth = error.get("codexErrorInfo") == "unauthorized"
        self._finish("failed", "auth_failure" if is_auth else "native_failure")

    def _complete_turn(self, values: Mapping[str, Any]) -> None:
        if values.get("threadId") != self._thread_id:
            return
        turn = _dict(values.get("turn"), "completed turn")
        turn_id = _string(turn.get("id"), "turn id")
        if turn_id != self._turn_id:
            return
        status = turn.get("status")
        if status not in {"completed", "interrupted", "failed"}:
            return
        assert self._thread_id is not None
        session = SessionRef("codex", self._request.ref.workspace, self._thread_id, turn_id)
        if status == "completed" and turn.get("error") is None:
            outcome: Outcome = "succeeded"
            category = "native_success"
        elif status == "interrupted":
            outcome = "cancelled"
            category = "native_interrupted"
        else:
            outcome = "failed"
            category = "native_failure"
        assert self._reported_model is not None
        self._native_outcome = _NativeOutcome(
            outcome,
            category,
            session,
            self._reported_model,
            self._reported_model_provider,
        )

    def _validate_initialize(self, response: Mapping[str, Any]) -> None:
        result = _dict(response.get("result"), "initialize result")
        _verify_initialize(result, self._context)

    def _start_thread(self) -> SessionRef:
        if self._request.resume is None:
            method = "thread/start"
            params: dict[str, Any] = {"cwd": str(self._request.workspace)}
            if self._request.snapshot.model is not None:
                params["model"] = self._request.snapshot.model
        else:
            method = "thread/resume"
            params = {
                "threadId": self._request.resume.native_id,
                "cwd": str(self._request.workspace),
            }
        response = self._send_request(method, params)
        if response is None or self._result is not None:
            raise ValueError("thread operation did not complete")
        result = _dict(response.get("result"), "thread result")
        for key in (
            "approvalPolicy",
            "approvalsReviewer",
            "cwd",
            "model",
            "modelProvider",
            "sandbox",
            "thread",
        ):
            if key not in result:
                raise ValueError(f"thread response is missing {key}")
        sandbox_type = _dict(result["sandbox"], "sandbox policy").get("type")
        if sandbox_type not in ("readOnly", "workspaceWrite") or result["approvalPolicy"] not in (
            "never",
            "on-request",
            "untrusted",
        ):
            raise ValueError("Codex thread reported an unsupported sandbox or approval policy")
        thread = _dict(result.get("thread"), "thread")
        thread_id = _string(thread.get("id"), "thread id")
        if _string(thread.get("cwd"), "thread cwd") != str(self._request.workspace):
            raise ValueError("Codex thread workspace does not match request")
        if self._request.resume is not None and thread_id != self._request.resume.native_id:
            raise ValueError("Codex resumed a different thread")
        reported_model = result.get("model")
        reported_model_provider = result.get("modelProvider")
        if not isinstance(reported_model, str) or not reported_model:
            raise ValueError("reported model is invalid")
        if not isinstance(reported_model_provider, str):
            raise ValueError("reported model provider is invalid")
        self._thread_id = thread_id
        self._reported_model = reported_model
        self._reported_model_provider = reported_model_provider
        session = SessionRef("codex", self._request.ref.workspace, thread_id, None)
        self._emit("session", {"session_id": thread_id})
        snapshot = self._request.snapshot
        if snapshot.resolved_from.get("instructions_digest") == "native_verified":
            sources = result.get("instructionSources")
            if not isinstance(sources, list) or not all(
                isinstance(source, str) and Path(source).is_absolute() for source in sources
            ):
                raise ValueError("Codex did not report verifiable instruction sources")
            if (
                fingerprint_native_inputs([Path(source) for source in sources])
                != snapshot.instructions_digest
            ):
                self._finish("failed", "native_instructions_drift")
        return session

    def _config_matches_snapshot(self) -> bool:
        snapshot = self._request.snapshot
        if snapshot.resolved_from.get("config_digest") != "native_verified":
            return True
        response = self._send_request(
            "config/read", {"cwd": str(self._request.workspace), "includeLayers": True}
        )
        if response is None:
            return False
        config = _dict(_dict(response.get("result"), "config result").get("config"), "config")
        return _config_fingerprint(config) == snapshot.config_digest

    def _start_turn(self) -> str:
        assert self._thread_id is not None
        message = self._request.message
        if self._request.inputs:
            paths = [str(artifact.path) for artifact in self._request.inputs]
            message += "\nRead the input artifacts at these absolute paths.\n" + json.dumps(paths)
        self._turn_dispatched = True
        response = self._send_request(
            "turn/start",
            {
                "threadId": self._thread_id,
                "input": [{"type": "text", "text": message}],
            },
        )
        if response is None or self._result is not None:
            raise ValueError("turn operation did not complete")
        turn = _dict(_dict(response.get("result"), "turn result").get("turn"), "turn")
        turn_id = _string(turn.get("id"), "turn id")
        if turn.get("status") != "inProgress":
            raise ValueError("turn did not start in progress")
        self._turn_id = turn_id
        self._emit("session", {"session_id": self._thread_id, "turn_id": turn_id})
        for method, params in self._early_events:
            if self._result is not None:
                break
            self._handle_notification(method, params)
        self._early_events.clear()
        return turn_id

    def _pump_terminal(self) -> None:
        while self._result is None:
            if self._native_outcome is not None:
                native = self._native_outcome
                self._finish(native.outcome, native.category)
                return
            if self._cancel_intent.is_set():
                self._interrupt()
                return
            remaining = self._deadline - time.monotonic()
            if remaining <= 0:
                self._interrupt(timed_out=True)
                return
            line = self._process.read_line(min(0.05, remaining))
            if getattr(self._process, "stream_failure", False):
                self._finish("failed", "protocol_error")
                return
            if line is None:
                if self._process.wait(0) is not None:
                    self._finish("unknown", "lost_terminal")
                    return
                continue
            if not line.endswith("\n"):
                self._finish("failed", "protocol_error")
                return
            try:
                message = decode_message(line)
            except ValueError:
                self._finish("failed", "protocol_error")
                return
            self._dispatch(message)

    def _interrupt(self, *, timed_out: bool = False) -> None:
        if self._thread_id and self._turn_id and not self._interrupt_sent:
            self._interrupt_sent = True
            request_id = self._next_id
            self._next_id += 1
            self._write(
                {
                    "id": request_id,
                    "method": "turn/interrupt",
                    "params": {"threadId": self._thread_id, "turnId": self._turn_id},
                }
            )
            deadline = time.monotonic() + self._grace_seconds
            while time.monotonic() < deadline and self._native_outcome is None:
                line = self._process.read_line(min(0.05, deadline - time.monotonic()))
                if line is None:
                    if self._process.wait(0) is not None:
                        break
                    continue
                if not line.endswith("\n"):
                    break
                try:
                    message = decode_message(line)
                except ValueError:
                    break
                self._dispatch(message)
        if self._native_outcome is not None:
            native = self._native_outcome
            if timed_out and native.outcome == "cancelled":
                self._finish("timed_out", "timeout")
            else:
                self._finish(native.outcome, native.category)
            return
        self._finish("unknown", "timeout" if timed_out else "lost_terminal")

    def _finish(
        self,
        outcome: Outcome,
        category: str,
        extra_observations: Mapping[str, object] | None = None,
    ) -> None:
        if self._result is not None:
            return
        try:
            self._process.close()
            return_code = self._process.wait(0)
            cleanup_confirmed = return_code is not None and getattr(
                self._process, "cleanup_confirmed", True
            )
        except BaseException:
            return_code = None
            cleanup_confirmed = False
        native = self._native_outcome
        final_outcome = outcome
        final_category = category
        if self._turn_dispatched and native is None and category != "auth_failure":
            final_outcome = "unknown"
        if self._observer_error:
            final_outcome = "unknown"
            final_category = "observer_error"
        if final_outcome == "succeeded" and not cleanup_confirmed:
            final_outcome = "unknown"
            final_category = "cleanup_unconfirmed"
        if native is not None and final_outcome != native.outcome:
            native_evidence = {
                "native_outcome": native.outcome,
                "native_error_category": native.category,
            }
            extra_observations = {**(extra_observations or {}), **native_evidence}
        session = (
            SessionRef("codex", self._request.ref.workspace, self._thread_id, self._turn_id)
            if self._thread_id is not None
            else None
        )
        observations: dict[str, object] = {
            "codex_version": CODEX_VERSION,
            "thread_id": self._thread_id,
            "turn_id": self._turn_id,
        }
        if self._reported_model is not None:
            observations["reported_model"] = self._reported_model
        if self._reported_model_provider is not None:
            observations["reported_model_provider"] = self._reported_model_provider
        if getattr(self._process, "stderr_overflow", False):
            observations["stderr_overflow"] = True
        if extra_observations:
            observations.update(extra_observations)
        if self._observer_error:
            observations["observer_error"] = True
        if final_outcome in {"succeeded", "failed", "cancelled", "timed_out"}:
            self._emit(
                "terminal", {"outcome": final_outcome, "cleanup_confirmed": cleanup_confirmed}
            )
        if self._observer_error:
            final_outcome = "unknown"
            final_category = "observer_error"
            observations["observer_error"] = True
        self._result = RunnerResult(
            final_outcome,
            final_category,
            return_code,
            session,
            cleanup_confirmed,
            (_safe_observations(observations),),
        )
        self._completed.set()

    def _run(self) -> None:
        try:
            process = getattr(self._process, "spawn_evidence", None)
            if process is not None:
                self._emit("process", {"pid": process[0], "identity": process[1]})
            if self._cancel_intent.is_set():
                self._finish("unknown", "cancelled_before_thread")
                return
            self._reported_model = None
            self._reported_model_provider = None
            initialize = self._send_request(
                "initialize",
                {"clientInfo": {"name": "flowforge", "version": CODEX_VERSION}},
            )
            if initialize is None or self._result is not None:
                return
            self._validate_initialize(initialize)
            self._write({"method": "initialized"})
            if not self._config_matches_snapshot():
                self._finish("failed", "native_config_drift")
                return
            self._start_thread()
            if self._result is not None:
                return
            snapshot = self._request.snapshot
            if snapshot.resolved_from.get("model") == "native_verified":
                if self._reported_model != snapshot.model:
                    self._finish("failed", "native_config_drift")
                    return
            if self._cancel_intent.is_set():
                self._finish("unknown", "cancelled_before_turn")
                return
            self._start_turn()
            self._pump_terminal()
        except (ValueError, TypeError) as error:
            if self._result is None:
                self._finish("failed", "protocol_unverified", {"reason": str(error)})
        except BaseException:
            if self._result is None:
                self._finish("unknown", "adapter_error")


class CodexConfigProbe:
    """Bounded initialize/config-read exchange without thread or turn dispatch."""

    def __init__(
        self, process: CodexProcess, context: object, workspace: Path, timeout: float
    ) -> None:
        self._process = process
        self._context = context
        self._workspace = workspace
        self._deadline = time.monotonic() + timeout
        self._next_id = 1

    def _exchange(self, method: str, params: Mapping[str, Any]) -> Mapping[str, Any]:
        request_id = self._next_id
        self._next_id += 1
        self._process.send({"id": request_id, "method": method, "params": dict(params)})
        while time.monotonic() < self._deadline:
            line = self._process.read_line(min(0.05, self._deadline - time.monotonic()))
            if line is None:
                if self._process.wait(0) is not None:
                    raise TimeoutError("Codex config process ended before response")
                continue
            if not line.endswith("\n"):
                raise ValueError("malformed Codex protocol line")
            message = decode_message(line)
            message_id = message.get("id")
            if message_id is not None and isinstance(message.get("method"), str):
                self._process.send(
                    {
                        "id": message_id,
                        "error": {
                            "code": METHOD_NOT_FOUND,
                            "message": "FlowForge config probe has no interaction handler",
                        },
                    }
                )
                raise RuntimeError("unsupported Codex server request")
            if message_id != request_id:
                continue
            if "error" in message:
                raise RuntimeError("Codex config request failed")
            return _dict(message.get("result"), "result")
        raise TimeoutError("Codex config response timed out")

    def read(self) -> Mapping[str, object]:
        try:
            initialize = self._exchange(
                "initialize",
                {"clientInfo": {"name": "flowforge", "version": CODEX_VERSION}},
            )
            _verify_initialize(initialize, self._context)
            self._process.send({"method": "initialized"})
            response = self._exchange(
                "config/read", {"cwd": str(self._workspace), "includeLayers": True}
            )
            result = _dict(response, "config result")
            config = _dict(result.get("config"), "config")
            origins = _dict(result.get("origins"), "config origins")
            model = config.get("model")
            if model is not None and not isinstance(model, str):
                raise ValueError("reported model is invalid")
            return MappingProxyType(
                {
                    "reported_model": model,
                    "reported_model_source": "config/read response",
                    "observed_provider_model": None,
                    "config_digest": _config_fingerprint(config),
                    "instruction_sources_complete": False,
                    "config_origin_count": len(origins),
                }
            )
        finally:
            self._process.close()


def _static_capabilities(home: Path) -> dict[str, Capability]:
    home_available = home.is_absolute() and home.is_dir()
    return {
        "streaming": Capability(
            "supported", "pinned 0.174.0 offline stdio fixture; native unverified", CODEX_VERSION
        ),
        "cancel": Capability(
            "supported",
            "pinned interrupt/TERM/KILL fixture; live native unverified",
            CODEX_VERSION,
        ),
        "timeout": Capability(
            "supported", "pinned bounded timeout fixture; live native unverified", CODEX_VERSION
        ),
        "resume": Capability(
            "unverified",
            "protocol request shape pinned; durable replay evidence unverified",
            CODEX_VERSION,
        ),
        "inspect": Capability(
            "unverified", "no durable attempt reconciliation evidence", CODEX_VERSION
        ),
        "auth": Capability("unverified", "no native auth evidence", CODEX_VERSION),
        "model": Capability(
            "unverified", "native model is not read by the static probe", CODEX_VERSION
        ),
        "instructions": Capability(
            "unverified", "native instructions are not read by the static probe", CODEX_VERSION
        ),
        "config": Capability(
            "unverified", "native config is not read by the static probe", CODEX_VERSION
        ),
        "codex_home": Capability(
            "supported" if home_available else "unsupported",
            "explicit CODEX_HOME is an existing directory"
            if home_available
            else "codex_home is not an existing directory",
            CODEX_VERSION,
        ),
        "native_roles": Capability("unverified", "no native role evidence", CODEX_VERSION),
        "subagents": Capability("unverified", "no native subagent evidence", CODEX_VERSION),
        "skills": Capability("unverified", "no native skills evidence", CODEX_VERSION),
        "tools": Capability("unverified", "no native tool evidence", CODEX_VERSION),
        "usage": Capability("unverified", "no native usage evidence", CODEX_VERSION),
    }


def _verified_snapshot_capabilities() -> dict[str, Capability]:
    return {
        name: Capability(
            "supported",
            f"verified step snapshot provides native {name} evidence",
            CODEX_VERSION,
        )
        for name in ("model", "instructions", "config")
    }


def _fixture_capabilities() -> dict[str, Capability]:
    return {
        name: Capability(
            "supported",
            "explicitly injected offline Codex process fixture; native unverified",
            CODEX_VERSION,
        )
        for name in ("model", "instructions", "config")
    }


class CodexRunner:
    """Offline-tested Codex App Server runner with explicit process injection."""

    def __init__(
        self,
        context: RuntimeContext | object | None = None,
        *,
        process_factory: CodexProcessFactory | None = None,
        interrupt_grace_seconds: float = DEFAULT_INTERRUPT_GRACE_SECONDS,
    ) -> None:
        self._context = context
        self._process_factory = process_factory or SubprocessCodexProcessFactory(
            close_grace_seconds=interrupt_grace_seconds
        )
        self._interrupt_grace_seconds = interrupt_grace_seconds

    def _context_report(self, context: object) -> tuple[bool, tuple[str, ...], str | None, Path]:
        try:
            executable = _context_codex(context)
            home = _context_codex_home(context)
        except ValueError as error:
            return False, (str(error),), None, Path()
        reasons = []
        if (
            isinstance(self._process_factory, SubprocessCodexProcessFactory)
            and shutil.which(executable) is None
        ):
            reasons.append("Codex executable not found")
        if not home.exists() or not home.is_dir():
            reasons.append("codex_home is not an existing directory")
        version = (
            None
            if isinstance(self._process_factory, SubprocessCodexProcessFactory)
            else CODEX_VERSION
        )
        return not reasons, tuple(reasons), version, home

    def probe(self, context: RuntimeContext) -> RunnerReport:
        selected = context if context is not None else self._context
        if selected is None:
            return RunnerReport(False, ("Codex runtime context is required",), {}, None)
        available, reasons, version, home = self._context_report(selected)
        return RunnerReport(available, reasons, _static_capabilities(home), version)

    def preflight(self, request: RunnerRequest) -> RunnerReport:
        validate_request(request, "codex")
        timeout = request.timeout if request.timeout is not None else DEFAULT_TIMEOUT_SECONDS
        if not math.isfinite(timeout) or timeout <= 0:
            return RunnerReport(False, ("Codex timeout must be positive",), {}, CODEX_VERSION)
        if request.snapshot.native_binding != "runtime":
            return RunnerReport(
                False, ("Codex native_binding must be 'runtime'",), {}, CODEX_VERSION
            )
        if self._context is not None and hasattr(self._context, "workspace"):
            context_workspace = Path(self._context.workspace).resolve()
            if request.workspace != context_workspace:
                return RunnerReport(
                    False, ("Request belongs to another workspace",), {}, CODEX_VERSION
                )
        available, reasons, _, home = self._context_report(self._context)
        capabilities = _static_capabilities(home)
        if not available:
            return RunnerReport(False, reasons, capabilities, CODEX_VERSION)
        if isinstance(self._process_factory, SubprocessCodexProcessFactory):
            context_queue = getattr(self._context, "tasks_file", None)
            if context_queue is not None and request.ref.queue != str(
                Path(context_queue).resolve()
            ):
                return RunnerReport(
                    False, ("Request belongs to another queue",), capabilities, CODEX_VERSION
                )
            if not snapshot_reusable(request.snapshot):
                return RunnerReport(
                    False,
                    ("Codex native model, instructions and config are unverified",),
                    capabilities,
                    None,
                )
            capabilities.update(_verified_snapshot_capabilities())
        else:
            capabilities.update(_fixture_capabilities())
        return RunnerReport(True, (), capabilities, CODEX_VERSION)

    def _spawn(self, cwd: Path) -> CodexProcess:
        executable = _context_codex(self._context)
        home = _context_codex_home(self._context)
        environment = os.environ.copy()
        environment["CODEX_HOME"] = str(home)
        environment["PWD"] = str(cwd)
        argv = [executable, "app-server", "--stdio"]
        return self._process_factory.spawn(argv, cwd, MappingProxyType(environment))

    def start(self, request: RunnerRequest, sink: EventSink) -> CodexAttempt:
        report = self.preflight(request)
        if not report.available:
            raise RuntimeError("; ".join(report.reasons) or "Codex runner unavailable")
        process = self._spawn(request.workspace)
        timeout = request.timeout if request.timeout is not None else DEFAULT_TIMEOUT_SECONDS
        return CodexAttempt(
            request,
            sink,
            process,
            self._context,
            timeout,
            self._interrupt_grace_seconds,
        )

    def read_native_config(
        self, timeout: float = 5.0, *, cwd: Path | None = None
    ) -> Mapping[str, object]:
        """Run a bounded handshake/config-read; never starts a thread or turn."""
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("timeout must be positive")
        workspace = (cwd or Path(getattr(self._context, "workspace", Path.cwd()))).resolve()
        process = self._spawn(workspace)
        return CodexConfigProbe(process, self._context, workspace, timeout).read()

    def inspect(self, ref: AttemptRef, session: SessionRef | None) -> RunnerResult:
        if session and (session.runner != "codex" or session.workspace != ref.workspace):
            raise ValueError("Session belongs to another runner or workspace")
        return RunnerResult("unknown", "no_evidence", None, session, False, ())
