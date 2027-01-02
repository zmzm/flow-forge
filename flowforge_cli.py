"""Versioned foreground CLI for manual, Hermes and scheduled operation."""

from __future__ import annotations

import argparse
import json
import logging
import sys
import uuid
from dataclasses import asdict
from pathlib import Path

import pipeline_runner as pr
from flowforge_config import (
    RuntimeContext,
    add_current_project,
    add_project,
    config_home,
    identifier,
    list_projects,
    resolve_context,
)
from flowforge_execution import Execution, preflight
from flowforge_resources import DEFAULT_WORKFLOW
from flowforge_storage import acquire_execution

SCHEMA_VERSION = 1


def selection(parser):
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--project")
    group.add_argument("--project-config")
    parser.add_argument("--workflow", help="Named workflow override for this invocation")
    parser.add_argument("--workspace", type=Path)
    parser.add_argument("--tasks-file", type=Path)
    parser.add_argument("--runs-dir", type=Path)
    parser.add_argument("--step-timeout", type=int)
    parser.add_argument("--heartbeat", type=int)
    parser.add_argument("--codex-bin")
    parser.add_argument("--codex-home", type=Path)


def output_option(parser):
    parser.add_argument(
        "--json", action="store_true", help="Versioned JSON on stdout; diagnostics on stderr"
    )


