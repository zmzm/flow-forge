# One installation, multiple projects

FlowForge is a finite foreground process. It launches the existing OpenCode engine,
keeps its sessions, timeout/heartbeat behavior, recovery and notifications, and exits
after a bounded batch. It has no daemon, embedded scheduler or Hermes dependency.
Python 3.10+ and Unix `flock` are required. The headless commands use only the
standard library. The TUI additionally uses the existing `textual`/`rich` packages.
Install the pinned UI dependencies with `python3 -m pip install -r requirements-ui.txt`
from the installation directory. See [development checks and module structure](development.md)
for the separate development environment.

## Paths and configuration

Keep code/resources in one installation (for example `/opt/flowforge`). Add that
directory to PATH or invoke `/opt/flowforge/flowforge` by absolute path. The executable
wrapper does not require installing a Python package.

Defaults:

| Location | Contents |
|---|---|
| `~/.config/flowforge/config.json` | Optional `{"defaults": {...}}` |
| `~/.config/flowforge/projects/<id>.json` | Registered project |
| `~/.config/flowforge/workflows/<name>.json` | Named workflow, existing step schema |
| `~/.config/flowforge/library/agents/` | Authoritative private Markdown agents |
| `~/.config/flowforge/library/resources/`, `prompts/`, `skills/` | Explicitly imported resources |
| `~/.config/flowforge/notifications.env` | Private Telegram settings; use mode 0600 |
| `~/.local/state/flowforge/<id>/tasks.jsonl` | Directory-mode queue |
| `~/.local/state/flowforge/<id>/artifacts/<task-id>/` | Stable directory-mode task artifacts |
| `~/.local/state/flowforge/<id>/runs/` | Unique attempt logs and OpenCode snapshots |

`FLOWFORGE_CONFIG_DIR` and `FLOWFORGE_STATE_DIR` override the two roots and **must
be absolute**. New-mode paths never depend implicitly on the launch directory.
Relative paths declared in JSON resolve against that JSON file. CLI paths resolve
against the invocation directory. Paths expand `~`, resolve symlinks and normalize
before execution. New-mode relative `task_file` values in existing queues resolve
against the workspace, matching legacy queues.

Settings precedence is CLI overrides > selected project JSON > central defaults >
built-in defaults. `--project NAME` and `--project-config FILE` are mutually exclusive.
No project is guessed; unknown names fail with exit 2. Explicit project selection
ignores legacy `PROJECT_DIR`, `TASKS_FILE`, `OPENCODE_BIN`, `.env` and batch/timeout
variables. Notification credentials still come from the service environment or
private `notifications.env`; they are never included in resolved configuration.
Process `TELEGRAM_*` settings override the private file. Project `"notifications":
false` disables notifications for that project.

Supported JSON settings: `workspace`, `tasks_dir` or `tasks_file`, optional
`source_mode` (`directory` or `jsonl`), `runs_dir`, `artifacts_dir`, `workflow`,
`workflow_file`, `agents_dir` (library root), `project_agents`, `agent_paths`,
`step_timeout`, `heartbeat`, `month_gate`, `max_tasks`, `stop_on_failure`,
`max_runtime`, `opencode_bin`, `notifications`. In directory mode an explicit
`tasks_file` optionally places the managed queue elsewhere. In JSONL mode it is
the authoritative queue and `tasks_dir` must be absent. Boolean settings must be
JSON booleans. Timeout/heartbeat values <= 0 disable those features; max_tasks
must be >= 1 and max_runtime >= 0. Batch runtime limits stop starting new tasks,
allowing the current task to finish.

See [central defaults](../examples/flowforge-config.json),
[directory project](../examples/directory-project.json) and
[existing queue](../examples/existing-queue-project.json).

## Clean setup with two projects

The commands below describe the current project-scoped interface. `flowforge ui`
opens the keyboard-led Projects list. The
[platform TUI direction](superpowers/specs/2026-12-06-flowforge-platform-tui-direction.md)
also covers task, run and integration details. Browsing them is not a second
scheduler or a second place to make approval decisions.

Supply your existing agent definitions through the import process below first.
No replacement prompts are bundled or invented. The bundled `steps.json` remains
the standard three-step workflow, including its explicit model overrides.

