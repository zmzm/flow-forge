"""Deterministic offline runner fixtures; no subprocess, network or task writes."""

from __future__ import annotations

import json
import queue
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from flowforge_config import RuntimeContext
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
    validate_request,
)


class FakeAttempt:
    def __init__(
        self, request: RunnerRequest, sink: EventSink, outcome: Outcome, cleanup_confirmed: bool
    ) -> None:
        self.request = request
        self.sink = sink
        self.outcome = outcome
        self.cleanup_confirmed = cleanup_confirmed
        self.cancel_intents = 0
        self._result: RunnerResult | None = None

    def cancel(self) -> None:
        if self._result is None and not self.cancel_intents:
            self.cancel_intents = 1

    def wait(self) -> RunnerResult:
        if self._result is None:
            outcome = self.outcome
            if self.cancel_intents and self.cleanup_confirmed and outcome != "unknown":
                outcome = "cancelled"
            if not self.cleanup_confirmed:
                outcome = "unknown"
            category = {"timed_out": "timeout", "unknown": "lost_terminal", "failed": "fixture"}
            self._result = RunnerResult(
                outcome,
                category.get(outcome),
                0 if outcome == "succeeded" else None,
                self.request.resume,
                self.cleanup_confirmed,
                (),
            )
            try:
                self.sink(
                    RunnerEvent(
                        self.request.ref,
                        self.request.step_id,
                        1,
                        datetime.now(timezone.utc).isoformat(),
                        "observation" if outcome == "unknown" else "terminal",
                        {"outcome": outcome, "cleanup_confirmed": self.cleanup_confirmed},
                    )
                )
            except BaseException:
                self._result = RunnerResult(
                    "unknown",
                    "observer_error",
                    None,
                    self.request.resume,
                    self.cleanup_confirmed,
                    ({"native_outcome": outcome},),
                )
        return self._result

    def close(self) -> None:
        self.cancel()
        self.wait()

    def __enter__(self) -> FakeAttempt:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()


class FakeRunner:
    def __init__(
        self, *, outcome: Outcome = "succeeded", duration: float = 0, cleanup_confirmed: bool = True
    ) -> None:
        self.outcome = outcome
        self.duration = duration
        self.cleanup_confirmed = cleanup_confirmed
        self.start_count = 0

    def probe(self, context: RuntimeContext) -> RunnerReport:
        return RunnerReport(
            True,
            (),
            {
                name: Capability("supported", "deterministic offline fixture only", "1")
                for name in ("streaming", "cancel", "timeout")
            },
            "1",
        )

    def preflight(self, request: RunnerRequest) -> RunnerReport:
        validate_request(request, "fake")
        return RunnerReport(True, (), {}, "1")

    def start(self, request: RunnerRequest, sink: EventSink) -> FakeAttempt:
        self.preflight(request)
        self.start_count += 1
        outcome = self.outcome
        if request.timeout and request.timeout > 0 and self.duration >= request.timeout:
            outcome = "timed_out"
        return FakeAttempt(request, sink, outcome, self.cleanup_confirmed)

    def inspect(self, ref: AttemptRef, session: SessionRef | None) -> RunnerResult:
        return RunnerResult("unknown", "no_evidence", None, session, False, ())


