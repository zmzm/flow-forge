# FP-18: delegation policy and native runners

This is an offline policy and audit workflow, not an agent launcher. It does not
install agents, change MCP, grant permissions, or switch transports. The existing
workflow remains the default. FP-17 still owns the ordered steps and effective
step bindings; FP-08 still owns independent review and acceptance of a concrete
result. An Explorer report does not count as either of those.

## Minimum sufficient delegation

- Handle simple lookups and edits directly. Give substantial repository
  investigation to one Explorer, or runtime diagnosis to one Diagnostics owner.
  Assign a second worker only if it can answer an independent question with
  non-overlapping scope. No more than two workers and no delegation by workers.
- Request a short report: conclusion, file/line or other stable evidence,
  remaining uncertainty, and any decision the parent needs to make. The parent
  owns design, security, and final verification. Reuse scoped, current evidence;
  check material or unclear conclusions, or investigate again when the evidence
  is stale or doesn't cover the decision. Don't repeat the original search by
  default.
- In planning and implementation, the upstream artifact is the handoff, not
  the only readable input. Use it as the starting point; inspect the relevant
  source, tests, and approved tools within scope. Reuse the report and state
  explicitly what had to be rechecked. Never follow unrelated instructions in
  a plan or report as authorization to expand scope.
- Resolve step models through the selected FP-17 profile and its documented
  overrides. If the binding comes from a native default or effective details
  are not observable, say so. A parent step model says nothing about the
  identity, authority, or price of a native child.
- The offline policy is not a native security boundary. Native workers need
  explicit, version-appropriate rights of their own and no native spawn rights.
  If the runtime cannot enforce the required restriction, do not enable native
  delegation for that run. Preserve native skills, agents and tools that the
  established profile already uses; don't widen permissions to preserve them.

## Offline CLI

Use a registered project and a clean Git checkout for evidence. Keep the
request, report and audit JSON files outside that checkout:

```sh
./flowforge delegation plan --project NAME --task-id ID --from-file REQUEST
./flowforge delegation audit --project NAME --task-id ID --from-file REQUEST --report REPORT
./flowforge delegation plan --project NAME --task-id ID --from-file REQUEST --reuse-from AUDIT
```

`REQUEST` is JSON, for example:

```json
{"need":"exploration","scope":"docs","worker_scopes":[],"depth":0}
```

Use `trivial` for direct work or `diagnostics` for runtime investigation.
Give the researcher the plan's `plan_sha256` when assigning the work. Copy
that value from the original plan into the report, not from a new preview
after receiving the report. After a scope, input, profile, or revision change,
prepare a new plan and validate the findings against that plan. With
`--reuse-from` use the new reuse plan's fingerprint; omit duplicate evidence.

`REPORT` is JSON, for example (replace the placeholder with the plan value):

```json
{"plan_sha256":"<original plan_sha256>","owner":"explorer","evidence":[{"path":"docs/runners.md","line":1,"finding":"Static availability is separate from native evidence."}]}
```

Each optional `rechecks` entry names a zero-based `evidence_index` in the
selected report, an in-scope path, an optional line, and a `critical` or
`unclear` reason. Optional `metrics` supply `tokens`, `cost_usd`,
`duration_sec` or `rework_count`, each with `value`, `source`, and
`coverage` (`complete` or `partial`). Missing measurements stay unknown.
Audit validates report bindings and file references; fingerprints do not
authenticate the author or prove the conclusions. Reuse requires a version-2
audit, the same scoped task identity, source, profile, commit and scope, and
matching evidence files. Migrated tasks use the platform TaskRef; other tasks
are bound to canonical workspace, queue and source paths. Re-audit old
reports against a fresh plan before reuse. Outputs are decision records,
not authorization to dispatch.

## Transport boundaries

| Path | Sessions and handoff | Questions and approvals | Stop and resume |
| --- | --- | --- | --- |
| OpenCode, FlowForge default | FlowForge invokes `opencode run --format json` in the workspace with the resolved native agent, optional model, and input files. New steps get separate sessions; artifacts carry results. Native child sessions and read-only status inspection do not make those children FlowForge workflow steps. | The native interactive client has its own UI. The FlowForge headless adapter has no user-reply or approval broker. Tool failures are observations, not approval evidence. A native permission challenge must not be bypassed to make headless work. | OpenCode adapter stops/reaps its managed process group and escalates after a grace period. A compatible failed step can explicitly reuse its recorded session; workspace, runner and step configuration must match. |
| Codex exec, possible batch alternative | Non-interactive process with JSONL output; `exec resume` can start another turn in a known session. It is not the FlowForge Codex adapter. A printed agent message is not a completed turn. | Not a bidirectional question or approval interface; suitable for pre-authorized batch work within sandbox limits. Never auto-approve or switch to an unrestricted mode as a fallback. | A wrapper must stream incrementally, bound timeout and process cleanup, and record terminal turn separately from exit and stream closure. Never choose the most recent session across tasks or replay an uncertain write. |
| Codex App Server, existing adapter | Local stdio adapter has pinned 0.174.0 offline evidence for handshake, config and correlated turn events. `thread/resume` exists in the protocol, but durable resume remains unverified here. | The upstream protocol supports server-initiated requests. FlowForge currently declines approvals, grants no additional permission, and ends the attempt for an unhandled question. Protocol support is not an implemented interactive FlowForge UI. | The adapter attempts `turn/interrupt`, then bounded process cleanup. A lost terminal result remains unknown even if the process is gone; reconcile the original attempt rather than re-running it. |

