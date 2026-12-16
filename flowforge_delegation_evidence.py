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
from flowforge_profile_selection import profile_binding
from flowforge_run_evidence import digest_mapping

_MAX_DOCUMENT = 128 * 1024
_MAX_EVIDENCE_FILE = 2 * 1024 * 1024
_METRICS = ("tokens", "cost_usd", "duration_sec", "rework_count")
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
    source = Path(task["task_file"])
    source = source if source.is_absolute() else workspace / source
    return {
        "project": context.project_id,
        "task": task["id"],
        "commit": head,
        "source_sha256": hashlib.sha256(_read_bounded(source, _MAX_EVIDENCE_FILE)).hexdigest(),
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
    _git(workspace, "ls-files", "--error-unmatch", "--", name)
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
    if previous.get("audit_version") != 1 or previous.get("subject") != binding:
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
    return {"subject": subject, "plan": plan}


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


def _rechecks(workspace: Path, report: Mapping[str, Any]) -> list[dict[str, Any]]:
    raw = report.get("rechecks", [])
    if not isinstance(raw, list) or len(raw) > 5:
        raise ValueError("Report at most five targeted rechecks")
    checked = []
    for value in raw:
        ref = _mapping(value, "Recheck")
        if (
            not {"reason", "path"} <= set(ref)
            or set(ref) - {"path", "line", "reason"}
            or ref["reason"] not in ("critical", "unclear")
        ):
            raise ValueError("A recheck must identify a file and a critical or unclear claim")
        _checked_ref(workspace, ref, None)
        checked.append(ref)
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
        set(report) - {"owner", "evidence", "rechecks", "metrics"}
        or report.get("owner") != plan["owner"]
    ):
        raise ValueError("Report must come from the named research owner")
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
        "audit_version": 1,
        **preview,
        "owner": plan["owner"],
        "evidence": evidence,
        "rechecks": _rechecks(context.workspace, report),
        "observations": _metrics(report.get("metrics", {})),
        "evidence_status": "references_verified",
        "native_execution_verified": False,
        "savings_verified": False,
    }
