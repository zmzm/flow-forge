"""Read-only delegation evidence: operator reports bound to files and selected profiles."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import stat
import subprocess
from collections.abc import Mapping
from pathlib import Path, PurePosixPath
from typing import Any

from flowforge_config import RuntimeContext
from flowforge_delegation import bounded_evidence, literal_path, plan_delegation
from flowforge_pool_identity import IdentityConflict, read_valid_identity
from flowforge_pool_migration import read_task_policy
from flowforge_profile_selection import profile_binding
from flowforge_run_evidence import digest_mapping
from flowforge_run_workspace import _task_file
from flowforge_storage import read_tasks_jsonl

_MAX_DOCUMENT = 128 * 1024
_MAX_EVIDENCE_FILE = 2 * 1024 * 1024
_METRICS = ("tokens", "cost_usd", "duration_sec", "rework_count")
_AUDIT_VERSION = 2
_SHA = re.compile(r"[0-9a-f]{40,64}")


def _mapping(value: object, label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be a JSON object")
    return value


def _unique_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate JSON key: {key}")
        result[key] = value
    return result


def _read_bounded(path: Path, limit: int) -> bytes:
    if path.is_symlink() or not stat.S_ISREG(path.stat().st_mode):
        raise ValueError(f"Expected regular file: {path.name}")
    with path.open("rb") as stream:
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise ValueError(f"File exceeds the evidence size limit: {path.name}")
    return raw


def read_document(path: Path) -> dict[str, Any]:
    return _mapping(
        json.loads(_read_bounded(path, _MAX_DOCUMENT), object_pairs_hook=_unique_pairs), path.name
    )


def _git(workspace: Path, *args: str) -> bytes:
    try:
        return subprocess.run(
            ["git", "-c", "core.fsmonitor=false", "-C", str(workspace), *args],
            env={
                **{k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
                "GIT_OPTIONAL_LOCKS": "0",
            },
            capture_output=True,
            check=True,
            timeout=10,
        ).stdout
    except (OSError, subprocess.SubprocessError) as error:
        raise ValueError("A readable Git checkout with a committed HEAD is required") from error


def read_task(context: RuntimeContext, task_id: str) -> dict[str, Any]:
    matches = [row for row in read_tasks_jsonl(context.tasks_file) if str(row.get("id")) == task_id]
    if len(matches) != 1:
        raise ValueError(f"Expected exactly one queue row for task: {task_id}")
    return matches[0]


def _task_subject(context: RuntimeContext, task: dict[str, Any]) -> tuple[dict[str, Any], str]:
    if task.get("source_missing") or task.get("source_changed"):
        raise ValueError("Task source is missing or changed; sync and reset as needed")
    if not isinstance(task.get("task_file"), str) or not task["task_file"].strip():
        raise ValueError("Task requires a non-empty task_file")

    try:
        binding = read_valid_identity(context)
        platform = any(
            key in task
            for key in ("platform_task_ref", "platform_schema_version", "platform_policy")
        )
        if platform or binding is not None:
            policy = read_task_policy(context, task)
            task_ref = {"kind": "platform", **task["platform_task_ref"]}
            expected_hash = policy.source_hash
        else:
            task_ref = {
                "kind": "legacy",
                "registration": context.project_id,
                "local_id": task["id"],
            }
            expected_hash = task.get("source_hash")
    except IdentityConflict as error:
        raise ValueError(f"Invalid task identity: {error}") from error

    path = _task_file(context, task)
    source_digest = hashlib.sha256(_read_bounded(path, _MAX_EVIDENCE_FILE)).hexdigest()
    if (
        context.tasks_dir is not None or expected_hash is not None
    ) and expected_hash != source_digest:
        raise ValueError("Task source changed; sync and explicitly reset")
    task_ref.update(
        workspace=str(context.workspace.resolve()),
        queue=str(context.tasks_file.resolve()),
        source=str(path),
    )
    return task_ref, source_digest


def _context(
    context: RuntimeContext, task: dict[str, Any], request: dict[str, Any]
) -> dict[str, Any]:
    workspace = context.workspace.resolve()
    top = Path(os.fsdecode(_git(workspace, "rev-parse", "--show-toplevel").strip())).resolve()
    if top != workspace or _git(workspace, "status", "--porcelain", "--untracked-files=normal"):
        raise ValueError("Delegation evidence requires the project Git root and a clean checkout")
    head = _git(workspace, "rev-parse", "HEAD").decode("ascii").strip()
    if not _SHA.fullmatch(head):
        raise ValueError("Git did not provide a complete commit fingerprint")
    task_ref, source_digest = _task_subject(context, task)
    return {
        "project": context.project_id,
        "task": task["id"],
        "commit": head,
        "task_ref": task_ref,
        "source_sha256": source_digest,
        "profile_sha256": digest_mapping(profile_binding(context, task)),
        "need": request.get("need"),
        "scope": request.get("scope"),
    }


def _path(workspace: Path, raw: object, scope: object) -> tuple[str, Path]:
    raw = literal_path(raw)
    path = PurePosixPath(raw)
    if isinstance(scope, str) and scope != ".":
        under = PurePosixPath(scope)
        if path != under and not path.is_relative_to(under):
            raise ValueError(f"Evidence is outside the named research scope: {raw}")
    target = workspace
    for part in path.parts:
        target = target / part
        if target.is_symlink():
            raise ValueError(f"Evidence cannot use a symlink: {raw}")
    return raw, target


def _checked_ref(
    workspace: Path, value: dict[str, Any], scope: object
) -> tuple[str, int | None, str]:
    name, path = _path(workspace, value.get("path"), scope)
    tracked = _git(workspace, "--literal-pathspecs", "ls-files", "-z", "--", name)
    if os.fsencode(name) not in tracked.split(b"\0"):
        raise ValueError(f"Expected tracked evidence file: {name}")
    raw = _read_bounded(path, _MAX_EVIDENCE_FILE)
    line = value.get("line")
    if "line" in value and (type(line) is not int or line < 1 or line > len(raw.splitlines())):
        raise ValueError(f"Evidence line does not exist: {name}:{line}")
    return name, line, hashlib.sha256(raw).hexdigest()


def _bind_evidence(
    workspace: Path, value: object, scope: object, *, required: bool
) -> list[dict[str, Any]]:
    if not isinstance(value, list) or len(value) > 5 or (required and not value):
        raise ValueError(
            "Provide up to five evidence references; delegated research needs at least one"
        )
    refs = []
    seen = set()
    for ref in bounded_evidence(value):
        name, line, digest = _checked_ref(workspace, ref, scope)
        if (name, line) in seen:
            raise ValueError("Duplicate evidence reference")
        seen.add((name, line))
        refs.append({**ref, "sha256": digest})
    return refs


def _from_previous(
    workspace: Path, previous: dict[str, Any], binding: dict[str, Any]
) -> list[dict[str, Any]]:
    if (
        type(previous.get("audit_version")) is not int
        or previous["audit_version"] != _AUDIT_VERSION
        or previous.get("subject") != binding
    ):
        raise ValueError("Prior audit is for a different task, commit, scope, or profile")
    refs = previous.get("evidence")
    if not isinstance(refs, list):
        raise ValueError("Prior audit has no reusable evidence")
    raw = [
        {key: value for key, value in _mapping(ref, "Prior evidence").items() if key != "sha256"}
        for ref in refs
    ]
    checked = _bind_evidence(workspace, raw, binding["scope"], required=True)
    if checked != refs:
        raise ValueError("Prior evidence no longer matches the workspace files")
    return raw


def preview_delegation(
    context: RuntimeContext,
    task: dict[str, Any],
    request: dict[str, Any],
    previous: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if "prior_evidence" in request or "reuse_evidence" in request:
        raise ValueError("Reuse evidence only via --reuse-from")
    scope = request.get("scope")
    if "scope" in request:
        if scope != ".":
            _path(context.workspace, scope, None)
    elif request.get("need") != "trivial":
        raise ValueError("Give exploration or diagnostics an explicit research scope")
    selection = {key: value for key, value in request.items() if key != "scope"}
    workspace = context.workspace.resolve()
    subject = _context(context, task, request)
    if previous is not None:
        raw = _from_previous(workspace, previous, subject)
        selection.update(prior_evidence=raw, reuse_evidence=True)
    plan = plan_delegation(selection)
    for worker in plan["workers"]:
        _path(workspace, worker["scope"], None)
    return {
        "subject": subject,
        "plan": plan,
        "plan_sha256": digest_mapping(
            {"version": _AUDIT_VERSION, "subject": subject, "plan": plan}
        ),
    }


def _metrics(value: object) -> dict[str, dict[str, Any]]:
    measurements = _mapping(value, "Metrics")
    if set(measurements) - set(_METRICS):
        raise ValueError("Unknown observation metric")
    mapped = {}
    for name in _METRICS:
        if name not in measurements:
            mapped[name] = {"value": None, "coverage": "unknown", "reason": "not_reported"}
            continue
        row = _mapping(measurements[name], f"Metric {name}")
        if set(row) != {"value", "source", "coverage"}:
            raise ValueError("Metrics require value, source and coverage")
        number = row["value"]
        source = row["source"]
        if (
            type(number) not in (int, float)
            or number < 0
            or number > 10**15
            or not math.isfinite(number)
            or (name in {"tokens", "rework_count"} and type(number) is not int)
            or not isinstance(source, str)
            or not source.strip()
            or len(source) > 200
            or row["coverage"] not in ("complete", "partial")
        ):
            raise ValueError(f"Invalid observation: {name}")
        mapped[name] = row
    return mapped


def _rechecks(
    workspace: Path, report: Mapping[str, Any], evidence: list[dict[str, Any]], scope: object
) -> list[dict[str, Any]]:
    raw = report.get("rechecks", [])
    if not isinstance(raw, list) or len(raw) > 5:
        raise ValueError("Report at most five targeted rechecks")
    checked = []
    for value in raw:
        ref = _mapping(value, "Recheck")
        if (
            not {"reason", "path", "evidence_index"} <= set(ref)
            or set(ref) - {"path", "line", "reason", "evidence_index"}
            or ref["reason"] not in ("critical", "unclear")
            or type(ref["evidence_index"]) is not int
            or not 0 <= ref["evidence_index"] < len(evidence)
        ):
            raise ValueError("A recheck must identify a file and a critical or unclear claim")
        _, _, digest = _checked_ref(workspace, ref, scope)
        checked.append({**ref, "sha256": digest})
    return checked


def audit_delegation(
    context: RuntimeContext,
    task: dict[str, Any],
    request: dict[str, Any],
    report: dict[str, Any],
    previous: dict[str, Any] | None = None,
) -> dict[str, Any]:
    preview = preview_delegation(context, task, request, previous)
    plan = preview["plan"]
    if (
        set(report) - {"owner", "evidence", "rechecks", "metrics", "plan_sha256"}
        or report.get("owner") != plan["owner"]
    ):
        raise ValueError("Report must come from the named research owner")
    if report.get("plan_sha256") != preview["plan_sha256"]:
        raise ValueError("Report must match the original delegation plan fingerprint")
    provided = report.get("evidence", [])
    if previous is not None:
        if provided:
            raise ValueError(
                "Pass reused evidence in --reuse-from, not as a second research report"
            )
        provided = _from_previous(context.workspace, previous, preview["subject"])
    evidence = _bind_evidence(
        context.workspace, provided, preview["subject"]["scope"], required=plan["owner"] != "main"
    )
    return {
        "audit_version": _AUDIT_VERSION,
        **preview,
        "owner": plan["owner"],
        "evidence": evidence,
        "rechecks": _rechecks(context.workspace, report, evidence, preview["subject"]["scope"]),
        "observations": _metrics(report.get("metrics", {})),
        "evidence_status": "references_verified",
        "native_execution_verified": False,
        "savings_verified": False,
    }
