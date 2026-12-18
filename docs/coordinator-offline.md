# Coordinator offline core (FP-09)

The public CLI still only previews candidates. A candidate is not permission,
and there is no production dispatcher, startup hook, server endpoint, or
provider configuration for this core. The FP-18 live gate remains in force.

Tests use `OfflineCoordinator.create` to provision a new canonical, private
state directory outside the project workspace. Reopening never initializes or
replaces a missing journal: restore it from a consistent backup or reconcile
with authoritative native evidence before proceeding. The caller supplies a trusted admission reader, an
explicit grant from the caller, a clock, and a synthetic transport. The grant
binds one scoped task, source revision/digest, effective profile, verified
readiness inputs, expiry, time limit and budget (integer currency micro-units;
the offline fixture requires zero provider spend). Admission runs under the
journal lock just before claim and must use fresh scoped evidence, not queue
extras or a preview's status. Limits travel with the plan. A real external
transport enforcing these limits and revalidating its inputs under the native
execution lease is deliberately absent.

The journal is only coordinator intent and ownership, not a second source of
task truth. One atomic write consumes the grant and reserves a run before
submit; every subsequent tick with that grant only looks up the same run.
Even a crash before it is known whether the transport was called blocks a new
launch until exact terminal evidence exists. If the still-active lock owner
knows it never called the transport (for example, expiry during claim
persistence), it can record `not_dispatched`; the grant remains consumed.
Pause prevents new dispatch for
a project. Stop is a recorded request, not proof of process cleanup. Reconcile
requests stop once the deadline is reached; there is no background timer.
If stop delivery is uncertain, reconciliation retries the idempotent stop for
the same request and run. Stop delivery does not free the slot.
Trusted injected calls must be bounded and must not reenter the journal.
Keep consumed receipts intact: they prevent replay after terminal outcome.
Do not use `create` to replace a lost state directory for an existing scope.

Production readiness and accepted-dependency evidence, authenticated grant
issuance, a native budget and cancellation transport, and live acceptance are
separate work. Do not remove legacy admission restrictions to connect this core.
