"""Pure workflow selection. A logical review always belongs to a separate run."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any

# Legacy uses the project's own workflow, never a copy of the bundled steps.json.
_STEPS = {
    "legacy": (),
    "small-fix": ("quick-fix", "review"),
    "standard": ("grounded", "execution", "review"),
    "full": ("concept", "grounded", "execution", "review"),
}
PROFILE_IDS = tuple(_STEPS)


def validate_profile(value: object) -> str:
    """Only operator-selectable profiles; repair requires the FP-08 review path."""
    if not isinstance(value, str) or value not in PROFILE_IDS:
        raise ValueError(f"Unsupported workflow profile; expected one of {', '.join(PROFILE_IDS)}")
    return value


def _digest(data: dict[str, Any]) -> str:
    raw = json.dumps(data, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(raw.encode()).hexdigest()


@dataclass(frozen=True)
class WorkflowProfile:
    id: str
    source: str
    steps: tuple[str, ...]
    version: int = 1

    def _identity(self, steps: tuple[str, ...]) -> dict[str, Any]:
        return {
            "profile_id": self.id,
            "profile_version": self.version,
            "source": self.source,
            "steps": list(steps),
        }

    def snapshot(self) -> dict[str, Any]:
        data = self._identity(self.steps)
        data["workflow_digest"] = _digest({"version": self.version, "steps": self.steps})
        data["snapshot_digest"] = _digest(data)
        return data

    @property
    def digest(self) -> str:
        return str(self.snapshot()["snapshot_digest"])

    def prefix_digest(self, step_id: str) -> str:
        """Combine with native step fingerprints; later steps cannot change this prefix."""
        end = self.steps.index(step_id) + 1
        return _digest(self._identity(self.steps[:end]))


def resolve_profile(
    task_profile: str | None = None,
    project_profile: str | None = None,
    *,
    repair: bool = False,
    legacy_steps: tuple[str, ...] = (),
) -> WorkflowProfile:
    """Validate both layers, even a shadowed default. Never infer from task text."""
    if project_profile is not None:
        validate_profile(project_profile)
    if task_profile is not None:
        validate_profile(task_profile)
    if repair:
        return WorkflowProfile("repair", "repair", ("repair", "review"))
    if task_profile is not None:
        selected, source = task_profile, "task"
    elif project_profile is not None:
        selected, source = project_profile, "project"
    else:
        selected, source = "legacy", "default"
    steps = tuple(legacy_steps) if selected == "legacy" else _STEPS[selected]
    return WorkflowProfile(selected, source, steps)
