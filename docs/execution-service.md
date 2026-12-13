# Asynchronous execution service (API 2)

`python3 -m flowforge_service` exposes an internal authenticated interface on port
8084 for gateways without a durable process manager. The foreground CLI described
in [hermes.md](hermes.md) remains supported and unchanged. Both paths use
`Execution.open/run_task` and canonical workspace → queue → runs locks under the
same OS user and canonical paths. This service implements neither batching nor a
queue, pipeline stages, checkpoints or task recovery. It executes exactly one
explicit task. `Execution` remains the execution/recovery owner.

Production `serve()` requires root so the bearer credential stays in a supervisor
separate from UID/GID 1000 model workers. Only the worker gets project write
access; strip `FLOWFORGE_EXECUTION_TOKEN` before spawn, with no supplementary groups.
The service receives no gateway/approver/Docker credential. Use a private network,
no published port, read-only source/config/library and allowlisted writable paths.
The root supervisor and UID 1000 must be able to access the request directory.
Run only one supervisor per request store. A singleton flock inherited by the
worker prevents replacement while an orphan worker still holds it.

Configuration:

- `FLOWFORGE_EXECUTION_TOKEN`: independent bearer token, at least 32 characters.
- `FLOWFORGE_EXECUTION_STATE`: private persistent request/process store (`/state`).
- `FLOWFORGE_EXECUTION_PROJECTS`: comma-separated exact registered IDs (`mentory`).
- Native `FLOWFORGE_CONFIG_DIR`/`FLOWFORGE_STATE_DIR`: same registrations and queues
  as operator CLI, with canonical paths and host lock namespace shared by UID.
- Optional `FLOWFORGE_EXECUTION_SERENA=true` preserves the prior integration's
  Linux Serena/provider child configuration. Model/provider credentials belong
  only to the executor, never its planner peer. No supervisor token is injected.

All endpoints require `Authorization: Bearer TOKEN`. No SDK/dependency is needed.

| Endpoint | Contract |
| --- | --- |
| GET `/health` | `api_version:2`, readiness from read-only preflight, `supports_fresh_session:true` |
| POST `/run` | `{workflow:"task-execution", request_id:"<lowercase UUID>", input:{project, task_id, task_sha256, fresh_session?}}` |
| GET `/runs/execution-<request_id>` | Native attempt result and bounded diagnostics, process state separately |

Unknown request fields, projects outside the service allowlist, malformed IDs/hash
and non-boolean `fresh_session` are rejected. Only `todo`/`failed` tasks can start;
fresh session requires a failed task. Validate source path/hash and native
preflight at intake and again under the execution lease before recovery/mutation.
The approved hash binds task source bytes, not an immutable snapshot of the entire
workspace or agent library. An intake fingerprint additionally fences task workflow,
agents/step selection, workspace and queue changes before worker dispatch.

The request key scopes one logical operation in this store, across process and
supervisor lifetimes. `execution-<request_id>` is deterministic. Omitted and false
`fresh_session` normalize to false. Same key/normalized payload returns the existing
run, including terminal/interrupted runs; different payload returns
`IDEMPOTENCY_CONFLICT` (409). Retain schema 2 records indefinitely; deleting a key
removes its deduplication guarantee. Rejections before persistence may leave no run.
Neither a missing GET result nor a lost POST response authorizes client replay.

## Native truth and crash windows

Schema 2 records contain only request identity/input, native queue locator, input
fingerprint, process claim/PID/exit/time/error metadata. They contain no task
status, progress, checkpoints, stages, queue rows, completed counts or outputs.
The native queue stores `execution_request_id` with attempt start before model
dispatch. Native history stores optional `request_id`, `status`, `outputs` and
`stage_id` alongside its existing attempt result. CLI attempts clear the current
request association and retain previous history. Old history rows need no migration.
The service reads the original queue, even if a registration is later reconfigured.
Native records must be retained for historical result lookup.

| Evidence | Public meaning |
| --- | --- |
| Durable request before spawn, `process_status:accepted` | Request accepted; no proof a process or native attempt started |
| Worker claim/PID, `running` | Worker began; `task_status:running` and attempt ID separately establish native attempt start |
| Native finalized history with matching request ID | `DONE`/`FAILED`, `outcome_known:true`; survives later CLI attempts and supervisor loss |
| Observed worker exit without process finalization | `interrupted`; no task failure is inferred from exit code |
| Retained accepted/running request on startup | `unknown`; no spawn or native queue recovery |
| Worker rejects before native dispatch | `rejected`, error code, no task attempt |