def parser():
    root = argparse.ArgumentParser(description=__doc__)
    sub = root.add_subparsers(dest="command", required=True)
    ui = sub.add_parser("ui", help="Open the project menu or a selected project's tasks")
    selection(ui)
    quick_add = sub.add_parser("add", help="Register the current directory without running it")
    quick_add.add_argument("--name", help="Project identifier (default: directory name)")
    quick_add.add_argument("--tasks-dir", type=Path, help="Existing directory of task definitions")
    output_option(quick_add)
    projects = sub.add_parser("project")
    project_sub = projects.add_subparsers(dest="action", required=True)
    listing = project_sub.add_parser("list")
    output_option(listing)
    show = project_sub.add_parser("show")
    show.add_argument("name")
    output_option(show)
    add = project_sub.add_parser("add")
    add.add_argument("name")
    add.add_argument("--workspace", required=True, type=Path)
    source = add.add_mutually_exclusive_group(required=True)
    source.add_argument("--tasks-dir", type=Path)
    source.add_argument("--tasks-file", type=Path)
    add.add_argument("--workflow", default=None)
    add.add_argument("--workflow-file", type=Path)
    add.add_argument("--runs-dir", type=Path)
    add.add_argument("--month-gate", action="store_true", default=None)
    output_option(add)
    for name in ("doctor", "sync", "run", "status", "reset"):
        cmd = sub.add_parser(name)
        selection(cmd)
        output_option(cmd)
        if name == "sync":
            cmd.add_argument("--dry-run", action="store_true")
        if name == "run":
            cmd.add_argument("--sync", action="store_true")
            cmd.add_argument("--task-id")
            cmd.add_argument(
                "--fresh-session",
                action="store_true",
                help="Resume an explicit failed task without reusing its OpenCode session",
            )
            cmd.add_argument("--max-tasks", type=int)
            cmd.add_argument("--max-runtime", type=int)
        if name == "status":
            cmd.add_argument("--db", type=Path)
        if name == "reset":
            cmd.add_argument("--task-id", required=True)
    agent = sub.add_parser("agent")
    agents = agent.add_subparsers(dest="action", required=True)
    for name in ("list", "show", "import"):
        cmd = agents.add_parser(name)
        output_option(cmd)
        if name == "import":
            cmd.add_argument("source", type=Path)
            cmd.add_argument("--library", type=Path)
            cmd.add_argument("--resource", action="append", default=[], metavar="SOURCE=DEST")
            cmd.add_argument(
                "--path-map",
                action="append",
                default=[],
                metavar="OLD=NEW",
                help="Explicit reference substitution; supports {{workspace}} and {{artifacts_dir}}",
            )
            cmd.add_argument("--apply", action="store_true", help="Default is a read-only preview")
        else:
            selection(cmd)
            if name == "show":
                cmd.add_argument("agent_id")
    workflow = sub.add_parser("workflow")
    workflows = workflow.add_subparsers(dest="action", required=True)
    for name in ("list", "show", "save"):
        cmd = workflows.add_parser(name)
        output_option(cmd)
        if name != "list":
            cmd.add_argument("name")
        if name == "save":
            cmd.add_argument("--from-file", required=True, type=Path)
            cmd.add_argument("--replace", action="store_true")
    from flowforge_profiles import PROFILE_IDS

    profile = sub.add_parser("profile", help="Inspect or select a manual workflow profile")
    profiles = profile.add_subparsers(dest="action", required=True)
    for action in ("list", "show", "set", "fixture-run"):
        cmd = profiles.add_parser(action)
        output_option(cmd)
        if action != "list":
            cmd.add_argument("--project", required=True)
            cmd.add_argument("--task-id", required=action == "fixture-run")
        if action == "set":
            cmd.add_argument("name", choices=(*PROFILE_IDS, "inherit"))
        if action == "fixture-run":
            cmd.add_argument("--request-id", required=True, help="Unique operator request UUID")
    delegation = sub.add_parser("delegation", help="Plan or audit bounded offline delegation")
    delegation_actions = delegation.add_subparsers(dest="action", required=True)
    for action in ("plan", "audit"):
        cmd = delegation_actions.add_parser(action)
        cmd.add_argument("--project", required=True)
        cmd.add_argument("--task-id", required=True)
        cmd.add_argument("--from-file", type=Path, required=True)
        cmd.add_argument("--reuse-from", type=Path)
        if action == "audit":
            cmd.add_argument("--report", type=Path, required=True)
        output_option(cmd)
    runner = sub.add_parser("runner", help="Inspect runner availability for a selected project")
    runners = runner.add_subparsers(dest="action", required=True)
    for action in ("list", "show"):
        cmd = runners.add_parser(action)
        if action == "show":
            cmd.add_argument("runner", choices=("opencode", "codex"))
        selection(cmd)
        output_option(cmd)
    from flowforge_dispatch_cli import add_commands

    coordinator = sub.add_parser("coordinator", help="Preview or control explicitly approved runs")
    coordinator_actions = coordinator.add_subparsers(dest="action", required=True)
    coordinator_preview = coordinator_actions.add_parser("preview")
    coordinator_preview.add_argument("--project", action="append", required=True)
    output_option(coordinator_preview)
    add_commands(coordinator_actions)
    pool = sub.add_parser("pool", help="Inspect or migrate the shared task pool")
    pools = pool.add_subparsers(dest="pool_action", required=True)
    pool_list = pools.add_parser("list", help="Read-only projection across registered projects")
    pool_list.add_argument("--project")
    pool_list.add_argument(
        "--state",
        choices=("pending", "ready", "review", "blocked", "running", "done"),
    )
    output_option(pool_list)
    pool_import = pools.add_parser("import", help="Dry-run or apply a protected queue import")
    pool_import.add_argument("--project", required=True)
    pool_import.add_argument("--apply", action="store_true")
    pool_import.add_argument("--actor")
    output_option(pool_import)
    pool_recover = pools.add_parser("recover", help="Resume or roll back a durable import intent")
    pool_recover.add_argument("--project", required=True)
    pool_recover.add_argument("--action", choices=("resume", "rollback"), required=True)
    pool_recover.add_argument("--actor", required=True)
    output_option(pool_recover)
    pool_rebind = pools.add_parser("rebind", help="Move a project identity to new locators")
    pool_rebind.add_argument("--project", required=True)
    pool_rebind.add_argument("--previous-workspace", required=True, type=Path)
    pool_rebind.add_argument("--previous-queue", required=True, type=Path)
    pool_rebind.add_argument("--actor", required=True)
    pool_rebind.add_argument("--reason", required=True)
    output_option(pool_rebind)
    review = sub.add_parser("review", help="Review and decide on an isolated pilot result")
    actions = review.add_subparsers(dest="action", required=True)
    for action in ("status", "start", "accept", "return", "reject", "repair", "reconcile"):
        cmd = actions.add_parser(action)
        cmd.add_argument("--project", required=True)
        cmd.add_argument("--task-id", required=True)
        output_option(cmd)
        if action in ("start", "repair", "reconcile"):
            cmd.add_argument("--review-id", required=True)
        if action == "start":
            cmd.add_argument("--request-id", required=True)
            cmd.add_argument("--criteria", type=Path, required=True)
        if action in ("accept", "return", "reject"):
            cmd.add_argument("--decision-id", required=True)
        if action in ("return", "reject"):
            cmd.add_argument("--reason", required=True)
    trello = sub.add_parser(
        "trello", help="Inspect or manually synchronize a project's Trello board"
    )
    trello_actions = trello.add_subparsers(dest="action", required=True)
    for action in ("add", "sources", "status", "pull", "push"):
        cmd = trello_actions.add_parser(action)
        cmd.add_argument("--project")
        output_option(cmd)
        if action != "sources":
            cmd.add_argument("--source", help="Local board alias")
        if action == "add":
            cmd.add_argument("board", help="Trello board URL, short link, or ID")
            cmd.add_argument("--list", dest="ready_list", help="Open intake list name or ID")
        if action in ("pull", "push"):
            cmd.add_argument("--apply", action="store_true", help="Default is a read-only preview")
            cmd.add_argument("--expected-plan", metavar="DIGEST")
    return root


