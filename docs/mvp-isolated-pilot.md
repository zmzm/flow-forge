# FP-12 isolated FlowForge pilot

Scope agreed on 2026-12-25: a disposable FlowForge project only. No
Notification Gateway access, external model requests or live board mutations
are part of this pilot. All decisions described below are fixture decisions.

## Reproduce

On Linux with Bubblewrap, Git, the development dependencies and working user
namespaces, run from the project root using the development interpreter.

```sh
python -m unittest -v tests.test_mvp_pilot tests.test_run_isolation tests.test_review \
  tests.test_profile_execution tests.test_profile_ui tests.test_project_pause \
  tests.test_coordinator_recovery tests.test_trello_export
```

Check for skipped tests. The main scenario needs both Textual and Bubblewrap.
It uses Projects → task → profile, checks that a direct live run is blocked,
then explicitly runs the isolated standard profile through the execution API.
The two expected artifact digests are computed from the task before launch.
A repeat of the same request must leave one attempt. A separate deterministic
review checks that result. A new TUI instance opens history and the result,
then the pilot confirms the matching fingerprint with `a` and `y`, and returns
to Projects. The original checkout stays clean. Review and acceptance leave
the native queue unchanged.

Related tests cover pause, cancellation, timeout, rejected stale decisions,
repair and repeat review, and lost Trello replies against a fake client.
The coordinator's real OpenCode interruption drill is documented in
[recovery](coordinator-recovery.md). It is separate from the isolated runner.
There is no claim of a single production transaction from a Trello intake
through automatic deployment. Direct execution of imported Trello rows
remains blocked.

## Pentagon sample

One additional measurement per profile used the same fixture task in fresh
temporary repositories. Elapsed seconds are wall durations from a monotonic
clock around isolated execution and the separate review call. These runs
required no corrections. A separate return-and-repair test covers rework.

| Profile | Implementation steps | Execution (s) | Review (s) |
| --- | ---: | ---: | ---: |
| legacy | 3 | 0.255 | 0.133 |
| small-fix | 1 | 0.111 | 0.128 |
| standard | 2 | 0.186 | 0.137 |
| full | 3 | 0.264 | 0.129 |

The standard sample used task `same`, request
`cbbd15f8-aca7-46fc-a050-fe8efc63bf03`, run
`fd40febb-98e9-417c-a2f7-cfdbdcec0ade`, review
`9a4d661f-2049-465e-a5c1-550cc4677c04` and decision
`1a5f64e6-dc66-4550-b0f5-9e4b8be7372d`. The output-execution.md SHA-256 was
`6934de590b05941fb05f376cd60c219a0a4d3a9226d396514cbe82f88168ae6d`.
Temporary workspaces and bundles were removed after verification.

Provider usage, cache hit rate and per-task billing are unknown. These times
measure local fixture overhead and cannot establish model savings or quality.
A keyboard-driven automated decision does not constitute personal acceptance.
