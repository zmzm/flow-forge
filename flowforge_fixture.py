"""Fixed offline Runner used by the isolated execution pilot."""

from __future__ import annotations

import json
import os
import select
import signal
import subprocess
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import IO

from flowforge_config import RuntimeContext
from flowforge_run_sandbox import build_sandbox_command, sandbox_backend_available
from flowforge_run_workspace import IsolatedRunWorkspace
from flowforge_runners import (
    AttemptRef,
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


class FixtureAttempt:
    def __init__(
        self,
        request: RunnerRequest,
        workspace: IsolatedRunWorkspace,
        sink: EventSink,
        mode: str,
        probe: Path,
    ) -> None:
        self.request = request
        self.workspace = workspace
        self.sink = sink
        self.mode = mode
        self.probe = probe
        self._stop = threading.Event()
        self._seq = 0
        self._started = time.monotonic()
        self._process: subprocess.Popen[bytes] | None = None
        self._namespace_pidfd: int | None = None
        self._log: IO[bytes] | None = None
        self._result: RunnerResult | None = None
        self.session = SessionRef(
            "fixture",
            str(workspace.worktree),
            f"fixture-{request.ref.attempt_id}-{request.step_id}",
            None,
        )

    def _emit(self, kind: str, payload: dict[str, object]) -> None:
        self._seq += 1
        self.sink(
            RunnerEvent(
                self.request.ref,
                self.request.step_id,
                self._seq,
                datetime.now(timezone.utc).isoformat(),
                kind,
                payload,
            )
        )

    def start(self) -> None:
        output = self.request.outputs[0].path
        if output.parent != self.workspace.artifacts:
            raise ValueError("Fixture output must belong to this isolated workspace")
        argv = (
            "/usr/bin/python3",
            "/opt/flowforge/fixture.py",
            "--mode",
            self.mode,
            "--input",
            f"/run/input/{self.request.inputs[0].path.name}",
            "--output",
            f"/artifacts/{output.name}",
            "--neighbor",
            str(self.probe),
        )
        reader, writer = os.pipe()
        try:
            self._log = (self.workspace.logs / f"{self.request.step_id}.log").open("xb")
            self._process = subprocess.Popen(
                build_sandbox_command(
                    self.workspace,
                    argv,
                    info_fd=writer,
                    remaining_input=self.request.inputs[0].path,
                ),
                stdin=subprocess.PIPE,
                stdout=self._log,
                stderr=subprocess.STDOUT,
                close_fds=True,
                pass_fds=(writer,),
                env={},
                start_new_session=True,
            )
        finally:
            os.close(writer)
            if self._process is None:
                os.close(reader)
                self.close()
        try:
            with os.fdopen(reader, "rb") as stream:
                identity = process_identity(self._process.pid)
                if identity is None:
                    raise RuntimeError("Sandbox launcher identity unavailable")
                self._emit("process", {"pid": self._process.pid, "identity": identity})
                if not select.select([stream], [], [], 5)[0]:
                    raise RuntimeError("Sandbox namespace did not start")
                init = _parse_namespace_pid(stream.read(4096))
            self._namespace_pidfd = os.pidfd_open(init)
            self._emit("session", {"session_id": self.session.native_id})
            assert self._process.stdin is not None
            self._process.stdin.write(b"G")
            self._process.stdin.flush()
        except BaseException:
            self.close()
            raise

    def cancel(self) -> None:
        self._stop.set()

    def _kill_namespace(self) -> None:
        if self._namespace_pidfd is None:
            return
        try:
            signal.pidfd_send_signal(self._namespace_pidfd, signal.SIGKILL)
        except ProcessLookupError:
            pass

    def wait(self) -> RunnerResult:
        if self._result is not None:
            return self._result
        process = self._process
        if process is None or self._namespace_pidfd is None:
            raise RuntimeError("Sandbox process was not established")
        outcome: Outcome = "succeeded"
        error = None
        while process.poll() is None:
            timeout = self.request.timeout
            if self._stop.is_set():
                outcome, error = "cancelled", "user_cancel"
            elif timeout is not None and time.monotonic() - self._started >= timeout:
                outcome, error = "timed_out", "timeout"
            if error is not None:
                self._emit(outcome, {})
                self._kill_namespace()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass
                break
            self._stop.wait(0.02)

        cleanup = (
            process.returncode is not None
            and process.returncode >= 0
            and bool(select.select([self._namespace_pidfd], [], [], 1)[0])
        )
        if not cleanup:
            outcome, error = "unknown", "cleanup_unconfirmed"
        elif outcome == "succeeded" and process.returncode != 0:
            outcome, error = "failed", "fixture_failed"
        self._emit("terminal", {"outcome": outcome, "cleanup_confirmed": cleanup})
        self._result = RunnerResult(outcome, error, process.returncode, self.session, cleanup, ())
        return self._result

    def close(self) -> None:
        try:
            if self._process is not None and self._process.poll() is None:
                if self._namespace_pidfd is not None:
                    self._kill_namespace()
                elif self._process.stdin is not None:
                    self._process.stdin.close()
                try:
                    self._process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    self._process.kill()
                    self._process.wait()
        finally:
            if self._process is not None and self._process.stdin is not None:
                self._process.stdin.close()
            if self._namespace_pidfd is not None:
                os.close(self._namespace_pidfd)
                self._namespace_pidfd = None
            if self._log is not None:
                self._log.close()
                self._log = None


class FixtureRunner:
    def __init__(self, workspace: IsolatedRunWorkspace, mode: str, probe: Path) -> None:
        self.workspace = workspace
        self.mode = mode
        self.probe_path = probe

    def probe(self, context: RuntimeContext) -> RunnerReport:
        available, reason = sandbox_backend_available()
        if not hasattr(os, "pidfd_open") or not hasattr(signal, "pidfd_send_signal"):
            available, reason = False, "Linux pidfd support is required"
        return RunnerReport(available, (reason,) if reason else (), {}, "1")

    def preflight(self, request: RunnerRequest) -> RunnerReport:
        validate_request(request, "fixture")
        if request.runtime_workspace != self.workspace.worktree:
            raise ValueError("Fixture request does not use this isolated workspace")
        return self.probe(self.workspace.context)

    def start(self, request: RunnerRequest, sink: EventSink) -> FixtureAttempt:
        attempt = FixtureAttempt(request, self.workspace, sink, self.mode, self.probe_path)
        attempt.start()
        return attempt

    def inspect(self, ref: AttemptRef, session: SessionRef | None) -> RunnerResult:
        return RunnerResult("unknown", "offline_session_not_resumable", None, session, False, ())


def _parse_namespace_pid(data: bytes) -> int:
    result = json.loads(data)["child-pid"]
    if type(result) is not int or result <= 1:
        raise ValueError("Invalid sandbox namespace identity")
    return result
