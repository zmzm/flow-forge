"""Runner binding, configuration resolution and native input fingerprints.

Provenance labels are task_step, task, project, default, step_id, native,
unknown, or a requested value. Requested values are not observed native evidence.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
from collections.abc import Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from flowforge_config import RuntimeContext

from flowforge_models import StepConfig
from flowforge_runners import StepSnapshot
from flowforge_workflows import AGENT_ID_RE, STEP_ID_RE

SUPPORTED_RUNNERS = {"opencode", "codex"}
PLATFORM_POLICY_KEYS = {"schema_version", "overrides", "pool"}
TASK_OVERRIDE_KEYS = {
    "runner",
    "role",
    "native_binding",
    "model",
    "agents",
    "instructions",
    "config",
    "profile",
}


@dataclass(frozen=True)
class TaskPlatformPolicy:
    overrides: dict[str, Any]
    pool: dict[str, Any] | None


CODEX_CRITICAL_CAPABILITIES = frozenset({"model", "instructions", "config", "codex_home"})


def _nonempty(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must be a non-empty string")
    return value.strip()


def _task_overrides(task: Mapping[str, Any]) -> dict[str, Any]:
    return decode_task_platform_policy(task).overrides


def decode_task_platform_policy(task: Mapping[str, Any]) -> TaskPlatformPolicy:
    policy = task.get("platform_policy")
    if policy is None:
        return TaskPlatformPolicy(overrides={}, pool=None)
    if not isinstance(policy, Mapping):
        raise ValueError("Task platform_policy must be an object")
    unknown_policy = set(policy) - PLATFORM_POLICY_KEYS
    if unknown_policy:
        raise ValueError(f"Unsupported platform_policy keys: {', '.join(sorted(unknown_policy))}")
    version = policy.get("schema_version")
    if type(version) is not int or version != 1:
        raise ValueError("platform_policy schema_version must be 1")
    platform_version = task.get("platform_schema_version")
    if platform_version is not None:
        if type(platform_version) is not int or platform_version != 1:
            raise ValueError("platform_schema_version must be 1")
    pool = policy.get("pool")
    if pool is not None and not isinstance(pool, Mapping):
        raise ValueError("platform_policy pool must be an object")
    if pool is not None and platform_version is None:
        raise ValueError("platform_policy pool requires platform_schema_version")
    overrides = policy.get("overrides", {})
    if not isinstance(overrides, Mapping):
        raise ValueError("platform_policy overrides must be an object")
    unknown = set(overrides) - TASK_OVERRIDE_KEYS
    if unknown:
        raise ValueError(f"Unsupported platform policy overrides: {', '.join(sorted(unknown))}")

    result = dict(overrides)
    if "profile" in result:
        from flowforge_profiles import validate_profile

        selection = result["profile"]
        if (
            not isinstance(selection, dict)
            or set(selection) != {"name", "epoch"}
            or type(selection["epoch"]) is not int
            or selection["epoch"] < 1
            or pool is not None
        ):
            raise ValueError("Invalid standalone workflow profile selection")
        if selection["name"] is not None:
            validate_profile(selection["name"])
    if "runner" in result:
        runner = _nonempty(result["runner"], "platform policy runner")
        if runner not in SUPPORTED_RUNNERS:
            raise ValueError(f"Unsupported platform policy runner: {runner}")
        result["runner"] = runner
    if "role" in result:
        role = _nonempty(result["role"], "platform policy role")
        if not STEP_ID_RE.fullmatch(role):
            raise ValueError("platform policy role has an invalid identifier")
        result["role"] = role
    if "native_binding" in result:
        result["native_binding"] = _nonempty(
            result["native_binding"], "platform policy native_binding"
        )
    if "model" in result:
        result["model"] = _nonempty(result["model"], "platform policy model")
    for key in ("instructions", "config"):
        if key not in result:
            continue
        values = result[key]
        if not isinstance(values, list):
            raise ValueError(f"platform policy {key} must be a list of absolute paths")
        paths = []
        for value in values:
            path = _nonempty(value, f"platform policy {key} entry")
            if not Path(path).expanduser().is_absolute():
                raise ValueError(f"platform policy {key} paths must be absolute")
            paths.append(path)
        result[key] = paths
    if "agents" in result and not isinstance(result["agents"], Mapping):
        raise ValueError("platform policy agents must be an object")
    return TaskPlatformPolicy(overrides=result, pool=deepcopy(dict(pool)) if pool else None)


def encode_task_platform_policy(
    overrides: Mapping[str, Any], pool: Mapping[str, Any] | None
) -> dict[str, Any]:
    if not isinstance(overrides, Mapping):
        raise ValueError("platform_policy overrides must be an object")
    if pool is not None and not isinstance(pool, Mapping):
        raise ValueError("platform_policy pool must be an object")
    result: dict[str, Any] = {"schema_version": 1, "overrides": deepcopy(dict(overrides))}
    if pool is not None:
        result["pool"] = deepcopy(dict(pool))
    return result


def _legacy_agent(
    task: Mapping[str, Any], overrides: Mapping[str, Any], step_id: str
) -> str | None:
    legacy = task.get("agents") or {}
    policy = overrides.get("agents") or {}
    if not isinstance(legacy, Mapping):
        raise ValueError("Task field 'agents' must be an object if provided")
    if not isinstance(policy, Mapping):
        raise ValueError("platform policy agents must be an object")
    legacy_value = legacy.get(step_id)
    policy_value = policy.get(step_id)
    if legacy_value is not None and policy_value is not None and legacy_value != policy_value:
        raise ValueError(f"Conflicting task agent overrides for step '{step_id}'")
    value = policy_value if policy_value is not None else legacy_value
    if value is None:
        return None
    agent = _nonempty(value, f"task agent override for step '{step_id}'")
    if not AGENT_ID_RE.fullmatch(agent):
        raise ValueError(f"Invalid agent identifier for step {step_id}: {agent!r}")
    return agent


def _requested_model(
    step: Mapping[str, Any], overrides: Mapping[str, Any]
) -> tuple[str | None, str | None]:
    if step.get("model") is not None:
        return _nonempty(step.get("model"), "step model"), "task_step"
    if overrides.get("model") is not None:
        return _nonempty(overrides.get("model"), "platform policy model"), "task"
    return None, None


def _snapshot_digest(
    *,
    role: str,
    runner: str,
    native_binding: str,
    model: str | None,
    instructions_digest: str | None,
    config_digest: str | None,
    capabilities: frozenset[str],
    runtime: tuple[str, ...],
) -> str:
    payload = {
        "schema_version": 1,
        "role": role,
        "runner": runner,
        "native_binding": native_binding,
        "model": model,
        "instructions_digest": instructions_digest,
        "config_digest": config_digest,
        "required_capabilities": sorted(capabilities),
        "runtime": runtime,
    }
    canonical = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return hashlib.sha256(b"flowforge-step-v1\0" + canonical).hexdigest()


def resolve_step(
    context: RuntimeContext,
    task: Mapping[str, Any],
    step: StepConfig,
    *,
    agent_catalog: Mapping[str, Mapping[str, Any]] | None = None,
) -> StepSnapshot:
    overrides = _task_overrides(task)
    runner = str(step.get("runner") or overrides.get("runner") or "opencode")
    if runner not in SUPPORTED_RUNNERS:
        raise ValueError(f"Unsupported runner: {runner}")
    role = str(step.get("role") or overrides.get("role") or step["id"])
    native_binding = str(step.get("native_binding") or overrides.get("native_binding") or "")
    capabilities = required_capabilities(step, runner=runner)

    resolved_from = {
        "runner": "task_step"
        if step.get("runner")
        else "task"
        if overrides.get("runner")
        else "default"
    }
    instruction_paths = list(overrides.get("instructions", []))
    if runner == "codex":
        if not (step.get("role") or overrides.get("role")) or not STEP_ID_RE.fullmatch(role):
            raise ValueError("Codex step requires an explicit role")
        if native_binding != "runtime":
            raise ValueError("Codex step requires native_binding='runtime'")
        if "agent" in step or "agents" in step:
            raise ValueError("Codex step cannot specify an OpenCode agent")
        if _legacy_agent(task, overrides, step["id"]) is not None:
            raise ValueError("Task agents overrides apply only to OpenCode steps")
        model, model_source = _requested_model(step, overrides)
        if model_source is not None:
            model_source += ":requested"
        resolved_from.update(
            {
                "role": "task_step" if step.get("role") else "task",
                "native_binding": "task_step" if step.get("native_binding") else "task",
                "model": model_source or "unknown",
                "instructions_digest": "task" if "instructions" in overrides else "unknown",
                "config_digest": "task" if "config" in overrides else "unknown",
                "codex_bin": context.codex_source,
                "codex_home": (
                    context.codex_home_source if context.codex_home is not None else "unknown"
                ),
            }
        )
    else:
        task_agent = _legacy_agent(task, overrides, str(step["id"]))
        agent = str(task_agent or step.get("agent") or "")
        if not agent:
            raise ValueError("OpenCode step requires an agent")
        if not AGENT_ID_RE.fullmatch(agent):
            raise ValueError(f"Invalid agent identifier for step {step['id']}: {agent!r}")
        if native_binding and native_binding != agent:
            raise ValueError("OpenCode native_binding must match the effective agent")
        native_binding = agent
        model, model_source = _requested_model(step, overrides)
        if agent_catalog is None and (context.agents_dir is not None or context.project_agents):
            from flowforge_agents import catalog

            agent_catalog = {entry["id"]: entry for entry in catalog(context)}
        entry = agent_catalog.get(agent, {}) if agent_catalog is not None else {}
        agent_path = entry.get("path")
        if isinstance(agent_path, str) and not entry.get("issues"):
            instruction_paths.append(agent_path)
        if model_source is None:
            if agent_catalog is None:
                from pipeline_runner import agent_configured_model

                model = agent_configured_model(agent, context.workspace)
            else:
                declared_model = entry.get("model")
                if isinstance(declared_model, str) and not entry.get("issues"):
                    model = declared_model
            model_source = "native" if model else "unknown"
        resolved_from.update(
            {
                "role": "task_step"
                if step.get("role")
                else "task"
                if overrides.get("role")
                else "step_id",
                "native_binding": "task"
                if task_agent is not None
                else "task_step"
                if step.get("agent")
                else "native",
                "model": model_source or "unknown",
                "instructions_digest": (
                    "task"
                    if "instructions" in overrides
                    else "native_reference"
                    if instruction_paths
                    else "unknown"
                ),
                "config_digest": "task" if "config" in overrides else "unknown",
            }
        )

    instructions_digest = fingerprint_native_inputs(instruction_paths)
    config_digest = fingerprint_native_inputs(overrides.get("config", []))
    if instructions_digest is None:
        resolved_from["instructions_digest"] = "unknown"
    if config_digest is None:
        resolved_from["config_digest"] = "unknown"
    digest = _snapshot_digest(
        role=role,
        runner=runner,
        native_binding=native_binding,
        model=model,
        instructions_digest=instructions_digest,
        config_digest=config_digest,
        capabilities=capabilities,
        runtime=(
            (context.codex, str(context.codex_home or ""))
            if runner == "codex"
            else (context.opencode,)
        ),
    )
    return StepSnapshot(
        role=role,
        runner=runner,
        native_binding=native_binding,
        model=model,
        instructions_digest=instructions_digest,
        config_digest=config_digest,
        resolved_from=resolved_from,
        digest=digest,
        requires=capabilities,
    )


def _reject_constant(value: str) -> None:
    raise ValueError(f"Unsupported JSON constant: {value}")


def _semantic_content(path: Path) -> bytes:
    if not path.is_file():
        raise ValueError("Native input must be a regular file")
    descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as source:
        if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
            raise ValueError("Native input must be a regular file")
        content = source.read()
    if path.suffix.lower() != ".json":
        return content
    value = json.loads(content.decode("utf-8"), parse_constant=_reject_constant)
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode(
        "utf-8"
    )


def fingerprint_native_inputs(paths: Sequence[Path]) -> str | None:
    if not paths:
        return None
    digests = []
    for value in paths:
        path = Path(value)
        try:
            content = _semantic_content(path)
        except (OSError, UnicodeError, ValueError, json.JSONDecodeError, TypeError):
            return None
        digests.append(hashlib.sha256(content).hexdigest())
    payload = json.dumps(
        {"schema_version": 1, "content_digests": digests},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(b"flowforge-native-inputs-v1\0" + payload).hexdigest()


def required_capabilities(step: StepConfig, *, runner: str | None = None) -> frozenset[str]:
    values = step.get("requires", [])
    if not isinstance(values, list):
        raise ValueError("Step requires must be a list")
    capabilities = set()
    for value in values:
        capability = _nonempty(value, "step requires entry")
        capabilities.add(capability)
    if (runner or step.get("runner")) == "codex":
        capabilities.update(CODEX_CRITICAL_CAPABILITIES)
    return frozenset(capabilities)


def snapshot_reusable(snapshot: StepSnapshot) -> bool:
    """Only critical evidence for the effective native runtime permits reuse."""
    evidence = (
        ("model", snapshot.model),
        ("instructions_digest", snapshot.instructions_digest),
        ("config_digest", snapshot.config_digest),
    )
    return all(
        value and snapshot.resolved_from.get(key) == "native_verified" for key, value in evidence
    )
