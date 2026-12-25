# Recovering an interrupted coordinator cycle

For the [foreground coordinator](coordinator-dispatch.md), inspect the original
request with `flowforge coordinator status --project NAME --request-id UUID`
and use `coordinator reconcile` with the same arguments. Preview stays read-only.
There is no recovery daemon. A terminal run, a user-accepted result and delivery
of that result to Trello are three different facts.

## First: contain and preserve

1. Stop **new admissions** by the caller. If the private journal is healthy,
   `pause(project_id)` blocks new grants for that project. Pause neither proves
   that a worker stopped nor prevents reconciliation of an already consumed grant.
   With missing/corrupt state, keep callers stopped externally; do not initialize
   fresh state, clear locks, alter receipts or issue a replacement grant.
2. Quiesce all writers before taking a consistent snapshot (or use one
   point-in-time filesystem snapshot). Preserve project config/registration,
   workspace and queue identities, task source generations, native queue/history,
   request/process claims, the private coordinator directory, sealed run/review
   evidence, and Trello mapping, card-owner bindings and delivery ledgers.
   Keep permissions, stable paths and the source revision. Record snapshot time
   and the last observed request/run/card IDs separately; keep backups private.
3. Restore a **copy** with all external transports, scheduled jobs and real
   credentials disabled. Do not copy a live process lock to establish ownership:
   verify ownership/liveness through the normal lock protocol. Resolve the
   complete project/workspace/queue/task identity, approved revision, request ID
   and run ID before trusting an observation. If a consistent snapshot, current
   native authority or a needed receipt is unavailable, stop for operator review.

## Choose the next action by the last durable evidence

| Observation | Recovery action | What must not happen |
| --- | --- | --- |
| Trello import interrupted | Rerun the bounded import preview and inspect/apply its recovery plan in the fixture. Verify exactly one bound queue row and preserved source snapshot. | An imported card is not permission to execute. |
| Healthy journal with no claim | Recheck current approval, profile, dependencies, revision, caps and expiry before any prospective admission. If the journal was restored from a backup, first rule out work after that snapshot independently. | A missing claim in stale or partial data is not proof of no dispatch. |
| Claim present; spawn may or may not have happened | Reopen the existing journal, then `reconcile(request_id)` using **lookup**, never submit. Match request and full RunRef. | No replay, no fresh ID, no blind retry on absent reply. Unknown retains the single slot. |
| Stop requested or deadline passed | Inspect the exact attempt downstream. Stop is a request, not completion; a missing acknowledgement leaves the slot fenced until terminal evidence. | Do not remove a lease or assume the process is dead from its age. |
| Matching terminal receipt but user acceptance absent | Keep terminal execution separate from review/acceptance; inspect the verified result and current decision. | A successful process does not authorize a Done export. |
| Trello delivery in flight; response missing | Reconcile the original intent against author, card, action/marker and exact result. Proven delivery can be acknowledged; unresolved/conflicting delivery needs reconciliation. | Do not post a second comment, submit a second run, manufacture acceptance, or weaken the marker check. |
| Binding changed, journal invalid/missing, IDs disagree, or restored backup predates known work | Leave admissions off. Compare the archived evidence with the authoritative native/remote records. Preserve both versions and expose the discrepancy. | Do not call `OfflineCoordinator.create` on restart or hand-edit state to release the slot. |

Resume admissions only after proving consistent identities, accounting for all
unresolved attempts and delivery intents, and checking current permissions and
budgets. If the exact outcome cannot be established, leave the scope paused.
Restoring files alone cannot undo a downstream execution or remote Trello write.

## Rehearse locally

From the repository root, using the development virtual environment:

```sh
python -m unittest tests.test_coordinator_offline tests.test_coordinator_recovery tests.test_trello_import tests.test_trello_export
```

On macOS use a canonical temporary directory (for example
`TMPDIR=/private/tmp`). The recovery bridge uses a temporary native fixture
receipt, explicit simulated approval/evidence and a fake Trello client. It
interrupts import, loses the dispatch response after completion, reopens the
journal with a fresh transport, then loses the result-comment response. It checks
both marker present and marker absent: neither branch repeats execution or
comments. This demonstrates the local state transitions, **not** a production
restart, live Trello delivery, process cleanup or a provider spend limit.

## Linux drill with the installed OpenCode binary

Use an installed, trusted OpenCode binary and a Python interpreter with the
repository on its import path. Run from a checkout outside /tmp. Bubblewrap
gives the drill a private network namespace with loopback, a private PID
namespace, a read-only host filesystem and a temporary /tmp for the project,
state, home and shared lock paths. It requires unprivileged user namespaces.

```sh
bwrap --unshare-net --unshare-pid --die-with-parent --ro-bind / / --proc /proc --dev /dev --tmpfs /tmp --setenv PYTHONPATH . --setenv PYTHONDONTWRITEBYTECODE 1 python scripts/native_recovery.py
```

The drill starts a single-step registered project with a local streaming
model response. Once native session evidence is visible, a separate caller
requests an exact stop. Only the test process injects a crash. It exits after
native completion and before coordinator reconciliation, discarding the reply.
A fresh CLI process recovers the original run. Repeating the approved tick must
return the same cancelled run with one terminal attempt, an unchanged queue
and no remaining OpenCode process group. If the owner exits before writing
terminal evidence, the outcome may remain unknown. Do not retry automatically.

### Pentagon observations, 2026-12-25

OpenCode 1.19.6 completed the network-isolated drill on the FP-09 branch.
The recovered cancellation had the original request, run, attempt and
session. Exactly one process was launched. This exercises the actual binary
and local transport. It measures no provider billing.

The separate [FP-11 card](https://trello.com/c/tj6sdItR) received one
progress comment through the connected Trello account. A disposable delivery
journal recorded the intent before the write. The sender discarded its reply.
A fresh process used the card and comment data read back from Trello to match
the expected author, exact text and delivery marker. Two reconciliation passes
returned the same acknowledged action, `6b2e7ae219342cc51b963478`. Only one
matching comment existed. No acceptance or Done transition was synthesized.
This checks the reconciliation logic using connector snapshots. The native
Trello HTTP client and publication of an accepted result still require a
separate end-to-end check.
