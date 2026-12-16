# FP-17 manual workflow profiles

Scope: manual selection in the registered-project CLI and TUI, the isolated
fixture, and FP-08 independent review. No automatic routing, live provider
dispatch for these profiles, Trello writes or deployment.

## Plan and gates

1. Preserve existing named workflow and unchanged legacy checkpoints for projects
   that have not opted in. Resolve task override > project default > legacy.
   Version the profile shape and advance a selection revision under the execution
   lock. Preserve task selection when enrolling a standalone queue in the pool.
2. Expose project and task selectors with a read-only preview. Escape cancels;
   selecting or saving never runs a task. Display configured roles/model bindings
   as templates, not evidence that a provider ran in the offline pilot.
3. Seal the profile, configured binding digests, ordered input/output contracts
   and selection revisions into the isolated attempt. Invalidate reuse and
   acceptance if these change. Ordinary dispatch rejects a non-legacy profile
   rather than skipping the distinct reviewer or accepting its own output.
4. Execute the selected implementation chain on fixtures, then use FP-08 review
   and explicit operator decision. A repair is tied to the prior review and takes
   a separate re-review. Preserve independent review even for a quick fix.
5. Exercise project/task precedence, inheritance, keyboard confirmation/cancel,
   stale configuration, checkpoint invalidation, no legacy bypass, and sealed
   repair evidence. Require the Linux/Bubblewrap isolated test in CI so a skip is
   not a green result. Local macOS evidence cannot substitute for Linux isolation.
