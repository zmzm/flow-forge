"""Explicit foreground coordinator commands. No implicit grants or retries."""

from __future__ import annotations

import argparse
import hashlib
import json
import time
from pathlib import Path
from uuid import UUID, uuid4

from flowforge_coordinator_offline import Grant, _unique_pairs

WARNING = (
    "One native run in the registered workspace. Provider spend is unknown. "
    "There is no hard monetary guarantee. This may incur charges."
)


def add_commands(actions: argparse._SubParsersAction) -> None:
    for name, help_text in (
        ("init", "Initialize a new private installation journal once"),
        ("prepare", "Inspect a single task and propose a bounded grant without starting it"),
        ("tick", "Approve one prepared grant and run in the foreground"),
        ("status", "Read a receipt without sending commands"),
        ("reconcile", "Check native evidence and deliver outstanding stop requests"),
        ("stop", "Request cancellation of an exact run"),
        ("pause", "Block new admissions for one project"),
        ("resume", "Remove the pause without starting work"),
    ):
        cmd = actions.add_parser(name, help=help_text, allow_abbrev=False)
        cmd.add_argument("--json", action="store_true")
        if name != "init":
            cmd.add_argument("--project", required=True)
        if name == "prepare":
            cmd.add_argument("--task-id", required=True)
            cmd.add_argument(
                "--expires-at", type=int, required=True, help="Unix timestamp in seconds"
            )
            cmd.add_argument("--max-seconds", type=int, required=True)
            cmd.add_argument("--max-cost-micros", type=int, help="Require a hard monetary cap")
        if name == "tick":
            cmd.add_argument("--from-file", type=Path, required=True, help="Reviewed prepare JSON")
            cmd.add_argument("--approve", required=True, help="SHA-256 of the reviewed grant")
            cmd.add_argument("--allow-unknown-cost", action="store_true", help=WARNING)
        if name in {"status", "reconcile", "stop"}:
            cmd.add_argument("--request-id", type=UUID, required=True)
        if name == "stop":
            cmd.add_argument("--run-id", type=UUID, required=True)


def _digest(project: str, grant: Grant) -> str:
    payload = {"project": project, "grant": grant.json()}
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def _prepare(args: argparse.Namespace) -> dict:
    from flowforge_admission import candidate

    if args.max_cost_micros is not None:
        raise ValueError("budget_unenforceable: native runner cannot guarantee a spend cap")
    if args.expires_at <= time.time():
        raise ValueError("Coordinator grant expired")
    evidence = candidate(args.project, args.task_id)
    grant = Grant(
        uuid4(),
        evidence.target,
        args.expires_at,
        args.max_seconds,
        None,
        unknown_cost_one_run=True,
    )
    evidence.validate(grant)
    return {
        "dispatch": False,
        "grant": grant.json(),
        "approval_sha256": _digest(args.project, grant),
        "warning": WARNING,
    }


def _approved(args: argparse.Namespace) -> Grant:
    if not args.allow_unknown_cost:
        raise ValueError(WARNING + " Explicit --allow-unknown-cost required.")
    data = json.loads(args.from_file.read_text(encoding="utf-8"), object_pairs_hook=_unique_pairs)
    if not isinstance(data, dict) or data.get("project") != args.project:
        raise ValueError("Prepared grant project mismatch")
    grant = Grant.parse(data.get("grant"))
    if args.approve != _digest(args.project, grant):
        raise ValueError("Grant differs from the approved digest")
    return grant


def execute(args: argparse.Namespace) -> tuple[dict, int]:
    import flowforge_dispatch as native

    result = {"coordinator_schema_version": 1, "action": args.action}
    if args.action == "init":
        native.initialize()
        return {**result, "initialized": True}, 0
    project = args.project
    result["project"] = project
    if args.action == "prepare":
        return {**result, **_prepare(args)}, 0
    if args.action in {"pause", "resume"}:
        paused = args.action == "pause"
        native.set_paused(project, paused)
        return {**result, "paused": paused}, 0
    if args.action == "tick":
        receipt = native.tick(project, _approved(args), allow_unknown_cost=args.allow_unknown_cost)
    elif args.action == "reconcile":
        receipt = native.reconcile(project, args.request_id)
    else:
        receipt = native.receipt(project, args.request_id)
        if args.action == "stop":
            if receipt.plan.run.run_id != args.run_id:
                raise ValueError("Coordinator run ID mismatch")
            native.stop(project, receipt.plan.run)
            receipt = native.receipt(project, args.request_id)
    code = int(args.action == "tick" and receipt.state != "succeeded")
    return {**result, "receipt": receipt.json(), "cost_micros": None, "warning": WARNING}, code