def configuration_overrides(args: argparse.Namespace) -> dict:
    return {
        "workflow_override": args.workflow,
        "workspace": args.workspace,
        "tasks_file": args.tasks_file,
        "runs_dir": args.runs_dir,
        "step_timeout": args.step_timeout,
        "heartbeat": args.heartbeat,
        "codex_bin": args.codex_bin,
        "codex_home": args.codex_home,
    }


def context_for(args, allow_legacy=False):
    if not args.project and not args.project_config and not allow_legacy:
        raise ValueError("Select --project or --project-config explicitly")
    return resolve_context(args.project, args.project_config, configuration_overrides(args))


def execute(args, context) -> tuple[dict, int]:
    import headless_runner as hr
    from flowforge_sync import sync
    from notifications import build_notifier

    fresh_session = getattr(args, "fresh_session", False)
    if fresh_session and (
        not args.task_id or args.sync or args.max_tasks is not None or args.max_runtime is not None
    ):
        raise ValueError(
            "--fresh-session requires --task-id and excludes --sync/--max-tasks/--max-runtime"
        )
    if context.legacy:
        config = hr.batch_config_from_env(context.notification_env, args.max_tasks)
    else:
        config = hr.BatchConfig(
            args.max_tasks if args.max_tasks is not None else context.max_tasks,
            context.stop_on_failure,
            context.max_runtime,
        )
    if args.max_runtime is not None:
        config.max_runtime_seconds = args.max_runtime
    if config.max_tasks < 1 or config.max_runtime_seconds < 0:
        raise ValueError("max-tasks must be >= 1 and max-runtime >= 0")
    notifier = build_notifier(context.notification_env)
    execution = Execution.open(context)
    if execution is None:
        return {"reason": "busy", "busy": True, "outcomes": [], "completed": 0, "failed": 0}, 0
    try:
        if args.sync:
            sync(context)
        report = preflight(context, args.task_id, comprehensive=False)
        if not report["ok"]:
            return {"reason": "configuration_error", **report}, 2
        execution.recover()
        run_id = uuid.uuid4().hex
        outcome = hr.run_batch(
            config,
            notifier,
            task_id=args.task_id,
            context=context,
            quiet=args.json,
            execution=execution,
            fresh_session=fresh_session,
        )
        return {
            **asdict(outcome),
            "run_id": run_id,
            "busy": False,
            "completed": outcome.completed,
            "failed": outcome.failed,
        }, outcome.exit_code
    finally:
        execution.close()


