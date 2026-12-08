# Runner configuration and availability

`flowforge runner list --project my-project` reports availability for OpenCode and Codex
without launching either runner. Use `flowforge runner show codex --project my-project --json`
for a versioned report for one runner. The CLI envelope and each runner report use
`schema_version: 1`. These reports only confirm static availability and never launch a model.
Project `doctor` and `run` preflight resolve the selected steps and separately report missing
native model, instruction, or configuration evidence before dispatch. Capability evidence
identifies what local checks and offline fixtures cover. Native authentication, provider
behavior, roles, subagents, skills, tools, and usage remain unverified until there is evidence
from the intended runtime.

A workflow step without a `runner` field uses OpenCode. It needs an `agent` field. An
explicit step `model` overrides the model in the agent definition. When no override is
present, OpenCode resolves its native defaults.

A Codex step explicitly selects its runner, FlowForge role, and runtime binding.

```json
{
  "id": "implementation",
  "label": "Implement",
  "runner": "codex",
  "role": "implementer",
  "native_binding": "runtime"
}
```

Set `codex_bin` and an absolute `codex_home` in the registered project's JSON configuration.
For a single invocation, use `--codex-bin` and `--codex-home`.
Use a Codex home dedicated to the intended runtime. FlowForge passes it to the child
process without changing the parent environment. The `runtime` binding selects that
environment. The role identifies the workflow step and carries no native profile or
subagent semantics. Set up any required authentication and native configuration in that
environment before using it. FlowForge reports static availability separately from
runtime evidence about the effective configuration. The Codex adapter requires verified
model, instruction, and configuration evidence before it starts a real turn. Offline
fixtures use injected processes and leave native verification open.

The Codex transport uses the local App Server over stdio. Its offline protocol fixtures
are pinned to Codex CLI 0.174.0. The adapter rejects approval requests and has no handler
for interactive questions. Cross-runner handoff uses workflow artifacts. Session reuse
requires evidence for the same runner, workspace, and step configuration.

When dispatch or cleanup is uncertain, FlowForge preserves the attempt history and can
block further work in the workspace. If cleanup is confirmed and the outcome remains
unknown, the affected task remains blocked. Reset and fresh-session execution honor
these checks. Clearing a block requires reconciliation with evidence for the original
attempt.

| Capability | Evidence |
| --- | --- |
| OpenCode step execution, progress events, timeout and cancellation | Local fake OpenCode subprocess tests |
| Codex stdio handshake, configuration read, correlated turn events and interrupt | Generated 0.174.0 schemas and offline protocol transcripts |
| Codex approval and question handling | Command and file approvals are declined, permission requests receive no grants, and questions end the attempt |
| Durable resume and reconciliation for Codex | Unverified. A lost terminal result remains unknown even when process cleanup is confirmed |
| Codex authentication, provider model, native roles, subagents, skills, tools, usage | Unverified in the selected runtime |

Durable process evidence uses Linux boot and process start identifiers from
`/proc`. When the worker cannot obtain those identifiers after spawn, it retains
the workspace guard for reconciliation.
Cleanup is scoped to the adapter's process group. If an escaped descendant keeps
an inherited stream open, the worker records cleanup as unconfirmed.