For compatibility public `status` remains RUNNING/DONE/FAILED. Terminal process
uncertainty uses FAILED plus `outcome_known:false` and an explicit review code;
this is not evidence that the task failed. `process_status` remains independent
even when native history proves DONE. Only native finalized history settles task
outcome; current task rows alone do not finalize a service request after a crash.
Success/failure counts are computed at read time. `outputs:{}` preserves the old
integration contract: production report bodies/raw logs are not exported. The
native artifacts/history retain them. Diagnostics expose allowlisted attempt,
session and failed-stage IDs with fixed summaries, never provider text or paths.

Durable intent precedes spawn; worker claim precedes `Execution.run_task`.
Crashes in either gap abandon/leave uncertain the same request, without automatic
retry. A supervisor restart only reconciles process metadata. Worker close uses
native cancellation, waits, then escalates to process termination after 15 seconds.
Task recovery/checkpoint resume remains a separately requested native execution.
This is a local filesystem/one-host process protocol, not distributed exactly-once
execution or protection against arbitrary host/storage corruption.

Schema 1 `execution-*` records from the former homelab executor are read-only
archives in the same store. DONE/FAILED responses retain their fields/results.
Old RUNNING is presented as review-required with `legacy_status:RUNNING`,
`process_status:unknown`, `outcome_known:false`; the file is never rewritten or
executed. A schema 2 submission colliding with an archived ID is rejected.
Unknown/corrupt record versions fail closed. No startup data migration exists.

## Verification and rollout

`tests/test_service.py` uses disposable registered projects and local fake
OpenCode, including HTTP auth, exact task selection, shared CLI locks, deduplication,
changed source/config rejection, history correlation, lost-response lookup,
restart/no-replay, killed worker, inherited singleton fencing, secret stripping
and legacy reads. Run `.venv/bin/python scripts/check.py` for all project checks.

Deploy with a compatible API 2 gateway; the former gateway omits the required key
and is deliberately refused. Drain work and back up native queues/history, request
store, approvals and Telegram relay claims before a separately authorized cutover.
Deploy this FlowForge checkout, then the native-service container, then gateway
and Telegram relay. Preserve the planner isolation. Verify capabilities/read paths
without running a task. Never roll back the reader to the schema 1 executor with
schema 2 records in its store; keep the API 2 reader or use a reviewed read-only
archive path. Do not clear claims, restore old approvals, or replay unknown work.

## FP-07 isolated offline pilot

Use `Execution.run_isolated(context, IsolatedRunSpec(...))` from trusted local
Python code against disposable registered Git projects. The spec accepts the local
task ID, expected base commit, optional expected TaskRef and revision, a wall-time
budget for runner steps, and a UUID request key. Use the same key to look up that
attempt. An optional RunControl cancels the scoped invocation. The pilot substitutes
a fixed local fixture for each selected workflow step and chains the step outputs.

The host needs Linux pidfds, Git, and an unprivileged Bubblewrap installation with
user, PID, and network namespaces. The fixture writes into a private checkout and
artifact directory. Its Git metadata and staged inputs are mounted read-only and
the host project and credential paths are outside its mounts. The supervisor owns
the logs, native history, and local result bundle. The fixture cannot publish or
deploy results. The technical outcome applies to this offline fixture, so the pool
does not treat a fixture success as a task implementation ready for acceptance.

Native history links the scoped RunRef, request key, native attempt, sessions,
workspace, and output evidence. On success the supervisor writes a local result
commit, if changed, in the private repository and seals a binary-capable diff,
outputs, logs, and observations in its bundle. API 2 can project linked native
history. Existing API 2 submit, CLI, and TUI paths retain their existing admission
and execution behavior. This pilot adds no public isolated-run transport.

For a stale reservation, `Execution.reconcile_isolated(context, task_id, request_id)`
uses the original request's terminal history or verifies a sealed bundle with prior
native cleanup and output evidence. If it cannot prove the outcome, the reservation
remains fenced. It does not rerun the request. The pilot's reservation is shared
across the user's registered projects and config/state root overrides.