def dispatch(args, allow_legacy=False):
    from flowforge_agents import catalog, import_library
    from flowforge_storage import atomic_json, file_transaction
    from flowforge_sync import reset_task, sync

    if args.command == "review":
        import flowforge_review as review

        review_context = resolve_context(args.project)
        if args.action == "status":
            result = review.review_status(review_context, args.task_id)
        elif args.action == "start":
            result = review.start_review(
                review_context, args.task_id, args.request_id, args.criteria, args.review_id
            )
        elif args.action == "repair":
            result = review.start_repair(review_context, args.task_id, args.review_id)
        elif args.action == "reconcile":
            result = review.reconcile_review(review_context, args.task_id, args.review_id)
        else:
            result = review.decide(
                review_context,
                args.task_id,
                args.decision_id,
                args.action,
                getattr(args, "reason", ""),
            )
        failed = (args.action == "start" and result["verdict"] != "passed") or (
            args.action == "repair" and not result.get("ok")
        )
        return result, int(failed), review_context

    if args.command == "profile":
        return _dispatch_profile(args)

    if args.command == "delegation":
        from flowforge_delegation_evidence import (
            audit_delegation,
            preview_delegation,
            read_document,
            read_task,
        )

        delegation_context = resolve_context(args.project)
        row = read_task(delegation_context, args.task_id)
        request = read_document(args.from_file)
        previous = read_document(args.reuse_from) if args.reuse_from else None
        if args.action == "audit":
            result = audit_delegation(
                delegation_context, row, request, read_document(args.report), previous
            )
        else:
            result = preview_delegation(delegation_context, row, request, previous)
        return result, 0, delegation_context

    if args.command == "trello":
        return _dispatch_trello(args)

    if args.command == "pool":
        return _dispatch_pool(args)

    if args.command == "coordinator":
        if args.action != "preview":
            from flowforge_dispatch_cli import execute as execute_coordinator

            data, code = execute_coordinator(args)
            return data, code, None

        from flowforge_coordinator import recommend
        from flowforge_pool import filter_pool

        projects = tuple(args.project)
        result = _read_pool(projects, selected_only=True)
        candidate, reason = recommend(result, projects)
        return (
            {
                "coordinator_schema_version": 1,
                "dispatch": False,
                "candidate": candidate.task.to_json() if candidate else None,
                "candidate_project": candidate.project if candidate else None,
                "reason": reason,
                "projects": [
                    {
                        "registration": name,
                        **_pool_result_json(filter_pool(result, project=name, state=None)),
                    }
                    for name in projects
                ],
            },
            0,
            None,
        )

    if args.command == "runner":
        from flowforge_runners import get_runner

        context = context_for(args)
        names = ("opencode", "codex") if args.action == "list" else (args.runner,)
        reports = []
        for name in names:
            report = get_runner(name, context=context).probe(context)
            reports.append(
                {
                    "schema_version": 1,
                    "runner": name,
                    "available": report.available,
                    "reasons": list(report.reasons),
                    "version": report.version or "unknown",
                    "capabilities": {
                        key: asdict(value) for key, value in report.capabilities.items()
                    },
                }
            )
        return (
            ({"runners": reports} if args.action == "list" else {"runner": reports[0]}),
            0,
            context,
        )

    context = None
    if args.command == "add":
        path = add_current_project(args.name, args.tasks_dir)
        return (
            {"config_file": str(path), "project": path.stem, "workspace": str(Path.cwd())},
            0,
            None,
        )
    if args.command == "project":
        if args.action == "list":
            return {"projects": list_projects()}, 0, context
        if args.action == "add":
            values = {
                key: getattr(args, key)
                for key in (
                    "workspace",
                    "tasks_dir",
                    "tasks_file",
                    "workflow",
                    "workflow_file",
                    "runs_dir",
                    "month_gate",
                )
            }
            path = add_project(args.name, values)
            return {"config_file": str(path)}, 0, context
        context = resolve_context(args.name)
        return {"configuration": context.public()}, 0, context
    if args.command == "workflow":
        directory = config_home() / "workflows"
        if args.action == "list":
            return (
                {
                    "workflows": sorted(
                        {"default"} | {path.stem for path in directory.glob("*.json")}
                    )
                },
                0,
                None,
            )
        name = identifier(args.name)
        target = directory / f"{name}.json"
        if args.action == "save":
            steps = (
                pr.read_step_configs(args.from_file.resolve()) if args.from_file.is_file() else None
            )
            if steps is None:
                raise ValueError(f"Workflow input missing: {args.from_file}")
            with file_transaction(target):
                if target.exists() and not args.replace:
                    raise ValueError(
                        "Workflow exists; use --replace to update a shared workflow explicitly"
                    )
                atomic_json(target, {"steps": steps})
        else:
            if not target.exists() and name == "default":
                target = DEFAULT_WORKFLOW
            if not target.exists():
                raise ValueError(f"Unknown workflow: {name}")
        return (
            {"workflow": name, "path": str(target), "steps": pr.read_step_configs(target)},
            0,
            None,
        )
    if args.command == "agent" and args.action == "import":
        resources = {}
        for value in args.resource:
            if "=" not in value:
                raise ValueError("--resource expects SOURCE=DEST")
            source, dest = value.split("=", 1)
            resources[str(Path(source).expanduser().resolve())] = dest
        mappings = {}
        for value in args.path_map:
            if "=" not in value or not value.split("=", 1)[0]:
                raise ValueError("--path-map expects non-empty OLD=NEW")
            old, new = value.split("=", 1)
            mappings[old] = new
        result = import_library(
            args.source, args.library or config_home() / "library", resources, args.apply, mappings
        )
        return result, 0 if result["ready"] else 2, None
    if args.command == "agent" and not args.project and not args.project_config:
        # Central-only inspection needs no workspace or queue.
        context = RuntimeContext(
            "central",
            Path("/nonexistent-flowforge-workspace"),
            Path("/nonexistent-flowforge-queue"),
            Path("/nonexistent-flowforge-runs"),
            config_home(),
            agents_dir=config_home() / "library",
        )
    else:
        context = context_for(args, allow_legacy)
    if args.command == "agent":
        entries = catalog(context)
        if args.action == "show":
            item = next((item for item in entries if item["id"] == args.agent_id), None)
            if item is None:
                raise ValueError(f"Agent not found: {args.agent_id}")
            return {"agent": item}, 0, context
        return {"agents": entries}, 0, context
    if args.command == "doctor":
        result = preflight(context)
        return result, 0 if result["ok"] else 2, context
    if args.command == "sync":
        return sync(context, args.dry_run), 0, context
    if args.command == "reset":
        lock = acquire_execution(context)
        if lock is None:
            return {"reason": "busy", "busy": True}, 0, context
        try:
            reset_task(context, args.task_id, lease=lock)
        finally:
            lock.close()
        return {"reset": args.task_id}, 0, context
    if args.command == "status":
        from flowforge_status import status

        return status(context, args.db), 0, context
    result, code = execute(args, context)
    return result, code, context