class FakeCodexProcess:
    """In-memory Codex stdio process; no subprocess or network is involved."""

    def __init__(
        self,
        transcript: list[Mapping[str, Any] | None],
        *,
        request_stages: Mapping[int, tuple[int, ...]] | None = None,
        resist_terminate: bool = False,
        stderr_lines: tuple[str, ...] = (),
        stderr_overflow: bool = False,
    ) -> None:
        self.transcript = transcript
        self.request_stages = {1: (0,), 2: (1,), 3: (2, 3, 4), **(request_stages or {})}
        self.resist_terminate = resist_terminate
        self.stderr_lines = stderr_lines
        self.stderr_overflow = stderr_overflow
        self.sent: list[Mapping[str, Any]] = []
        self.argv: list[str] = []
        self.cwd = ""
        self.env: Mapping[str, str] = {}
        self.exited: int | None = None
        self.terminated = 0
        self.killed = 0
        self.closed = False
        self._request_count = 0
        self._outgoing: queue.Queue[str | None] = queue.Queue(maxsize=256)
        self._stderr: queue.Queue[str | None] = queue.Queue(maxsize=256)
        for line in reversed(stderr_lines):
            try:
                self._stderr.put_nowait(line)
            except queue.Full:
                self.stderr_overflow = True

    def send(self, message: Mapping[str, Any]) -> None:
        self.sent.append(dict(message))
        if "id" not in message or "method" not in message:
            return
        self._request_count += 1
        indices = self.request_stages.get(self._request_count, ())
        for index in indices:
            if index < len(self.transcript):
                message = self.transcript[index]
                if message is None:
                    self._outgoing.put_nowait(None)
                else:
                    line = (
                        message
                        if isinstance(message, str)
                        else json.dumps(message, separators=(",", ":"))
                    )
                    self._outgoing.put_nowait(line + "\n")
        final_index = len(self.transcript) - 1
        if indices and indices[-1] == final_index:
            final_message = self.transcript[final_index]
            if final_message is None or (
                isinstance(final_message, dict) and "method" in final_message
            ):
                self._outgoing.put_nowait(None)

    def read_line(self, timeout: float) -> str | None:
        try:
            line = self._outgoing.get(timeout=timeout)
        except queue.Empty:
            return None
        if line is None:
            self.exited = 0
        return line

    def read_stderr_line(self, timeout: float) -> str | None:
        try:
            return self._stderr.get(timeout=timeout)
        except queue.Empty:
            return None

    def terminate(self) -> None:
        self.terminated += 1
        if not self.resist_terminate and self.exited is None:
            self.exited = 15

    def kill(self) -> None:
        self.killed += 1
        self.exited = -9

    def wait(self, timeout: float) -> int | None:
        return self.exited

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        if self.exited is None:
            self.terminate()
        if self.exited is None:
            self.kill()
        self._outgoing.put_nowait(None)
        if not self._stderr.full():
            self._stderr.put_nowait(None)


class FakeCodexProcessFactory:
    def __init__(
        self,
        transcript: list[Mapping[str, Any] | None],
        *,
        request_stages: Mapping[int, tuple[int, ...]] | None = None,
        resist_terminate: bool = False,
        stderr_lines: tuple[str, ...] = (),
        stderr_overflow: bool = False,
    ) -> None:
        self.transcript = transcript
        self.request_stages = request_stages
        self.resist_terminate = resist_terminate
        self.stderr_lines = stderr_lines
        self.stderr_overflow = stderr_overflow
        self.processes: list[FakeCodexProcess] = []

    def spawn(self, argv: list[str], cwd: Path, env: Mapping[str, str]) -> FakeCodexProcess:
        process = FakeCodexProcess(
            self.transcript,
            request_stages=self.request_stages,
            resist_terminate=self.resist_terminate,
            stderr_lines=self.stderr_lines,
            stderr_overflow=self.stderr_overflow,
        )
        process.argv = list(argv)
        process.cwd = str(cwd)
        process.env = dict(env)
        self.processes.append(process)
        return process


def load_codex_fixture(path: Path, workspace: Path, codex_home: Path) -> list[Mapping[str, Any]]:
    messages: list[Mapping[str, Any]] = []
    replacements = {
        "__CODEX_HOME__": str(codex_home),
        "__WORKSPACE__": str(workspace),
    }

    def replace(value: object) -> object:
        if isinstance(value, dict):
            return {key: replace(item) for key, item in value.items()}
        if isinstance(value, list):
            return [replace(item) for item in value]
        if isinstance(value, str) and value in replacements:
            return replacements[value]
        return value

    for raw_line in path.read_text(encoding="utf-8").splitlines():
        message = json.loads(raw_line)
        if not isinstance(message, dict):
            raise AssertionError("Fixture line must be a JSON object")
        messages.append(replace(message))
    return messages
