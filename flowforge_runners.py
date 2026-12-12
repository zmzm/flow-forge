"""Runner contracts independent of the pipeline, storage and native transports.

Only adapters dispatch native work. Runner success is evidence for the pipeline;
required artifacts and task completion remain the pipeline's responsibility.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from importlib import import_module
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Literal, Protocol

if TYPE_CHECKING:
    from flowforge_config import RuntimeContext

Outcome = Literal["succeeded", "failed", "cancelled", "timed_out", "unknown"]
CapabilityState = Literal["supported", "unsupported", "unverified"]


def _freeze(value: object) -> object:
    if isinstance(value, Mapping):
        return _freeze_mapping(value)
    if isinstance(value, (list, tuple)):
        return tuple(_freeze(item) for item in value)
    if value is None or isinstance(value, (str, bool, int, float)):
        return value
    raise TypeError("Runner payloads require JSON-compatible values")


def _freeze_mapping(value: Mapping[str, object]) -> Mapping[str, object]:
    if not all(isinstance(key, str) for key in value):
        raise TypeError("Runner payload keys must be strings")
    return MappingProxyType({key: _freeze(item) for key, item in value.items()})


@dataclass(frozen=True)
class AttemptRef:
    workspace: str
    queue: str
    task_id: str
    attempt_id: str
    request_id: str | None

    def __post_init__(self) -> None:
        object.__setattr__(self, "workspace", str(Path(self.workspace).resolve()))
        object.__setattr__(self, "queue", str(Path(self.queue).resolve()))


@dataclass(frozen=True)
class SessionRef:
    runner: str
    workspace: str
    native_id: str
    turn_id: str | None

    def __post_init__(self) -> None:
        object.__setattr__(self, "workspace", str(Path(self.workspace).resolve()))


@dataclass(frozen=True)
class Capability:
    state: CapabilityState
    evidence: str
    version: str | None


@dataclass(frozen=True)
class RunnerReport:
    available: bool
    reasons: tuple[str, ...]
    capabilities: Mapping[str, Capability]
    version: str | None

    def __post_init__(self) -> None:
        object.__setattr__(self, "capabilities", MappingProxyType(dict(self.capabilities)))


@dataclass(frozen=True)
class ArtifactRef:
    name: str
    path: Path
    digest: str | None
    required: bool


@dataclass(frozen=True)
class StepSnapshot:
    role: str
    runner: str
    native_binding: str
    model: str | None
    instructions_digest: str | None
    config_digest: str | None
    resolved_from: Mapping[str, str]
    digest: str
    requires: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        object.__setattr__(self, "resolved_from", MappingProxyType(dict(self.resolved_from)))
        object.__setattr__(self, "requires", frozenset(self.requires))


@dataclass(frozen=True)
class RunnerRequest:
    ref: AttemptRef
    step_id: str
    workspace: Path
    message: str
    inputs: tuple[ArtifactRef, ...]
    outputs: tuple[ArtifactRef, ...]
    snapshot: StepSnapshot
    permission_refs: tuple[str, ...]
    timeout: float | None
    resume: SessionRef | None
    runtime_workspace: Path | None = None

    def __post_init__(self) -> None:
        workspace = self.workspace.resolve()
        object.__setattr__(self, "workspace", workspace)
        runtime_workspace = workspace if self.runtime_workspace is None else self.runtime_workspace
        runtime_workspace = runtime_workspace.resolve()
        object.__setattr__(self, "runtime_workspace", runtime_workspace)
        if str(workspace) != self.ref.workspace:
            raise ValueError("Attempt workspace does not match request workspace")
        if self.resume and (
            self.resume.runner != self.snapshot.runner
            or self.resume.workspace != self.ref.workspace
        ):
            raise ValueError("Resume session belongs to another runner or workspace")


@dataclass(frozen=True)
class RunnerEvent:
    ref: AttemptRef
    step_id: str
    sequence: int
    timestamp: str
    kind: str
    payload: Mapping[str, object]
    schema_version: int = field(default=1, init=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "payload", _freeze_mapping(self.payload))


@dataclass(frozen=True)
class RunnerResult:
    outcome: Outcome
    error_category: str | None
    return_code: int | None
    session: SessionRef | None
    cleanup_confirmed: bool
    observations: tuple[Mapping[str, object], ...]

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "observations", tuple(_freeze_mapping(item) for item in self.observations)
        )


EventSink = Callable[[RunnerEvent], None]


def process_identity(pid: int) -> str | None:
    """Return Linux boot and start-time evidence for the adapter's own child."""
    try:
        boot = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()
        status = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
        # The command name may contain spaces and closing parentheses.
        started = status.rpartition(")")[2].split()[19]
    except (OSError, UnicodeError, IndexError):
        return None
    return f"{boot}:{started}" if boot and started.isascii() and started.isdigit() else None


class RunnerAttempt(Protocol):
    def cancel(self) -> None: ...
    def wait(self) -> RunnerResult: ...
    def close(self) -> None: ...


class Runner(Protocol):
    def probe(self, context: RuntimeContext) -> RunnerReport: ...
    def preflight(self, request: RunnerRequest) -> RunnerReport: ...
    def start(self, request: RunnerRequest, sink: EventSink) -> RunnerAttempt: ...
    def inspect(self, ref: AttemptRef, session: SessionRef | None) -> RunnerResult: ...


def validate_request(request: RunnerRequest, runner: str) -> None:
    """Reject foreign runner/session references before any adapter dispatch."""
    if request.snapshot.runner != runner:
        raise ValueError("Request belongs to another runner")
    if request.resume and (
        request.resume.runner != runner or request.resume.workspace != request.ref.workspace
    ):
        raise ValueError("Resume session belongs to another runner or workspace")


def get_runner(name: str, *, context: RuntimeContext | None = None, **options: Any) -> Runner:
    """Import only the selected adapter; no probing or native dispatch here."""
    adapters = {
        "opencode": ("flowforge_opencode", "OpenCodeRunner"),
        "codex": ("flowforge_codex", "CodexRunner"),
    }
    if name not in adapters:
        raise ValueError(f"Unknown runner: {name}")
    module_name, class_name = adapters[name]
    adapter = getattr(import_module(module_name), class_name)
    return adapter(context=context, **options)


def project_legacy_event(event: RunnerEvent) -> dict[str, Any] | None:
    """Project safe output/session diagnostics; pipeline owns progress events.

    Unknown observations, terminal outcomes and interaction metadata cannot
    manufacture legacy step_done/run_done events or expose arbitrary payloads.
    """
    if event.kind == "session":
        session_id = event.payload.get("session_id")
        if isinstance(session_id, str):
            return {"kind": "session", "session_id": session_id}
    kinds = {
        "output": "line",
        "line": "line",
        "diagnostic": "line",
        "command": "command",
        "error": "error",
    }
    kind = kinds.get(event.kind)
    text = event.payload.get("text")
    if kind and isinstance(text, str):
        return {"kind": kind, "text": text}
    return None