def _dispatch_profile(args: argparse.Namespace) -> tuple[dict, int, RuntimeContext | None]:
    from flowforge_profile_selection import (
        PROFILE_NAMES,
        describe_profile,
        read_task,
        set_project_profile,
        set_task_profile,
        task_profile_override,
    )
    from flowforge_profiles import resolve_profile
    from flowforge_run_workspace import IsolatedRunSpec

    if args.action == "list":
        return {"profiles": [resolve_profile(name).snapshot() for name in PROFILE_NAMES]}, 0, None

    context = resolve_context(args.project)
    task = read_task(context, args.task_id) if args.task_id else None
    if args.action == "set":
        if task is None:
            if args.name == "inherit":
                raise ValueError("inherit applies only to task overrides")
            context = set_project_profile(context, args.name)
        else:
            previous = task_profile_override(task)
            task = set_task_profile(
                context,
                args.task_id,
                None if args.name == "inherit" else args.name,
                expected_profile=previous,
            )
    if args.action == "fixture-run":
        report = Execution.run_isolated(
            context, IsolatedRunSpec(args.task_id, request_id=args.request_id)
        )
        return report, 0 if report.get("ok") else 1, context
    return {"profile": describe_profile(context, task)}, 0, context


def _dispatch_trello(args: argparse.Namespace) -> tuple[dict, int, RuntimeContext | None]:
    from flowforge_pool_identity import IdentityConflict
    from flowforge_trello import apply_pull, preview_pull
    from flowforge_trello_client import RemoteError, TrelloClient
    from flowforge_trello_export import NativeExportEvidence, apply_push, preview_push
    from flowforge_trello_setup import add_source, project_context
    from flowforge_trello_state import State, SyncError, sources

    context = None
    envelope = {"trello_schema_version": 1, "action": args.action}
    try:
        context = project_context(args.project)
        if args.action == "add":
            data = add_source(
                context,
                TrelloClient.from_env(),
                args.board,
                args.source,
                args.ready_list,
                interactive=not args.json and sys.stdin.isatty() and sys.stderr.isatty(),
                project=args.project,
            )
            return {**envelope, **data}, 0, context
        if args.action == "sources":
            try:
                local = sources(context)
            except SyncError as error:
                if error.code != "identity_missing":
                    raise
                local = {}
            return (
                {
                    **envelope,
                    "sources": [
                        {
                            "source": alias,
                            "board_id": mapping.board_id,
                            "ready_list_id": mapping.ready_list_id,
                        }
                        for alias, mapping in sorted(local.items())
                    ],
                },
                0,
                context,
            )
        if args.action == "status":
            from flowforge_trello_export import integration_status

            return {**envelope, **integration_status(State.open(context, args.source))}, 0, context
        if bool(args.apply) != bool(args.expected_plan):
            raise SyncError("plan_required", "Use --apply and --expected-plan together")
        State.open(context, args.source)
        client = TrelloClient.from_env()
        if args.action == "pull":
            report = (
                apply_pull(context, client, args.expected_plan, source=args.source)
                if args.apply
                else preview_pull(context, client, source=args.source)
            )
        elif args.apply:
            report = apply_push(
                context,
                client,
                NativeExportEvidence(args.source),
                args.expected_plan,
                source=args.source,
            )
        else:
            report = preview_push(
                context, client, NativeExportEvidence(args.source), source=args.source
            )
        issues = {
            "acceptance_unavailable",
            "auth_required",
            "conflict",
            "deferred",
            "inaccessible",
            "needs_reconciliation",
            "remote_error",
        }
        partial = any(outcome.disposition in issues for outcome in report.outcomes)
        code = 1 if partial and args.apply else 0
        return (
            {**envelope, "applied": args.apply, "partial": partial, **asdict(report)},
            code,
            context,
        )
    except (SyncError, RemoteError) as error:
        return {**envelope, "reason": error.code, "error": str(error)}, 2, context
    except IdentityConflict as error:
        return {**envelope, "reason": error.reason, "error": str(error)}, 2, context