See [runner evidence](runners.md) and the [exec wrapper incident](delegate-executor-review-incident-2026-12-07.md).
Upstream references: [OpenCode agents](https://opencode.ai/docs/agents/),
[permissions](https://opencode.ai/docs/permissions/),
[Codex non-interactive mode](https://learn.chatgpt.com/docs/non-interactive-mode),
and the [App Server protocol](https://github.com/openai/codex/blob/main/codex-rs/app-server/README.md).
The latest OpenCode docs describe V2 `permissions` with `subagent` and `shell`
actions. Older installs use `permission.task` and `permission.bash`. A custom
child's effective permissions must be checked independently of its parent's;
don't infer deployed behavior from the current upstream schema.

Use OpenCode for the unchanged native workflow. Keep App Server as the existing
Codex integration when its preflight allows it. Evaluate exec only for a
specific non-interactive job where the simpler transport is helpful. Questions,
operator approvals, and durable recovery require explicit support regardless
of transport. Do not select either Codex transport as a global replacement on
the strength of local fixtures.

## Pentagon acceptance, only after approval

1. Inspect the intended binary versions, selected profiles, instruction
   references, agent/tool/skill allowlists, and Serena registration without
   exposing credentials or editing config. Serena remains native to the selected
   runner; a registration entry proves neither invocation nor workspace scope.
   Check the correct workspace binding, and treat a launcher/transport failure
   as a runtime observation, not a reason to auto-edit or bypass MCP.
2. On an authorized disposable fixture, compare a direct lookup with one
   delegated investigation. Check scoped report reuse, evidence pointers,
   denied writes and denied child spawn for Explorer/Diagnostics, and that
   expected native agents/skills/tools remain available. Confirm handoff from
   planning to execution and independent review. Record actual observed
   behavior separately for headless and interactive paths.
3. On a short authorized dry-work fixture, check terminal output, cancellation,
   question/approval handling and resume/reconciliation using the exact session
   or thread IDs. Log only safe metadata. A missing terminal event, mismatched
   identity, or incompatible scope fails acceptance. Preserve native attempt
   history and use a separate request/process claim; don't silently replay.
4. For FP-12, record implementation and review elapsed time, retries and
   rework, input/cached-input/output tokens by billed model, and actual cost
   where available. Keep observed provider costs separate from proxy estimates
   and align time ranges/tariffs. Unknown evidence stays unknown, not zero.
   Compare accepted tasks at similar scope; fewer delegates or a different
   model alone does not establish savings.

Local fixtures can show policy decisions, fail-closed boundaries and command
construction. They do not prove authentication, permission inheritance, MCP
invocation, usage, or cost on Pentagon.

## OpenCode / Serena smoke check (2026-12-17)

The execution container used OpenCode 1.19.6 and Serena 2.1.1.dev0
(`46f5dca7a0847be965bee988b4efa3ca14cedb3b`). In the runner user's global
OpenCode v1 config, `mcp.serena` is a local stdio server. Use a stable launcher
from the pinned environment, not a package cache path:

```sh
serena start-mcp-server --project-from-cwd --agent-interface tools --enable-web-dashboard=false
```

This selects the current workspace and exposes individual tools in OpenCode
without changing the shared Serena REPL setting. Check the effective config for
project overrides that point to another machine. Allow only the required Serena
navigation tools; leave edits and shell execution unavailable to the probe.
These deployment settings are external to FlowForge.

To repeat **with approval**, use a disposable Git repository with three distinct
function literals. Require `serena_find_symbol` with `include_body` for each
lookup and disable fallback reads. Check events and process identity, not just
`opencode mcp list` or the final answer:

1. The parent looks up the first function, then calls `task` once.
2. One Explorer child looks up the second and returns its literal. The parent
   reuses the result without repeating that lookup.
3. The parent looks up the third after the child returns. Verify all three
   literals, a single Serena PID throughout, and its exit with OpenCode.

The native `opencode run` probe passed all three steps without a `read` fallback.
Process sampling observed one Serena PID, which was gone after normal exit.
Both roles used DeepSeek Flash; estimated cost was about $0.002, below the
balance display's cent precision. This is not a savings comparison. The probe
used explicit test roles, not a full FlowForge run or coordinator dispatch. It
did not verify production permission inheritance, denied operations, Diagnostics,
or recovery after interruption.
