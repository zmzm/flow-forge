# FP-09: read-only coordinator preview

```sh
./flowforge coordinator preview --project my-first-project --project my-second-project --json
```

The command reports the same scoped task identities and blockers as the shared
pool. Supply registrations explicitly in priority order. Only selected queues
are read; registration identity metadata is checked globally for conflicts.
Dependencies outside the selection cannot establish readiness. A selected
queue is unavailable if it has malformed or duplicate rows or mixes enrolled
and ordinary tasks. A candidate, if any,
is a suggestion only; it is not a reservation, approval, or start. An unreadable
selected project or a running task in the selected scope suppresses the
suggestion. A pool task is considered only when its projected state is `ready`
with no blockers; ties within a project use the complete task identity.

The current production pool supplies neither an approval adapter nor verified
readiness inputs to this command. Expect a null candidate until those inputs
are wired. A `todo` row, a plan, or successful execution alone is not proof of
readiness. The positive selection path is currently covered by offline test
fixtures only. Snapshot inspection is not consistent with concurrent mutation
across queues and must not be used to authorize dispatch.

There is no tick, persistent claim, pause/stop, model call, or budget enforcement
in this slice. No queue, files, permissions, or services are changed by
preview. Wiring a launch path is separate from preview and depends on FP-18
acceptance, exact-result approval, budget, and durable duplicate prevention.