```bash
/opt/flowforge/flowforge project add smart-home \
  --workspace /srv/projects/smart-home --tasks-dir /srv/task-inbox/smart-home
/opt/flowforge/flowforge project add website \
  --workspace /srv/projects/website --tasks-dir /srv/task-inbox/website
/opt/flowforge/flowforge project list --json
/opt/flowforge/flowforge project show smart-home --json
/opt/flowforge/flowforge doctor --project smart-home --json
/opt/flowforge/flowforge sync --project smart-home --dry-run --json
/opt/flowforge/flowforge sync --project smart-home --json
/opt/flowforge/flowforge run --project smart-home --sync --max-tasks 3 --json
/opt/flowforge/flowforge status --project smart-home --json
/opt/flowforge/flowforge pool list --json
python3 /opt/flowforge/tasks-ui.py --project website
/opt/flowforge/flowforge ui
```

### Interactive startup and navigation

| Command | Initial screen |
| --- | --- |
| `flowforge ui` | Projects: setup instructions for an empty registry, a card for one readable project, or a filterable list |
| `flowforge ui --project NAME` | Selected project's tasks |
| `flowforge ui --project-config FILE` | Explicit config's tasks, even without registration |
| `python3 tasks-ui.py` | Legacy tasks using PROJECT_DIR/TASKS_FILE and the existing dotenv rules |
| `python3 tasks-ui.py --project NAME` | Selected project's tasks, as before |

The Projects view does not load legacy project variables or guess a project. With
`flowforge ui`, project-specific CLI overrides require an explicit selector and
never carry into other projects. This interactive command does not offer `--json`;
existing machine-readable commands retain their versioned envelopes.

Use arrows and Enter to open Projects and a task screen, Esc to return, `?` for
help, and `u` in Projects to refresh/retry. When the registry is empty, Enter opens
setup instructions; it does not create a project. Selection and scroll in Projects and
task selection/filter/scroll/event feed are retained per project during this app
session. Paths and individual project errors are shown in scrollable details.
Readable queue means only that the queue could be read, not that an executor or
integration is online. Unsynced directory projects show an explicit sync hint;
use the existing CLI sync command to create their queues.

In Projects, select a registration and press `p` to check its coordinator pause
state. Press `y` to confirm the displayed pause or resume action, or Esc to go
back. Pause blocks new coordinator admissions for that project. Active runs and
direct CLI and TUI runs are unaffected. Resume starts no work. The panel reports
unavailable when it cannot verify the pool registration or coordinator state.
It never initializes or repairs state. See [coordinator setup](coordinator-dispatch.md)
before using this control. After confirmation, Esc leaves the panel without
cancelling a pending save. Reopen it to read the latest state.

Navigation never starts execution, synchronizes or recovers queues. On the task
screen `r` explicitly runs the selection and `s` stops it. While a UI-owned run
is active, changing project or returning is blocked. Q requests stop and waits
for attempt finalization and lock release before exiting. This compatible
foreground lifecycle does not yet implement service-owned background detach.
In a registered project’s task screen, `h` opens recorded runs for the selected
task, `l` opens the current project screen’s event feed without reading archived
logs, and `i` shows local project settings and integrations. In the workspace,
`/` searches task IDs and titles; `f` cycles the queue-status filter. Use
`e` to edit the task, `g` to edit workflow steps, `w` and `p` for project and task
profiles, and `c` to clear the event feed. `a` on Projects
opens attention records when present. A recorded active attempt is not a live
check; integration evidence is local, not a connectivity probe. Enter opens
details, Esc goes back, and `u` refreshes local data. Coordinator dispatch
remains a CLI action. Use Projects for coordinator pause and resume.

Use `--project-config /path/project.json` on doctor/sync/run/status/reset/TUI as an
alternative to registration. Registration fails on an existing id. Inspect/edit
the documented JSON directly to update project settings. Neither repository needs
FlowForge files or copies of shared agents. Project `.opencode`/MCP settings and
project instructions remain available because cwd, `--dir` and `PWD` all point to
the workspace. Project files cannot change FlowForge's central settings.

