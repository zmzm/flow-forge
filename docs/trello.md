# Trello integration

FP-06 adds manual synchronization for registered FlowForge projects. Moving an open
card to the designated Ready list opts it into import. The card becomes visible in
the queue and pool and waits for platform authorization. Legacy automatic and
explicit execution share that restriction.

## Configure a project

Register the workspace with `flowforge add` if you have not already done so.
Provision dedicated Trello credentials (see below). From that workspace or a
subdirectory:

```sh
# Example URL: replace with the board you actually want to connect.
flowforge trello add https://trello.com/b/AbCd1234 --source gateway
# For scripts, name the intake list explicitly:
flowforge trello add https://trello.com/b/WxYz5678 --source family --list "Ready"
flowforge trello sources
flowforge trello status --source gateway
flowforge trello pull --source gateway --json
flowforge trello pull --source gateway --apply --expected-plan DIGEST
```

Any open list can serve as the source's Ready list. Interactive terminals offer
a numbered list; JSON and non-interactive calls require the exact list name or
full ID. A duplicate list name needs the ID. The command accepts a regular
Trello board URL, its short link, or its full ID, and verifies board and list
ownership via read-only requests to the Trello API. No tokens go into the
mapping. `--source` is optional at setup: by default the alias is derived from
the board name. A duplicate alias requires a new name. Repeating the same setup
does not overwrite or reset existing state.

A newly registered empty queue is enrolled automatically. Nonempty unenrolled
queues need an explicit `flowforge pool import` decision first (inspect before
using `--apply --actor NAME`). A directory source whose queue does not yet exist
needs `flowforge sync --project PROJECT` first. All writes by `trello add` are
local. It does not import, publish, execute tasks, or grant Trello write scope.

Use `--project PROJECT` when outside a registered workspace or when multiple
registrations match the current directory. Selecting a project does not select
a board. When more than one board is connected, both previews and applies
require a source alias; there is no implicit default or broadcast operation.
Local status and `trello sources` do not require a network connection.
Preview digests, stored receipts and outgoing operations belong only to the
selected binding. Two boards may feed one queue, but a transferred card is not
silently adopted by another binding. A pull captures title, description, URL,
labels and due date, not native Trello checklists. Imported cards do not run
automatically.

## Advanced configuration and existing installations

Auto-created named mappings live under
`$FLOWFORGE_CONFIG_DIR/trello/<project-uuid>.<source>.json`. Their outbound
status map is empty and result publication is disabled by default.
Existing `<project-uuid>.json` mappings are unchanged and listed as `default`;
a project with just one source still works without `--source`. Preserve the
binding UUID and existing files/receipts when adding another board. Inside a
trusted mapping the schema remains:

```json
{
  "schema_version": 1,
  "binding_id": "30c009fc-79a4-4e34-9b99-1d3ac8610331",
  "project_id": "174036eb-59e9-406c-85ef-9e82b7957dd1",
  "workspace_id": "000000000000000000000010",
  "board_id": "000000000000000000000020",
  "ready_list_id": "000000000000000000000030",
  "status_lists": {
    "running": "000000000000000000000031",
    "review": "000000000000000000000032",
    "blocked": "000000000000000000000033",
    "done": "000000000000000000000034"
  },
  "publish_results": false
}
```

Generate a fresh UUID for `binding_id`. Use the full 24-character IDs for the Trello
workspace, board and lists. List IDs must be distinct and belong to the mapped
board. Omit outbound states that FlowForge should leave alone. A board cannot be attached to a second project or source. Each active board and each imported card belongs to a single
binding. A moved card retains its original ownership until an operator resolves
the transfer.

Provision a dedicated Trello API key and token in the operator process as
`FLOWFORGE_TRELLO_API_KEY` and `FLOWFORGE_TRELLO_API_TOKEN`. Use a Trello account
that can access the mapped boards, with read scope for pull and write scope for
push. The REST client sends credentials in the OAuth authorization header.
[Atlassian authorization guide](https://developer.atlassian.com/cloud/trello/guides/rest-api/authorization/)

## Preview and apply

```sh
flowforge trello status --project PROJECT --json
flowforge trello pull --project PROJECT --json
flowforge trello pull --project PROJECT --apply --expected-plan PULL_DIGEST --json
flowforge trello push --project PROJECT --json
flowforge trello push --project PROJECT --apply --expected-plan PUSH_DIGEST --json
```

Status reads local mapping, import records and delivery receipts without Trello
credentials. Pull and push previews read current state and return a digest for
that project and operation. Copy the digest into the matching apply command.
A stale digest exits 2. A completed apply with per-card issues exits 1 and
includes the cards and outcomes in the JSON envelope. A preview with per-card
issues sets `partial` and exits 0.

A pull stores the imported title, description and Trello locator as an immutable
task snapshot separate from the directory inbox. Its revision includes the
observed labels and due date. A material update preserves native progress and
marks the source changed for explicit reset. During execution, a pull can record
a newer observation while deferring the source update.

Push projects existing FlowForge state onto the configured status lists. It can
map execution completion to Review. Moving to Done and publishing the result
require exact current result, review and acceptance evidence. The production
acceptance source is pending FP-08, so the CLI currently reports
`acceptance_unavailable` for these operations.

## Resolve conflicts

Inspect the card and the matching scoped task. Direct local edits to immutable
inputs and conflicting overrides require restoring the original snapshot or
resolving the override before pulling again. Archived, inaccessible and
transferred cards keep their local rows and history. Restoring access lets the
operator inspect them again. Unacknowledged list transitions require manual
reconciliation with the recorded list and action revision. FP-06 has no CLI
operation to accept a manual transition or rebind a transfer.

After an interrupted push, preview and apply again to reconcile the intent.
A move requires the destination and an action from the integration writer that
follows the planned list revision. A comment requires
exactly one matching delivery marker and matching writer or returned action ID.
If Trello cannot confirm delivery, the intent stays in reconciliation and the
adapter leaves the remote card as it is. Any manual resolution has to preserve the
receipt and avoid creating a duplicate comment.

Trello list updates are read, applied and then read back. Trello permits manual
changes between those calls. A change confirmed by the subsequent read requires
operator intervention. Job scheduling can use the same commands once the write
scope and schedule are approved. FP-06 runs these commands manually.
