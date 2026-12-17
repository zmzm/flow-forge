# FP-10: platform screens, read-only first

**Status:** implementation plan and slice handoff. Full FP-10 acceptance is still open.

[FP-10](https://trello.com/c/njpPbtzq) follows the
[platform TUI direction](../specs/2026-12-06-flowforge-platform-tui-direction.md).
Reuse the FP-03 Textual shell and keep the existing project task screen and
legacy entry points. The first slice makes the five remaining main-menu
sections useful without transferring lifecycle ownership to the UI.

## Initial screen map (superseded by Projects-first below)

| Screen | Summary and details | Source and limits |
| --- | --- | --- |
| Tasks | Project, task ID, title and queue state; detail shows the full title and its project, effective profile and related run or decision evidence when available. | Discover registered contexts, then read and validate their queues. Queue state is not coordinator readiness or manual acceptance. Report unsynchronized, unreadable and malformed queues separately from empty ones. |
| Agents | Project defaults and per-task overrides; detail shows source, ordered workflow steps, role, runner, native agent and effective model. | Use `describe_profile`; label fixture-only and unknown bindings. Configured steps are not observed subagents. Show an observation only when scoped evidence supports it; otherwise show unknown, not zero. |
| Runs | Project and task, recorded attempt state and last known step; detail shows scoped attempt/session identifiers and available result evidence. | Use existing history projection and evidence verification. Do not equate a native session finishing with a successful FlowForge result or accepted work. Distinguish missing/unverified and legacy evidence from verified results. Usage and duration are unknown when not recorded or not correlated to this attempt. |
| Approvals | Pending decisions and their project/task; detail explains the implementation, reviewer run and checks or fingerprint when available. | Use `review_status` and only label `action == "decide"` pending. Stale, expired or invalid evidence cannot be treated as actionable. No decisions can be submitted from this slice. |
| Integrations | Project-scoped local Trello configuration, binding and recorded import/delivery state, distinct from connectivity. | Use `State.open` and `integration_status`; show not configured, locally configured/confirmed, or local error. No live probes, credentials, sync, retries that send changes, or inferred online status. |

Use the existing project context and scoped identifiers. Never index a global
row by a bare task or run ID: two projects can have the same ID. Scope and result
evidence must match before linking records. Unreadable state in one project must
not remove other projects' results. Build allowlisted summaries instead of
rendering raw logs, arbitrary metadata or secrets into a global screen.

## Navigation and safety

- Main menu opens a list; Enter opens details, Esc returns, `?` shows help and
  `u` refreshes or retries local reads. With stack-based details, preserve the
  previous list's selection, scroll and any filter. During refresh restore by
  scoped ID; if removed, fall back safely and say what changed.
- Keep section and project visible. Use compact summaries and scrollable
  single-column details at 60×18; test the ordinary 80×24 layout, long labels
  and resizing. Render dynamic strings as text, not markup. Loading, no data,
  no filter matches, partial errors and missing evidence must be distinguishable.
- Read potentially slow data off the UI thread, and discard results from
  superseded refreshes or closed screens. Back and refresh must not launch,
  accept, synchronize, recover or otherwise write anything.
- Keep the existing guard and stop-on-quit behavior for a UI-owned active run.
  Navigating the new screens does not cancel external work. Do not promise
  background detach or offer a run, pause, cancel or approve binding here.

## Verification and further work

- Exercise keys from the menu into each section and back; check focus, help,
  refresh, and restoration across list → detail → list. Cover a mixed set of two
  projects with overlapping IDs and a third unreadable project. Include a
  delayed read that arrives after Back or a newer refresh, and a selected row
  that disappears. Check compact layouts and literal rendering of markup.
- In fixture tests, require correct task/profile source, scoped/invalid history
  behavior, current vs stale approval evidence, and local integration status.
  Check that navigation leaves queues and evidence unchanged and never calls
  runner or Trello clients. Preserve existing project run and quit tests.
- This is not the complete FP-10 acceptance path. The eventual interactive
  flow must distinguish requesting a run, pausing/cancelling it, reviewing a
  result and explicitly accepting it through shared, scoped operations. FP-09
  currently provides only a [read-only preview](../../coordinator-preview.md);
  do not infer dispatch or pause support from that preview. Coordinator
  dispatch/pause, safe service-owned detach, interactive decisions, and the
  live FP-12 keyboard walkthrough remain outside this slice. Do not substitute
  a second scheduler or mirror approval authority in Textual.

## Legacy cleanup after UI parity

- Remove old menu placeholders, their fallback text and stale current docs as
  the new sections replace them; keep the no-detach and active-run warnings.
- Keep the existing project task screen and its editors. It owns explicit
  run/stop, workflow and profile edits, task filters, live events and safe
  quit. Read-only global views do not replace those behaviors.
- Keep direct project entry (including unregistered configs), `tasks-ui.py`,
  the environment-based fallback, `run-task.py` and `watch-task.py --json`.
  The bundled legacy service still uses `run-task.py` and its environment;
  the watcher has external consumers and a distinct v1 response contract.
- Before retiring a compatibility path, inventory its callers, provide an
  equivalent entry point with parity tests, migrate services/consumers, and
  verify rollback. Do not mix service or queue migrations into this UI change.

## First slice handoff

The five read-only list and detail screens are implemented. They expose
scoped queue status and workflow configuration, validated run records,
current pending decisions, and local Trello evidence. The operational
project task screen remains the entry point for edits and runs.

The full keyboard walkthrough is not complete: direct task-to-run links,
richer decision/reviewer evidence, live run timing and usage, service-owned
detach, and coordinator actions remain follow-up work. CI with Bubblewrap
is still required before merging the first slice.

## Projects-first navigation, approved 2026-12-17

The side-by-side global Tasks, Agents, Runs and Integrations views duplicated
the project task list. Start at Projects. Within the selected project, keep
the task queue, current/default profile controls and execution actions; use
the selected task to open its recorded attempts. Read-only integration
information belongs with that project, not in a second global table.

Keep the home surface deliberately small: show only items that need attention
(e.g. current pending decisions or recorded active/failed runs). A recorded
running phase is not live-process evidence. No items should mean no attention
panel, and unavailable evidence must not be presented as a verified empty
state. This is a read-only surface, not a way to accept or launch by navigation.

Back must preserve the project and task selection. Keep the existing direct
project entry points, edit and workflow/profile actions, active-run guard,
and stop/wait-on-quit behavior. Use the complete local project scope, not a bare
task ID, and continue to reject ambiguous or unsafe attempt evidence. Pause,
coordinator launch, full decision workflow and service-owned detach are not
part of this redesign.