def _dispatch_pool(args: argparse.Namespace) -> tuple[dict, int, object]:
    import flowforge_pool_identity as identity

    try:
        return _dispatch_pool_action(args)
    except identity.IdentityConflict as error:
        raise ValueError(f"{error.reason}: {error}") from error


def _dispatch_pool_action(args: argparse.Namespace) -> tuple[dict, int, object]:
    import flowforge_pool_identity as identity
    import flowforge_pool_migration as migration
    from flowforge_pool import filter_pool
    from flowforge_pool_models import IdentityBinding

    if args.pool_action == "list":
        result = _read_pool((args.project,) if args.project is not None else ())
        filtered = filter_pool(result, project=args.project, state=args.state)
        return _pool_result_json(filtered), 0, None

    context = resolve_context(args.project)
    if args.pool_action == "import":
        if args.apply:
            if not args.actor:
                raise ValueError("pool import --apply requires --actor")
            report = migration.apply_import(context, actor=args.actor)
        else:
            report = migration.inspect_import(context)
        return _pool_migration_json(report), 0, context

    if args.pool_action == "recover":
        report = migration.recover_import(context, action=args.action, actor=args.actor)
        return _pool_migration_json(report), 0, context

    if args.pool_action == "rebind":
        current = identity.read_identity(context)
        if current is None:
            raise migration.MigrationError(
                "identity_missing", "project has no platform identity to rebind"
            )
        expected = IdentityBinding(
            context.project_id,
            current.project_id,
            current.workspace_id,
            current.queue_id,
            identity.canonical(args.previous_workspace),
            identity.canonical(args.previous_queue),
        )
        moved = migration.rebind_identity(
            context,
            expected=expected,
            actor=args.actor,
            reason=args.reason,
        )
        return {"pool_schema_version": 1, "identity": moved.to_json()}, 0, context

    raise ValueError(f"Unknown pool action: {args.pool_action}")


def _read_pool(projects: tuple[str, ...], *, selected_only: bool = False):
    from flowforge_pool import (
        PoolProjectError,
        PoolProjectSnapshot,
        PoolSnapshot,
        ProductionAcceptanceSource,
        project_pool,
    )
    from flowforge_pool_identity import read_registration_views
    from flowforge_storage import read_tasks_jsonl

    views = read_registration_views()
    known = {view.registration for view in views}
    for project in projects:
        if project not in known:
            raise ValueError(f"Unknown project: {project}")
    snapshots = tuple(
        _pool_project_snapshot(
            view,
            PoolProjectError,
            PoolProjectSnapshot,
            read_tasks_jsonl,
            validate_rows=selected_only,
        )
        for view in views
        if not selected_only or view.registration in projects
    )
    return project_pool(PoolSnapshot(projects=snapshots), ProductionAcceptanceSource())


