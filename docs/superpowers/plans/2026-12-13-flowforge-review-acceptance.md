# FP-08 independent review and manual acceptance

Base 3e28260 includes FP-07 (isolated execution and sealed results), FP-05
(claims), and FP-06 (export). Use the accepted FP-02 contracts, sections
2 and 4, for scoped identity, transitions and expiry. FP-17 profile selection
is separate. Apply the gate to the isolated pilot including repairs.

1. Verify the current scoped implementation against native history, full
   bundle, revision and criteria. Add a versioned auxiliary operation under
   the existing execution and pilot locks. Persist a keyed claim before
   dispatch. Reconcile interrupted attempts without replay.
2. Launch a distinct reviewer session against frozen criteria and artifacts.
   Record independent checks and structured findings bound to exact hashes.
   Treat executor prose as untrusted. Inconclusive or failed review blocks Done.
3. Persist a seven-day decision request after a pass. Require an explicit
   operator decision on that request. Bind acceptance to the reviewed result.
   Record return/reject reasons. Dispatch repairs explicitly with parent and
   findings, at most two started per revision including failures and unknowns.
   Every new result requires review again.
4. Expose pending actions and evidence through CLI and read-only projections.
   Use the same verified acceptance for Trello export. Preserve legacy
   execution and API 2. Document the offline operator path and limitations.
5. Test successful and blocked transitions, stale/tampered evidence, isolation,
   replay, interruption, concurrent claims, expiry, repair limits and export.
   Run targeted tests, scripts/check.py and git diff --check. Obtain one
   independent read-only review and record actual results. Use offline
   fixtures only. No live providers, remote writes, merge or deployment.

## Execution report

The local pilot now provides `flowforge review` with a separate deterministic
review process, durable scoped review claims, explicit decisions and linked
native isolated repair attempts. See [operator commands](../../review.md).
The pilot stores reviewer records under the operator's state directory and
keeps native implementation and repair history in the queue.

The integration boundary in step 4 was narrowed after checking FP-07.
The pool excludes fixture attempts and Trello needs trusted HTTPS links to
real review and decision evidence. Pilot acceptance is visible via the CLI
only. Production export, agent-driven semantic review, arbitrary repairs and
FP-17 profiles remain outside this offline delivery. No live providers tested.

The GLM-5.3 implementation session timed out with a draft. The primary agent
completed the implementation. A separate read-only GLM-5.3 reviewer found
that a second UUID could bypass a pending decision or requested changes.
The fix blocks that transition and covers both paths with regression tests.

- Baseline `.venv/bin/python scripts/check.py` exited 0 with 486 tests.
- `.venv/bin/python -m unittest tests.test_review` exited 0 with six tests.
- Final `.venv/bin/python scripts/check.py` exited 0 with 492 tests in 83.801s.
  Ruff, formatting, mypy and compilation passed.
- `.venv/bin/mypy flowforge_review.py flowforge_cli.py flowforge_isolated.py`
  and `git diff --check` exited 0.
