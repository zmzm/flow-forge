"""Plan bounded delegation without dispatching or claiming native capabilities."""

from __future__ import annotations

import unicodedata
from itertools import combinations
from typing import Any

MAX_AGENTS = 2
MAX_EVIDENCE_ITEMS = 5
MAX_FINDING_CHARS = 280
MAX_PATH_CHARS = 512

_OWNERS = {"trivial": "main", "exploration": "explorer", "diagnostics": "diagnostics"}
_REQUEST_KEYS = {"need", "worker_scopes", "depth", "prior_evidence", "reuse_evidence"}
_EVIDENCE_KEYS = {"path", "line", "finding"}


def _has_controls(value: str) -> bool:
    return any(unicodedata.category(char).startswith("C") for char in value)


def literal_path(path: object) -> str:
    if (
        not isinstance(path, str)
        or len(path) > MAX_PATH_CHARS
        or any(part in {"", ".", ".."} or part != part.strip() for part in path.split("/"))
        or any(char in path for char in "\\:*?[]")
        or any(part.casefold() == ".git" for part in path.split("/"))
        or _has_controls(path)
    ):
        raise ValueError("Expected a literal repository-relative POSIX path")
    return path


def _path_parts(path: str) -> tuple[str, ...]:
    # Conservatively reject colliding case/Unicode aliases on casefolding filesystems.
    return tuple(unicodedata.normalize("NFC", part.casefold()) for part in path.split("/"))


def _overlap(first: str, second: str) -> bool:
    left, right = _path_parts(first), _path_parts(second)
    shared = min(len(left), len(right))
    return left[:shared] == right[:shared]


def bounded_evidence(value: object) -> list[dict[str, Any]]:
    if not isinstance(value, list) or len(value) > MAX_EVIDENCE_ITEMS:
        raise ValueError(f"prior_evidence must be a list of at most {MAX_EVIDENCE_ITEMS} entries")
    records: list[dict[str, Any]] = []
    for item in value:
        if (
            not isinstance(item, dict)
            or not {"path", "finding"} <= item.keys()
            or not item.keys() <= _EVIDENCE_KEYS
        ):
            raise ValueError("Evidence requires path and finding, with optional line")
        path = literal_path(item["path"])
        finding = item["finding"]
        if (
            not isinstance(finding, str)
            or len(finding) > MAX_FINDING_CHARS
            or not finding.strip()
            or _has_controls(finding)
        ):
            raise ValueError(
                f"Evidence finding must be one line of at most {MAX_FINDING_CHARS} chars"
            )
        record: dict[str, Any] = {"path": path, "finding": finding}
        if "line" in item:
            line = item["line"]
            if type(line) is not int or line < 1:
                raise ValueError("Evidence line must be a positive integer")
            record["line"] = line
        records.append(record)
    return records


def plan_delegation(request: object) -> dict[str, Any]:
    """Describe manual choices only. Evidence and capabilities are not verified here.

    A fresh investigation has one read-only owner and precedes worker assignments.
    If explicitly reusing a bounded report, the primary agent owns the investigation
    decision and no new investigator is proposed. Worker scopes are write boundaries.
    """
    if not isinstance(request, dict) or not request.keys() <= _REQUEST_KEYS:
        raise ValueError("Delegation request must be an object with supported policy fields")
    need = request.get("need")
    if not isinstance(need, str) or need not in _OWNERS:
        raise ValueError("need must be trivial, exploration or diagnostics")
    depth = request.get("depth", 0)
    if type(depth) is not int or depth < 0:
        raise ValueError("depth must be a non-negative integer")
    scopes = request.get("worker_scopes", [])
    if not isinstance(scopes, list) or len(scopes) > MAX_AGENTS:
        raise ValueError(f"worker_scopes must contain at most {MAX_AGENTS} paths")
    workers = [literal_path(scope) for scope in scopes]
    if need == "trivial" and workers:
        raise ValueError("Handle trivial work directly without delegation")
    if any(_overlap(left, right) for left, right in combinations(workers, 2)):
        raise ValueError("Worker scopes must not overlap")

    evidence = bounded_evidence(request.get("prior_evidence", []))
    reuse = request.get("reuse_evidence", False)
    if type(reuse) is not bool:
        raise ValueError("reuse_evidence must be a boolean")
    if reuse and (not evidence or need == "trivial"):
        raise ValueError("Evidence reuse needs a bounded report for exploration or diagnostics")

    owner = "main" if reuse else _OWNERS[need]
    agent_count = len(workers) + int(owner != "main")
    if agent_count > MAX_AGENTS:
        raise ValueError(f"At most {MAX_AGENTS} delegates including the investigation owner")
    if depth and agent_count:
        raise ValueError("Delegates cannot delegate recursively")

    return {
        "owner": owner,
        "workers": [{"role": "delegate-executor", "scope": scope} for scope in workers],
        "evidence": evidence if reuse else [],
        "reused_evidence": reuse,
        "dispatch": False,
        "capability_coverage": "not_checked",
    }