## Existing JSONL queues and compatibility commands

A queue contains one JSON object per line. A minimal pending task is:

```json
{"id":"task-1","task_file":"tasks/first-task.md","status":"todo"}
```

The example resolves the task path relative to the workspace. Older
[example rows](../fake-tasks.jsonl) show the wire format but include obsolete
`steps` and `step_labels` fields; use workflows and optional `run_steps` instead.

Without an explicit project, the legacy launchers read `PROJECT_DIR` and
`TASKS_FILE` from the process environment or `.env` in their working directory
(environment wins). Keep `steps.json` beside the legacy queue. See the
[compatibility server setup](headless-server.md#3-env-configuration)
and [environment template](../.env.example). To retry a failed legacy task with a
two-hour per-step timeout, use
`python3 run-task.py --task-id task-1 --step-timeout 7200`; `0` disables the
per-step timeout for that invocation.

## Task discovery and artifacts

Directory mode discovers **only** regular `task.md` files recursively, one task
per parent directory. Root-level `task.md` is supported with source key `.`. The
full relative parent path is the source key. IDs use the first 20 hex characters
of SHA-256 of that key, prefixed `task-`; both `a/common` and `b/common` are distinct.
New tasks are appended in lexicographic source-key order with status `todo`.
IDs remain stable when another task is inserted earlier. Renaming a source creates
a new task and retains the old entry as missing. Collisions, empty descriptions,
invalid UTF-8 and malformed/duplicate queue IDs fail before replacing the queue.
Directory and file symlinks are skipped; execution rechecks containment and refuses
changed sources and symlinks. There is no configurable discovery pattern in v1.

Sync preserves status, sessions, outputs, run_steps, workflow/agent overrides,
history and unknown fields. Source changes set `source_changed` and report the
observed hash; they do not reset status or rerun completed work. Missing sources
set `source_missing`; entries are retained and cannot execute. Restore the source
and sync to clear missing state. Explicitly acknowledge a changed source with:

```bash
flowforge reset --project smart-home --task-id task-HASH --json
```

Reset requires execution locks, records prior state in history, archives the
stable artifact directory to a `.reset-<uuid>` sibling, clears session, outputs,
checkpoints and stage metadata, and sets `todo` using the observed source hash.
For JSONL projects with beside-source
outputs, reset clears queue metadata but leaves old files for manual review.
Those files cannot satisfy a resume checkpoint after reset.

`sync --dry-run` creates no directories, queues, lock files or artifacts. Doctor
and status are also read-only and never execute agents. `run --sync` synchronizes
under execution locks, then processes tasks. Sync on a JSONL-only project is an
explicit configuration error, including `run --sync`; omit it for that mode.

Directory-mode source files are read-only **from FlowForge's perspective**.
Generated plans and reports use the stable artifact directory, with absolute
output paths in prompts. The first input is task.md; every later input is the
preceding output. These paths are a storage convention, not a process sandbox;
OpenCode retains its OS permissions. Review existing agent edit permissions when
moving outputs outside `.opencode/tasks`. New JSONL registrations keep beside-source
outputs unless `artifacts_dir` is explicitly set. No existing output is moved.

## Workflows and agents

Use `flowforge runner list --project <id>` to inspect static availability before
selecting a runner for a workflow. See [Runner configuration and availability](runners.md)
for the Codex runtime binding, versioned reports, and recovery behavior.

Workflow priority: invocation `--workflow NAME` > task `"workflow": "NAME"` >
project workflow (`workflow_file` when explicitly set, otherwise `workflow`) >
central defaults > bundled default. A project named workflow overrides an inherited
central workflow_file. Explicitly missing/invalid selections fail, never fall back.
An explicit workflow_file must exist. The legacy missing steps.json fallback remains.

The default is exactly concept/concept-plan, grounded/grounded-hard,
execution/execution-plan, in that order. Its shipped per-step model overrides are
preserved. Importing 11 or 100 agents does not add workflow steps. A task may select
a shorter/longer named workflow; `run_steps` still only selects existing IDs and
wins over automatic failed-task resume. Task `agents` replace individual step
agents. One agent may serve multiple steps. Optional step `agents` lists are
suggestions, never whitelists.

```bash
flowforge workflow list --json
flowforge workflow show default --json
flowforge workflow save review-only --from-file /path/review-steps.json --json
# Updating a shared named workflow requires an explicit --replace.
flowforge agent list --project smart-home --json
flowforge agent show grounded-lite --json
flowforge run --project smart-home --workflow review-only --max-tasks 2 --json
```

Agent catalog/inspection expose identifiers, description, model, origin, dependency
paths and validation issues, never the prompt body, permissions or credentials.
The TUI task editor shows compatible catalog IDs, accepts any of them without
editing favorites, and allows changing the task's named workflow. Its step editor
supports any ordered number of steps. In new mode saving the default step editor
forks it into `<project-config-stem>.flowforge/workflow.json` next to the selected
project config and points only that project to it. It never edits a shared named
workflow. Task-specific named workflows are edited through workflow save --replace.
In legacy mode the step editor still edits the selected steps.json.

Each attempt snapshots the central library into a private runs directory and sets
**OPENCODE_CONFIG_DIR only in the child environment**. OpenCode's native Markdown
loader reads the complete YAML frontmatter and body, including tool, permission,
provider and model settings. FlowForge's scalar parser is only for catalog display;
it does not translate or strip native metadata. OpenCode resolves the full YAML
schema at execution; doctor catches missing definitions/frontmatter, common legacy
field errors and dependencies but is not a complete YAML/schema validator.

This mechanism was checked against the [OpenCode configuration documentation](https://opencode.ai/docs/config/#custom-directory)
and [v1.18.32 loader source](https://github.com/anomalyco/opencode/blob/v1.18.32/packages/opencode/src/config/config.ts).
An isolated `opencode debug config` probe with version 1.18.32 confirmed prompt,
model and permission loading. No authenticated live model run has been performed;
verify that separately in a disposable workspace with your providers and MCP tools.

Central agents are authoritative. A same-name project Markdown/JSON declaration
that differs from the central definition is rejected by preflight by default to
prevent silent native deep-merge collisions. Identical retained copies are allowed;
the central definition remains the source of the execution snapshot.
Explicit `"project_agents": true` enables project definitions and gives them
precedence over central names. Both `.opencode/agent` and `.opencode/agents` and
project OpenCode JSON/JSONC agent declarations are recognized. OpenCode's ordinary
user/provider defaults still apply to fields left unspecified; enforced managed
OpenCode policy can override ordinary settings. Existing global OpenCode config
is never overwritten. Model metadata comes from the same selected definition that
is snapshotted; a workflow model remains an explicit `--model` override. FlowForge rejects OPENCODE_CONFIG_CONTENT overrides of selected agents because
OpenCode loads that content later; unrelated environment configuration is preserved.

## Shared task pool

The read-only pool command projects every registered project through one immutable
queue snapshot and the native attempt history. It never writes queues, identity,
history or acceptance data and never takes execution locks.

```bash
flowforge pool list --json
flowforge pool list --project smart-home --json
flowforge pool list --state blocked --json
flowforge pool import --project smart-home --json                 # dry-run only
flowforge pool import --project smart-home --apply --actor YOU --json
flowforge pool recover --project smart-home --action resume --actor YOU --json
flowforge pool recover --project smart-home --action rollback --actor YOU --json
flowforge pool rebind --project smart-home \
  --previous-workspace /old/workspace --previous-queue /old/tasks.jsonl \
  --actor YOU --reason "workspace moved" --json
```

Pool JSON uses `pool_schema_version: 1`. `tasks` contains `task_ref` (project,
workspace and queue UUID plus the local task ID), `registration`, computed `state`,
`reasons` and `run_refs`. `project_errors` reports per-registration failures as
`project` and a stable `reason` code. A successful list may return partial
`project_errors` with exit 0; healthy projects are still projected. Unknown
`--project` filters and malformed CLI input return exit 2.

`pool list` reads registrations and identity metadata once, validates each
binding's locators and ownership across all known bindings, and quarantines
malformed registrations, invalid identities, queue read failures and UUID/locator
conflicts. It does not synthesize temporary platform IDs for unimported projects.
The graph is computed from the full snapshot before `--project`/`--state` filters
are applied, so a dependency through a project outside the filtered result still
affects the visible state. Multiple queues are not a globally atomic snapshot, and
a pool read is not an admission or dispatch decision.

`pool import` is read-only unless `--apply` is present. Import, recover and rebind
share the durable identity/migration owner API: they acquire canonical execution
locks, then the platform registry lock, then the queue mutation lock. Rebind
requires the stored identity to match `--previous-workspace` and
`--previous-queue` exactly and blocks when the new queue is already owned by
another binding. Production acceptance evidence remains unconnected until FP-08;
dependency-managed platform rows are never dispatched through the legacy
`flowforge run` or `run-task.py` paths.

## Reliability and monitoring

Execution acquires locks in fixed order: canonical workspace, canonical queue,
then runs/.flowforge.lock. Workspace/queue hashes share a per-user namespace under
`/tmp/flowforge-locks-<uid>` (fixed independently of TMPDIR), independent of config,
registration, state directory or cwd. Aliases and alternate registrations conflict.
Distinct workspaces with distinct queues/runs can run concurrently. Do not remove
lock files while workers are active. Workers in separate containers/users need a
shared execution/locking deployment; these local locks do not coordinate hosts.
The runs lock also interoperates with the pre-migration runner during cutover.

Queue mutations (sync, execution status/history and TUI field edits) use a short
blocking `<canonical-queue>.mutation.lock` transaction, re-read the latest queue,
then atomically replace/fsync. They preserve unrelated edits. Queue readers never
create locks. Execution locks are held before stale-running recovery; recovery
only touches the selected queue. External writers must use the same transaction
protocol rather than directly replacing an old full-queue snapshot.

Automatic runs pick only `todo`; failed tasks require explicit selection. New
projects are ungated by default; `month_gate: true` restores legacy month behavior.
Each step has its own session; only the first resumed step may reuse the saved one,
when its recorded step and revision still match.

### Resume with a fresh session

To recover a failed task without restoring its previous OpenCode conversation:

```bash
./flowforge run --project NAME --task-id TASK_ID --fresh-session
# --project-config /absolute/path/project.json is also supported.
```

This is an explicit, single-task operation. It requires a failed task and rejects
automatic queue selection, `--sync`, `--max-tasks` and `--max-runtime`. A stale
`running` task may first be recovered to `failed` under the normal execution locks.
There is no automatic fresh-session retry, project default or TUI toggle. Legacy
entry points and ordinary runs retain their existing session behavior.

Session recovery and workflow recovery are independent: the normal checkpoint
validator still selects the first unfinished or invalid step. Valid Concept and
Grounded checkpoints therefore skip directly to Execution. Invalid checkpoints
rerun as usual; explicit task `run_steps` still takes precedence. Fresh mode does
not reset the task, delete artifacts, clean the repository or discard workspace
changes. If every checkpoint is already valid, no agent is launched.

The resumed step receives no `--session` argument. Its normal agent, model,
permissions and child environment remain in effect. Execution receives concise
recovery guidance alongside the grounded plan and the current attempt's completion
contract: inspect and preserve the workspace, identify completed work, finish
remaining requirements, reassess debugging assumptions and verify the result.
Existing artifacts and diagnostics are task data; previous logs and session
contents are not injected. These runtime instructions do not enter workflow
fingerprints. Successful Execution still requires the current attempt's valid
completion report.

Session events immediately persist the new ID. Until one arrives, the current
attempt's session is null, including on spawn errors or cancellation. Existing
history is retained; the fresh attempt also records `previous_session_id`, so an
older queue without attempt history retains a reference to its displaced session.
No OpenCode session is deleted. Attempt logs, `run_start` events and new history
entries report `session_strategy`: `reuse`, `fresh_explicit`, `new_incompatible`
(saved stage or fingerprint differs), or `new` (no reusable session).

For future authorized integrations, use the existing execution lease:
`Execution.run_task(task_id, callback=..., control=..., fresh_session=True)`.
The lease owns locks, stale recovery, preflight and attempt history. The low-level
`pipeline_runner.run_selected_task(..., fresh_session=True)` also supports the
option but requires the caller to hold execution locks, as before. Both options
default to false. Authorization remains the integration's responsibility; no
Hermes approval or external API contract changes are included.

Unique timestamp/UUID attempt logs retain the `_<task-id>.log` suffix; queues expose
attempt_id, current session and log path during execution. A shared execution lease
owns locks, recovery and attempt history for both CLI and TUI runs. A successful
step requires exit 0, no OpenCode error event, and its expected output.
Stop/timeout/error/exception still fail the task. Logs are written as lines arrive;
only session/error summaries stay in memory. Subprocesses run in a separate process
group, receive SIGTERM on stop/timeout, and escalate to SIGKILL after ten seconds.
Every exit path reaps the direct child and terminates remaining members of its group
before returning execution ownership. Quitting the TUI waits for this finalization.

Each successful step immediately persists a checkpoint with a chained source and
workflow fingerprint, effective selected agent definition in project mode, input
hash and output hash. Resume skips only verified checkpoints, starting at the first
invalid or missing one. A partial output from a failed step is never a checkpoint.
Explicit reruns invalidate checkpoints from their earliest selected step onward.
Older failed queues without checkpoints rerun all unverified steps; existing files
are retained. A saved session is reused only for the first resumed step and is
discarded when its recorded step or revision differs. Checkpoints do not track
arbitrary changes to the workspace or external resources used by an agent.

Doctor inspects all task sources and workflows. Execution validates shared queue
structure and the selected task; an unrelated completed or missing task does not
block an explicit healthy selection. Batches validate tasks as selected and stop
with a configuration error on invalid task configuration, retaining earlier results
and history. They do not silently skip invalid pending tasks.

For the legacy status watcher, `python3 watch-task.py --once` prints one
report, `--interval 10` changes the default five-second refresh, and `--db FILE`
selects another OpenCode database (default `~/.local/share/opencode/opencode.db`).

Project status uses the recorded session, checks the workspace when the SQLite
schema exposes it, and only falls back to titles containing a hash of the canonical
workspace **and** queue. Matching task IDs in another project are insufficient.
Children of a correlated session are shown under that session. Unrelated sessions
are omitted from project status. Unknown SQLite schemas produce an inspection issue.

`watch-task.py --json` without project flags retains its original schema-version-1
contract for external status consumers. `watch-task.py --project NAME --json` uses the
new CLI envelope instead. External status consumers need no change.


### Inspect one recorded attempt

In a registered project's task list, select a task and press **h**. Select the
attempt you want (newest first) and press **Enter** to inspect its outcome,
recorded steps and, when available, verified result commit and artifact names.
The review verdict, if present, is a historical receipt for that exact result,
not an approval action or a statement about whether it can be accepted now.
Native attempts without a sealed bundle still show their recorded outcome;
older, unversioned history and archive log files are not treated as results.
**Esc** returns to the same attempt, and **Esc** again to the selected task.
Navigation does not run a model or change the queue.

### Read a saved log without running the task

In the task list press **l** for the current screen’s live event feed. Press
**a** there to inspect the selected task's last explicitly recorded log. For a
specific native attempt use **h**, select the attempt, then press **l**. Esc
returns without changing the selection. Only a direct regular file in this
registered project's exclusive runs directory is eligible. Its name, recorded
reference and FlowForge header must agree on the task and attempt. Old files
without that evidence stay unavailable; the UI never searches for a similar log.

The view shows at most the last 16 KiB / 100 lines as literal text. Archives
may contain private prompts or tool output; inspect before sharing. A recorded
duration is shown only for the matching history entry. Reported tokens/model
come from recognized events for an explicitly recorded OpenCode session in the
displayed tail: step counts are **not** whole-run totals. Missing observations
are not estimated, and configured models are not presented as observed.


### Accept the selected result

In **History**, select the recorded attempt and press **a** to check eligibility.
This only reads local evidence. If it is the current independently reviewed result,
the confirmation shows the project, task, run and result fingerprint. **Enter** or
**Esc** cancels (the default); **y** records acceptance for that exact result.
A changed, expired, missing or ambiguous decision cannot be accepted. This uses
the same operator decision as the CLI: no agent starts and the queue is not rewritten.
