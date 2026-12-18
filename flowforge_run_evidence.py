"""Sealing and verifying the isolated pilot's local result bundle."""

from __future__ import annotations

import hashlib
import json
import os
import stat
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from flowforge_run_workspace import IsolatedRunWorkspace, run_workspace_git, workspace_git_bytes
from flowforge_storage import atomic_json

MAX_FILE_BYTES = 16 * 1024 * 1024
MAX_BUNDLE_BYTES = 64 * 1024 * 1024


def digest_mapping(value: Mapping[str, Any]) -> str:
    return hashlib.sha256(
        json.dumps(dict(value), sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    ).hexdigest()


def read_regular(path: Path) -> bytes:
    metadata = path.lstat()
    if not stat.S_ISREG(metadata.st_mode) or metadata.st_size > MAX_FILE_BYTES:
        raise ValueError(f"Unsupported evidence file: {path.name}")
    with path.open("rb") as stream:
        data = stream.read(MAX_FILE_BYTES + 1)
    if len(data) > MAX_FILE_BYTES:
        raise ValueError(f"Evidence file exceeds the limit: {path.name}")
    return data


def seal_result(
    workspace: IsolatedRunWorkspace,
    *,
    snapshot: Mapping[str, Any],
    checks: list[dict[str, Any]],
) -> dict[str, Any]:
    """Record the complete result before native history can grant technical success."""
    total = 0
    for directory, dirs, names in os.walk(workspace.worktree):
        for name in dirs + names:
            path = Path(directory) / name
            if path == workspace.worktree / ".git":
                continue
            if name in {".git", ".gitmodules"}:
                raise ValueError(
                    f"Nested Git metadata is outside the isolated result scope: {path}"
                )
            metadata = path.lstat()
            if stat.S_ISDIR(metadata.st_mode):
                continue
            if not stat.S_ISREG(metadata.st_mode) or metadata.st_size > MAX_FILE_BYTES:
                raise ValueError(f"Unsupported file in isolated result: {name}")
            total += metadata.st_size
            if total > MAX_BUNDLE_BYTES:
                raise ValueError("Isolated checkout exceeds the evidence limit")
    run_workspace_git(workspace, "add", "-f", "-A", "--", ".")
    diff = workspace_git_bytes(
        workspace,
        "diff",
        "--cached",
        "--binary",
        "--full-index",
        "--no-ext-diff",
        "--no-textconv",
        workspace.base_commit,
        "--",
    )
    if len(diff) > MAX_FILE_BYTES:
        raise ValueError("Isolated diff exceeds the evidence limit")
    revision = workspace.base_commit
    if diff:
        tree = run_workspace_git(workspace, "write-tree")
        revision = run_workspace_git(
            workspace,
            "commit-tree",
            tree,
            "-p",
            workspace.base_commit,
            "-m",
            "FlowForge isolated result",
        )
        run_workspace_git(workspace, "update-ref", "HEAD", revision, workspace.base_commit)

    bundle = workspace.root / "bundle"
    bundle.mkdir(mode=0o700)
    files: dict[str, str] = {}
    total = 0

    def save(name: str, contents: bytes) -> None:
        nonlocal total
        total += len(contents)
        if total > MAX_BUNDLE_BYTES:
            raise ValueError("Isolated bundle exceeds the evidence limit")
        with (bundle / name).open("xb") as stream:
            stream.write(contents)
            stream.flush()
            os.fsync(stream.fileno())
            os.fchmod(stream.fileno(), 0o400)
        files[name] = hashlib.sha256(contents).hexdigest()

    save("result.patch", diff)
    for category, folder in (("output", workspace.artifacts), ("log", workspace.logs)):
        for path in sorted(folder.iterdir()):
            save(f"{category}-{path.name}", read_regular(path))

    result = {
        "schema_version": 1,
        "run": snapshot["run"],
        "snapshot_digest": digest_mapping(snapshot),
        "attempt_id": workspace.attempt_id,
        "base_revision": workspace.base_commit,
        "result_revision": revision,
        "diff_digest": files["result.patch"],
        "artifact_digests": files,
        "checks": checks,
    }
    manifest = bundle / "manifest.json"
    fingerprint = digest_mapping(result)
    atomic_json(manifest, {**result, "implementation_fingerprint": fingerprint})
    manifest.chmod(0o400)
    parent = os.open(workspace.root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(parent)
    finally:
        os.close(parent)
    return {"manifest": str(manifest), "implementation_fingerprint": fingerprint}


def verified_manifest(evidence: object, snapshot: Mapping[str, Any]) -> dict[str, Any] | None:
    """Read and verify once; expose the same manifest whose artifacts were checked."""
    try:
        if not isinstance(evidence, dict):
            return None
        path = Path(snapshot["run_root"]) / "bundle" / "manifest.json"
        if evidence["manifest"] != str(path) or path.parent.resolve() != path.parent:
            return None
        manifest = json.loads(read_regular(path))
        fingerprint = manifest.pop("implementation_fingerprint")
        if (
            manifest["schema_version"] != 1
            or fingerprint != evidence["implementation_fingerprint"]
            or fingerprint != digest_mapping(manifest)
            or manifest["snapshot_digest"] != digest_mapping(snapshot)
            or manifest["run"] != snapshot["run"]
            or manifest["attempt_id"] != snapshot["attempt_id"]
        ):
            return None
        files = manifest["artifact_digests"]
        if files["result.patch"] != manifest["diff_digest"]:
            return None
        total = 0
        for name, digest in files.items():
            if name in {"", ".", "..", "manifest.json"} or Path(name).name != name:
                return None
            data = read_regular(path.parent / name)
            total += len(data)
            if total > MAX_BUNDLE_BYTES or hashlib.sha256(data).hexdigest() != digest:
                return None
        return manifest
    except (OSError, KeyError, TypeError, ValueError, AttributeError):
        return None


def verify_result(evidence: object, snapshot: Mapping[str, Any]) -> bool:
    return verified_manifest(evidence, snapshot) is not None