def _pool_project_snapshot(view, error_type, snapshot_type, read_tasks, *, validate_rows=False):
    if view.error_reason is not None:
        return snapshot_type(
            view.registration,
            read_errors=(error_type(view.registration, view.error_reason, view.error_detail),),
        )
    assert view.context is not None
    if view.binding is None:
        return snapshot_type(view.registration)
    try:
        raw_rows = read_tasks(view.context.tasks_file)
        if validate_rows:
            from flowforge_storage import validate_queue

            # Validate before projection, which indexes rows by TaskRef.
            validate_queue(raw_rows)
            if any(
                "platform_task_ref" not in row or "platform_schema_version" not in row
                for row in raw_rows
            ):
                # Pool listings can omit ordinary rows; preview must not treat a mixed
                # queue (which may have ordinary jobs running) as a complete picture.
                return snapshot_type(
                    view.registration,
                    binding=view.binding,
                    read_errors=(
                        error_type(
                            view.registration,
                            "partial_platform_queue",
                            "queue contains rows that are not enrolled in the platform pool",
                        ),
                    ),
                )
        rows = tuple(raw_rows)
    except (OSError, ValueError, TypeError, json.JSONDecodeError) as error:
        return snapshot_type(
            view.registration,
            binding=view.binding,
            read_errors=(error_type(view.registration, "read_error", str(error)),),
        )
    return snapshot_type(view.registration, binding=view.binding, rows=rows)


def _pool_result_json(result) -> dict:
    return {
        "pool_schema_version": 1,
        "tasks": [
            {
                "task_ref": task.task.to_json(),
                "registration": task.project,
                "state": task.state,
                "reasons": [
                    {
                        "reason": reason.reason,
                        "path": [item.to_json() for item in reason.path],
                        "detail": reason.detail,
                    }
                    for reason in task.reasons
                ],
                "run_refs": [run_ref.to_json() for run_ref in task.run_refs],
            }
            for task in result.tasks
        ],
        "project_errors": [
            {
                "project": error.project,
                "reason": error.reason,
                "detail": error.detail,
            }
            for error in result.project_errors
        ],
    }


def _pool_migration_json(report) -> dict:
    result = {
        "pool_schema_version": 1,
        "state": report.state,
        "row_count": report.row_count,
        "attempt_count": report.attempt_count,
        "reason": report.reason,
    }
    if report.manifest_id is not None:
        result["manifest_id"] = report.manifest_id
    return result


def main(argv=None, allow_legacy=False):
    arguments = sys.argv[1:] if argv is None else argv
    args = parser().parse_args(arguments or ["ui"])
    if args.command == "ui":
        return _launch_ui(args, menu=not (args.project or args.project_config))
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    try:
        result, code, context = dispatch(args, allow_legacy)
        envelope = {
            "schema_version": SCHEMA_VERSION,
            "command": args.command,
            "project": context.project_id if context else None,
            "workspace": str(context.workspace) if context else None,
            **result,
        }
    except (OSError, ValueError, RuntimeError, TypeError) as exc:
        envelope = {
            "schema_version": SCHEMA_VERSION,
            "command": args.command,
            "reason": "configuration_error",
            "error": str(exc),
        }
        code = 2
        if not args.json:
            print(f"Configuration error: {exc}", file=sys.stderr)
    if (
        args.command == "trello"
        and not args.json
        and code == 2
        and "error" in envelope
        and envelope.get("reason") != "configuration_error"
    ):
        print(f"Trello: {envelope['error']}", file=sys.stderr)
    if args.json:
        print(json.dumps(envelope, ensure_ascii=False, indent=2))
    elif code != 2 or "error" not in envelope:
        print(json.dumps(envelope, ensure_ascii=False, indent=2))
    return code


def ui_main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="FlowForge task UI for one selected project")
    selection(parser)
    return _launch_ui(parser.parse_args(argv), menu=False)


def _launch_ui(args: argparse.Namespace, *, menu: bool) -> int:
    try:
        overrides = configuration_overrides(args)
        if menu and any(value is not None for value in overrides.values()):
            raise ValueError("Project-specific overrides require --project or --project-config")
        context = None if menu else resolve_context(args.project, args.project_config, overrides)
        from flowforge_ui import TasksUI

        TasksUI(context, menu=menu).run()
    except (OSError, ValueError, RuntimeError) as exc:
        import sys

        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
