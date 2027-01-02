"""Read-only, project-scoped menu snapshots. No recovery, provider or delivery calls."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from flowforge_archive import archived_log
from flowforge_attempts import platform_run_ref, validated_runner_records
from flowforge_config import RuntimeContext, config_home, state_home
from flowforge_navigation import ProjectScope, project_scope
from flowforge_pool_identity import IdentityConflict, RegistrationView, read_registration_views
from flowforge_pool_models import IdentityBinding, TaskRef
from flowforge_profile_selection import describe_profile
from flowforge_review import (
    DecisionPin,
    current_receipt_digest,
    decide,
    recorded_review,
    review_status,
)
from flowforge_run_evidence import digest_mapping, verified_manifest, verify_result
from flowforge_storage import read_tasks_jsonl, validate_queue
from flowforge_trello_export import integration_status
from flowforge_trello_state import State, SyncError

# Never echo exceptions from configuration, logs, review data or integration files.
_READ_ERRORS = (
    OSError,
    ValueError,
    RuntimeError,
    TypeError,
    KeyError,
    AttributeError,
    IndexError,
    OverflowError,
    IdentityConflict,
)
Task = dict[str, Any]


def _label(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        return "unknown"
    return "".join(c if c.isprintable() else " " for c in value)


@dataclass(frozen=True)
class RunSelection:
    attempt_id: str
    request_id: str | None
    platform_run_id: str | None
    task_ref: TaskRef | None


@dataclass(frozen=True)
class Item:
    key: tuple[str, ProjectScope | None, str | None, str | None]
    project: str
    subject: str
    status: str
    details: str
    run: RunSelection | None = None


@dataclass(frozen=True)
class Section:
    items: tuple[Item, ...]
    message: str
    incomplete: bool = False


def _profile(context: RuntimeContext, task: Task | None) -> tuple[str, str]:
    try:
        profile = describe_profile(context, task)
    except _READ_ERRORS:
        return "unavailable", "Check the workflow configuration and refresh."
    name = _label(profile["name"])
    lines = [
        f"Profile: {name} ({_label(profile['source'])})",
        f"Project default: {_label(profile['project_default'])} · "
        f"Task override: {_label(profile['task_override'] or 'none')}",
        "Configured steps (not observed subagents):",
    ]
    for step in profile["steps"]:
        lines.append(
            f"{_label(step['id'])} · {_label(step['role'])} · {_label(step['runner'])} · "
            f"{_label(step['agent'])} · model: {_label(step['model'])}"
        )
    return name, "\n".join(lines)


def _trello(context: RuntimeContext) -> tuple[str, str]:
    try:
        status = integration_status(State.open(context))
    except SyncError as error:
        if error.code == "source_required":
            return (
                "Multiple sources",
                f"{error}. Inspect each with flowforge trello status --source NAME. Remote status unknown.",
            )
        if error.code == "mapping_missing":
            return "Not configured", "No local Trello mapping. Remote status unknown."
        raise
    cards = status["cards"]
    deliveries = Counter(receipt["state"] for card in cards for receipt in card["delivery"])
    counts = (
        ", ".join(
            f"{key}: {deliveries[key]}"
            for key in ("prepared", "in_flight", "acknowledged", "conflict", "retired", "rejected")
            if deliveries[key]
        )
        or "none recorded"
    )
    return (
        "Bound locally" if status["confirmed"] else "Mapping only",
        f"Local cards: {len(cards)} · Pending imports: {sum(c['import_pending'] for c in cards)}"
        f"\nLocal deliveries: {counts}\nRemote status unknown. No connection or sync attempted.",
    )


def _validate_attempt(task_id: str, entry: Task, binding: IdentityBinding | None) -> None:
    ref = entry["ref"]
    attempt = ref["attempt_id"]
    if entry.get("request_id") != ref["request_id"] or entry.get("attempt_id") != attempt:
        raise ValueError("Request or attempt mismatch")
    snapshot = entry.get("run_snapshot")
    if snapshot is None and entry.get("platform_run_ref") is None:
        return
    if binding is None:
        raise ValueError("Unbound run")
    run = platform_run_ref(entry, binding.task_ref(task_id))
    if not run or (snapshot is not None and snapshot["run"] != run.to_json()):
        raise ValueError("Run mismatch")
    if snapshot is not None:
        # The isolated runtime uses a state-home pilot directory, not the native logs dir.
        if not re.fullmatch(r"iso-[0-9a-f]{32}", attempt):
            raise ValueError("Invalid pilot attempt")
        root = state_home() / "isolated-pilot-v1" / "runs" / attempt
        if snapshot["run_root"] != str(root) or root.resolve() != root:
            raise ValueError("Pilot root outside this attempt")


def _result_details(context: RuntimeContext, task_id: str, entry: Task) -> str:
    lines = ["", "", "RUN RESULT", f"Run ID: {_label(entry.get('platform_run_id'))}"]
    snapshot = entry.get("run_snapshot")
    manifest = (
        verified_manifest(entry.get("result_evidence"), snapshot)
        if snapshot is not None and entry.get("outcome") == "succeeded"
        else None
    )
    if manifest is None or snapshot is None:
        lines.extend(["No verified result bundle for this attempt.", "Review: unavailable."])
    else:
        lines.extend(
            [
                "Verified isolated result bundle",
                f"Result commit: {_label(manifest.get('result_revision'))}",
                f"Base commit: {_label(manifest.get('base_revision'))}",
                f"Result SHA-256: {entry['result_evidence']['implementation_fingerprint']}",
                "Artifacts (verified names, not contents):",
                *("  " + _label(name) for name in sorted(manifest["artifact_digests"])),
            ]
        )
        for check in manifest.get("checks", []):
            if not isinstance(check, dict):
                continue
            seconds = check.get("duration_sec")
            duration = (
                f"{seconds:.2f} s"
                if isinstance(seconds, (int, float))
                and not isinstance(seconds, bool)
                and 0 <= seconds < 1e18
                else "unknown"
            )
            lines.append(
                f"Check {_label(check.get('step_id'))}: "
                f"{_label(check.get('outcome'))} · duration: {duration}"
            )
        try:
            target = {
                "run": snapshot["run"],
                "request_id": entry["request_id"],
                "task_revision": snapshot["task_revision"],
                "fingerprint": entry["result_evidence"]["implementation_fingerprint"],
                "base": snapshot["base_revision"],
            }
            receipt = recorded_review(context, task_id, target)
            if receipt is None:
                lines.append("Review: no recorded review for this result.")
            else:
                key, verdict = receipt
                lines.append(f"Recorded review: {verdict} · {key} (not a current approval)")
        except _READ_ERRORS:
            lines.append("Review: unavailable for this result.")
    for step in entry["steps"]:
        config = step["snapshot"]
        lines.append(
            f"Step {_label(step['step_id'])}: {_label(step['phase'])} · "
            f"{_label(config['runner'])} · configured model: {_label(config['model'])}"
        )
    return "\n".join(lines)


def _run_selection(task_id: str, entry: Task, binding: IdentityBinding | None) -> RunSelection:
    ref = entry["ref"]
    return RunSelection(
        ref["attempt_id"],
        ref["request_id"],
        entry.get("platform_run_id") or (entry.get("platform_run_ref") or {}).get("run_id"),
        binding.task_ref(task_id) if binding else None,
    )


def _validate_scoped_queue(tasks: list[Task], binding: IdentityBinding | None) -> None:
    validate_queue(tasks)
    if any("platform_task_ref" in t or "platform_schema_version" in t for t in tasks):
        if binding is None or any(
            type(t.get("platform_schema_version")) is not int
            or t["platform_schema_version"] != 1
            or t.get("platform_task_ref") != binding.task_ref(t["id"]).to_json()
            for t in tasks
        ):
            raise ValueError("Incomplete or mismatched task identity")


def _project_items(
    section: str,
    project: RegistrationView,
    *,
    selected_task: str | None = None,
    verify_runs: bool = True,
    selected_run: RunSelection | None = None,
) -> list[Item]:
    context = project.context
    if context is None or project.error_reason or context.project_id != project.registration:
        raise ValueError("Invalid project")
    scope = project_scope(context)
    name = _label(project.registration)

    def item(
        subject: str,
        status: str,
        details: str,
        task_id: str | None = None,
        attempt: str | None = None,
        run: RunSelection | None = None,
    ) -> Item:
        return Item(
            (project.registration, scope, task_id, attempt),
            name,
            subject,
            status,
            f"Project: {name}\n{details}",
            run,
        )

    if section == "Integrations":
        rows = [
            item(
                "Project settings",
                "Read-only",
                "\n".join(
                    f"{label}: {_label(str(path))}"
                    for label, path in (
                        ("Config", context.config_file),
                        ("Workspace", context.workspace),
                        ("Queue", context.tasks_file),
                        ("Runs directory", context.runs_dir),
                    )
                ),
            )
        ]
        try:
            rows.append(item("Trello", *_trello(context), attempt="trello"))
        except _READ_ERRORS:
            rows.append(
                item(
                    "Trello",
                    "Unavailable",
                    "Local binding could not be verified.",
                    attempt="trello",
                )
            )
        return rows
    next(context.workspace.iterdir(), None)
    if context.tasks_dir:
        next(context.tasks_dir.iterdir(), None)
    binding = project.binding
    tasks = read_tasks_jsonl(context.tasks_file)
    _validate_scoped_queue(tasks, binding)

    if selected_task is not None:
        tasks = [task for task in tasks if task["id"] == selected_task]
        if not tasks:
            raise ValueError("Selected task disappeared")
    if section == "Logs":
        if selected_task is None or len(tasks) != 1:
            raise ValueError("A single selected task is required")
        row = tasks[0]
        if selected_run is not None:
            records = validated_runner_records(context, tasks)
            matches = []
            for task_id, entry in records:
                _validate_attempt(task_id, entry, binding)
                if _run_selection(task_id, entry, binding) == selected_run:
                    matches.append(entry)
            if len(matches) != 1:
                return []
            record = matches[0]
            attempt, path = record["attempt_id"], record.get("log_path")
        else:
            path = row.get("last_run_log")
            attempt = row.get("attempt_id")
            if attempt is None and isinstance(path, str):
                attempt = Path(path).stem
            if row.get("execution_project", context.project_id) != context.project_id or row.get(
                "execution_workspace", str(context.workspace)
            ) != str(context.workspace):
                raise ValueError("Task log belongs to another execution scope")
        # A legacy duration is usable only for this exact attempt and saved reference.
        receipts = [
            rec
            for rec in row.get("history", [])
            if isinstance(rec, dict)
            and rec.get("attempt_id") == attempt
            and rec.get("log_path") == path
        ]
        receipt = receipts[0] if len(receipts) == 1 else {}
        duration = receipt.get("duration_sec")
        # No model or token inference from an unbound JSON line in a command/prompt.
        sessions = {receipt["session_id"]} if isinstance(receipt.get("session_id"), str) else set()
        if selected_run is not None:
            sessions.update(
                step["session"]["native_id"]
                for step in record["steps"]
                if isinstance(step.get("session"), dict) and step["session"]["runner"] == "opencode"
            )
        elif row.get("attempt_id") == attempt and isinstance(row.get("session_id"), str):
            sessions.add(row["session_id"])
        return [
            item(
                _label(selected_task),
                "Archive",
                "Task: "
                + _label(selected_task)
                + "\n"
                + archived_log(context.runs_dir, selected_task, attempt, path, duration, sessions),
                selected_task,
            )
        ]
    if section in {"Runs", "Approvals"}:
        records = validated_runner_records(context, tasks)
        for task_id, entry in records:
            _validate_attempt(task_id, entry, binding)

    if section == "Runs":
        runs = []
        for task_id, entry in reversed(records):
            ref = entry["ref"]
            selection = _run_selection(task_id, entry, binding)
            if selected_run is not None and selected_run != selection:
                continue
            snapshot = entry.get("run_snapshot")
            outcome = entry.get("outcome", "unknown")
            source = (
                "Native queue history"
                if selected_run
                else "Native queue history; no bundle checked"
            )
            if verify_runs and snapshot is not None and outcome == "succeeded":
                if verify_result(entry.get("result_evidence"), snapshot):
                    source = "Verified isolated result bundle"
                else:
                    outcome = "unverified"
                    source = "Invalid or missing isolated result bundle"
            last = _label(entry["steps"][-1]["step_id"]) if entry["steps"] else "none"
            attempt = ref["attempt_id"]
            phase = entry["phase"]
            runs.append(
                item(
                    _label(attempt if selected_task is not None else task_id),
                    phase if phase != "terminal" else outcome,
                    f"Task: {_label(task_id)}\nAttempt: {_label(attempt)}\n"
                    f"Recorded phase: {phase} · Outcome: {outcome}\n"
                    f"Last recorded step: {last} · Steps: {len(entry['steps'])}\n"
                    f"Source: {source}. Live status and whole-run usage unknown."
                    + (" Press l in History for saved log metrics." if selected_task else "")
                    + (_result_details(context, task_id, entry) if selected_run else ""),
                    task_id,
                    attempt,
                    selection,
                )
            )
        return runs

    rows = []
    if section == "Agents":
        rows.append(item("Project default", *_profile(context, None)))
    for task in tasks:
        task_id = task["id"]
        label = _label(task_id)
        title = _label(task.get("title"))
        heading = f"Task: {label} · {title}\n"
        if section == "Approvals":
            if not task.get("history"):
                continue
            latest = task["history"][-1]
            if "runner_schema_version" not in latest or not latest.get("run_snapshot"):
                continue
            result = review_status(context, task_id, expected_row=task)
            if result["action"] != "decide":
                continue
            rows.append(
                item(
                    label,
                    "Decision pending",
                    heading + f"Attempt: {_label(latest['ref']['attempt_id'])}\n"
                    "Review passed at last check. Refresh before deciding via CLI.",
                    task_id,
                    result["decision_id"],
                )
            )
        elif section == "Agents":
            profile, description = _profile(context, task)
            rows.append(item(label, profile, heading + description, task_id))
        else:
            profile, _ = _profile(context, task)
            status = task.get("status")
            if status not in {"todo", "running", "done", "failed", "blocked", "skipped", "review"}:
                status = "unknown"
            rows.append(
                item(
                    f"{label} · {title}",
                    status,
                    heading
                    + f"Queue status: {status} · Profile: {profile}\nReadiness and acceptance unknown.\n"
                    "Use Projects for task actions; Agents for effective steps.",
                    task_id,
                )
            )
    return rows


def load_section(section: str, *, verify_runs: bool = True) -> Section:
    try:
        # Path.glob can hide access failures. Distinguish an empty registry from a failed read.
        root = config_home()
        try:
            next((root / "projects").iterdir(), None)
        except FileNotFoundError:
            pass
        projects = read_registration_views(root)
    except _READ_ERRORS:
        return Section(
            (), "Registry unavailable. Check project configuration; u retries.", incomplete=True
        )
    if not projects:
        return Section((), "No registered projects. Use flowforge project add; u retries.")
    items = []
    for project in projects:
        try:
            items.extend(_project_items(section, project, verify_runs=verify_runs))
        except _READ_ERRORS as error:
            name = _label(project.registration)
            if isinstance(error, PermissionError):
                reason = "Read access denied for local project files. Check account access."
            elif isinstance(error, FileNotFoundError):
                reason = "Local files are missing. Check the workspace and queue configuration."
            else:
                reason = "Check local configuration, scope and read access."
            items.append(
                Item(
                    (project.registration, None, None, None),
                    name,
                    section,
                    "Unavailable",
                    f"Project: {name}\n{reason} Press u to retry.",
                )
            )
    empty = {
        "Tasks": "No queued tasks.",
        "Agents": "No workflows.",
        "Runs": "No native attempts. Legacy history is not interpreted.",
        "Approvals": "No verified pending decisions. Stale reviews are not actionable.",
        "Integrations": "No integrations.",
    }
    return Section(
        tuple(items),
        "Enter details · u refresh · Esc back · ? help" if items else empty[section],
        incomplete=any(item.status == "Unavailable" for item in items),
    )


def load_project_section(
    section: str,
    context: RuntimeContext,
    task_id: str | None,
    *,
    selected_run: RunSelection | None = None,
) -> Section:
    try:
        # Match the exact registration and locators, not a local task ID or a display name.
        if context.config_file is None:
            raise ValueError("Project is not registered")
        views = read_registration_views(context.config_dir)
        view = next(
            (
                view
                for view in views
                if view.context is not None
                and view.registration == context.project_id
                and project_scope(view.context) == project_scope(context)
            ),
            None,
        )
        if view is None:
            raise ValueError("Project registration changed")
        if section == "Logs" and any(
            other is not view
            and (
                other.context is None
                or other.context.runs_dir.resolve() == context.runs_dir.resolve()
            )
            for other in views
        ):
            return Section(
                (), "Cannot establish exclusive project ownership of the runs directory."
            )
        rows = _project_items(
            section, view, selected_task=task_id, selected_run=selected_run, verify_runs=False
        )
    except _READ_ERRORS as error:
        if isinstance(error, PermissionError):
            return Section((), "Read access denied for local project files; u retries.")
        if isinstance(error, FileNotFoundError):
            return Section((), "Local workspace or queue is missing; u retries.")
        return Section((), "Project or task unavailable. Reopen the project and try again.")
    return Section(
        tuple(rows),
        "Enter details · u refresh · Esc back · ? help"
        if rows
        else (
            "Selected attempt changed or disappeared."
            if selected_run
            else "No native attempts for this task. Legacy history is not interpreted."
        ),
    )


def load_attention() -> Section:
    # Only current decision evidence and latest recorded active/failed attempt per scoped task.
    attempts = load_section("Runs", verify_runs=False)
    decisions = load_section("Approvals")
    latest: dict[tuple[str, ProjectScope | None, str | None], Item] = {}
    for attempt in attempts.items:
        if attempt.key[2] is not None:
            latest.setdefault(attempt.key[:3], attempt)
    items = tuple(item for item in decisions.items if item.status == "Decision pending") + tuple(
        item for item in latest.values() if item.status in {"active", "failed", "timed_out"}
    )
    incomplete = attempts.incomplete or decisions.incomplete
    status = "Enter details · u refresh · Esc back" if items else "No verified attention items."
    if incomplete:
        status += " Some projects could not be checked."
    return Section(items, status, incomplete=incomplete)


def load_run_details(context: RuntimeContext, item: Item) -> str:
    registration, scope, task_id, attempt_id = item.key
    if (
        item.run is None
        or task_id is None
        or item.run.attempt_id != attempt_id
        or scope != project_scope(context)
        or registration != context.project_id
    ):
        return "Selected attempt is unavailable in this project."
    section = load_project_section("Runs", context, task_id, selected_run=item.run)
    if len(section.items) != 1:
        return section.message
    return section.items[0].details


def load_saved_log(context: RuntimeContext, task_id: str, item: Item | None = None) -> str:
    if item is not None and (
        item.run is None
        or item.key != (context.project_id, project_scope(context), task_id, item.run.attempt_id)
    ):
        return "Selected attempt is unavailable in this project."
    section = load_project_section(
        "Logs", context, task_id, selected_run=item.run if item else None
    )
    return section.items[0].details if len(section.items) == 1 else section.message


@dataclass(frozen=True)
class AcceptOffer:
    summary: str
    submit: Callable[[], None]


def prepare_accept(context: RuntimeContext, item: Item) -> AcceptOffer | str:
    """Explicit read-only eligibility check for one selected run, never a dispatch."""
    selection = item.run
    task_id = item.key[2]
    unavailable = "No current acceptance decision for this exact result."
    if (
        selection is None
        or not task_id
        or selection.task_ref is None
        or not selection.platform_run_id
        or not selection.request_id
        or item.key != (context.project_id, project_scope(context), task_id, selection.attempt_id)
    ):
        return unavailable

    def selected_row() -> Task:
        view = next(
            (
                v
                for v in read_registration_views(context.config_dir)
                if v.registration == context.project_id and v.context == context
            ),
            None,
        )
        if (
            view is None
            or view.error_reason
            or view.binding is None
            or view.binding.task_ref(task_id) != selection.task_ref
        ):
            raise ValueError("Registration changed")
        rows = read_tasks_jsonl(context.tasks_file)
        _validate_scoped_queue(rows, view.binding)
        row = next((r for r in rows if r["id"] == task_id), None)
        if row is None or not row.get("history"):
            raise ValueError("No current attempt")
        current = row["history"][-1]
        records = validated_runner_records(context, [row])
        matches = [
            entry
            for key, entry in records
            if key == task_id and _run_selection(key, entry, view.binding) == selection
        ]
        if len(matches) != 1 or matches[0] != current or not current.get("run_snapshot"):
            raise ValueError("Not the current isolated run")
        _validate_attempt(task_id, current, view.binding)
        return row

    try:
        row = selected_row()
        result = review_status(context, task_id, expected_row=row, canonical_only=True)
        if result.get("action") != "decide":
            return unavailable
        target = result["target"]
        decision_id = result["decision_id"]
        pin = DecisionPin(
            digest_mapping(target),
            current_receipt_digest(result["reviews"], decision_id),
            selected_row,
        )

        def submit() -> None:
            decide(context, task_id, decision_id, "accept", pin=pin)

        return AcceptOffer(
            f"Project: {_label(context.project_id)}\nTask: {_label(task_id)}\n"
            f"Attempt: {_label(selection.attempt_id)}\nRun: {_label(selection.platform_run_id)}\n"
            f"Result SHA-256: {_label(target['fingerprint'])}\n"
            "Only this result will be accepted. Y confirms; Enter or Esc cancels.",
            submit,
        )
    except _READ_ERRORS:
        return unavailable
