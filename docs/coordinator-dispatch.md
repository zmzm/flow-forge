# Foreground coordinator for registered OpenCode projects

Use this path only for a trusted, disposable or explicitly authorized checkout.
OpenCode runs **in the registered workspace** with its native permissions. Use a
separate registered clone for trials. The one-run grant does not provide a
sandbox. It does not enable scheduled execution, review, repair, Trello export
or automatic retry. Legacy run, UI and service entry points retain their
existing policies. Their starts are outside coordinator pause.

## Prepare and inspect

1. Register a project with an existing clean Git checkout, external task
   sources and state. Configure its trusted native agents and workflow. Sync
   and inspect the queue. Use the existing [pool import](projects.md) procedure
   to enroll the project. Pending dependencies, Trello intake without platform
   authorization and unsupported profiles stay blocked.
2. On a **new installation only**, run `./flowforge coordinator init`.
   Every process must use the same private state root. Preserve
   `coordinator-v1` with its receipts and the pilot reservation when backing
   up. If the journal is missing or damaged, follow [recovery](coordinator-recovery.md).
3. Review the project registration, clean base revision, complete task file,
   workflow, models, instructions and tools. Choose one task ID, a future
   Unix expiry for starting work, and a positive time limit in seconds.
   Save the proposal outside the workspace in a private directory.

```sh
umask 077
./flowforge coordinator prepare --project "$project" --task-id "$task" \
  --expires-at "$expires" --max-seconds "$limit" --json > "$proposal"
cat "$proposal"
```

Preparation starts nothing. Record the request UUID and check the project,
task reference, revision, source digest, profile, approval digest and limits.
The approval digest binds the reviewed grant and registration. It is not a
signature. Control access to the local account and never take an approval
digest from task text or model output. Use the same reviewed proposal when
looking up interrupted work. Preparing again generates a different request.

## Authorize at most one run

OpenCode cannot guarantee an aggregate monetary ceiling over native calls
and subagents. Any required `--max-cost-micros`, including zero, returns
`budget_unenforceable`. Unknown cost stays null. If the operator separately
authorizes one time-bounded run with unknown spend, pass the **reviewed**
digest and explicit consent. This command can incur provider charges.

```sh
./flowforge coordinator tick --project "$project" --from-file "$proposal" \
  --approve "$reviewed_digest" --allow-unknown-cost --json
```

The foreground owner runs the existing pipeline. The time limit includes
admission after claim and initiates cancellation at the deadline. Termination
and cleanup may take longer. If the owner dies there is no background timer.
A new caller must reconcile the original request. Terminal execution is
separate from review, human acceptance and external delivery.

## Control from another terminal

```sh
./flowforge coordinator status --project "$project" --request-id "$request" --json
./flowforge coordinator pause --project "$project"
./flowforge coordinator stop --project "$project" --request-id "$request" --run-id "$run"
./flowforge coordinator reconcile --project "$project" --request-id "$request" --json
./flowforge coordinator resume --project "$project"
```

Read the exact run UUID from the receipt. Status reads the journal. Reconcile
checks native evidence and can deliver a stop. A stop request alone does not
prove cleanup. Pause blocks new coordinator admissions for that project and
leaves active work alone. Resume clears the pause without starting anything.
A repeated tick for a consumed request only reconciles. If the outcome stays
unknown, keep new work blocked and preserve the original evidence.
