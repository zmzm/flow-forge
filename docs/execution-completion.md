# Execution completion contract

Every newly launched built-in `execution` step must begin `execution.md` with this
single-line HTML comment (at byte zero), then retain its human-readable Markdown:

```markdown
<!-- flowforge-completion: {"schema_version": 1, "attempt_id": "CURRENT_RUNTIME_ATTEMPT_ID", "outcome": "success"} -->
# Execution report

Changed files, verification evidence, follow-ups and limitations...
```

The runtime supplies the exact header and current attempt ID in the Execution
instructions. Copy that ID verbatim. Use `success` only when implementation and
required verification support completion. Use `failed` for incomplete or blocked
work, explaining completed changes, verification results and blockers in the body.
An explicit failure report is preserved and the task fails without an Execution
checkpoint. If reporting is impossible, use the final response; the runtime does
not fabricate a report or roll back workspace changes.

The parser requires exactly the three keys above, rejects duplicate keys, requires
integer schema version `1`, a nonempty string attempt ID, and outcome `success` or
`failed`. JSON whitespace/key order are flexible; the comment delimiter and prefix
are exact. The first line is limited to 4096 characters. A BOM, leading blank line,
invalid JSON, missing fields, unknown outcome, unsupported version, unreadable report
or mismatched ID fails the step with a specific diagnostic. The Markdown body is
for people and is not parsed for completion. This small JSON header uses the
standard library, adds no YAML dependency, and renders invisibly in Markdown.

Completion also requires a zero OpenCode exit code, no terminal provider error,
no timeout and no cancellation. These terminal conditions take precedence over
report metadata errors. Recent bounded tool-failure diagnostics remain attached
to failures; a recovered tool failure alone does not prevent success. Existing
reports are never deleted or rewritten by validation, and timestamps are not used
as freshness evidence. The runtime-generated unique task attempt ID binds the
report to the current invocation. Logs and partial workspace changes survive.

## Agent coordination

The canonical private `execution-plan.md` currently reserves `execution.md` for
success and requests a separate failure record. The runtime now explicitly
replaces only that reporting rule for this invocation: both outcomes belong in
`execution.md`, and only `success` completes the task. No central agent edit is
required. Its frontmatter, configured model, permissions and shared engineering
guidance stay unchanged. Agents used outside FlowForge retain their existing
reporting instructions. Custom step IDs retain their existing artifact semantics;
the contract follows the built-in step ID `execution`, regardless of agent name.

## Compatibility and migration

No queue, event, CLI, TUI, headless, watcher or Hermes envelope changes are needed.
The existing task/checkpoint `attempt_id` is reused. Contract instructions are
appended only at process launch, after stable workflow fingerprint calculation;
no attempt ID or protocol wrapper enters the fingerprint. Concept and Grounded
messages/fingerprints are unchanged. Failed Execution attempts therefore preserve
valid earlier checkpoints and resume through the existing selection/session rules.

Historical reports and completed Execution checkpoints are grandfathered: existing
fingerprint plus input/output hash validation remains authoritative for skipping
work. They are not retroactively certified under version 1. Completed tasks are
not automatically selected or silently rerun. A failed row with all valid historical
checkpoints can still be recognized as already complete, as before. Explicit reruns,
reset tasks and invalid/missing checkpoints launch a new Execution attempt and
require the new header, even if a historical report exists. There is no bulk rewrite
or automatic migration; integrations/fixtures that generate new reports must adopt
the header. A future protocol change must explicitly decide whether to preserve
this grandfathering policy rather than incidentally invalidating all fingerprints.

## Limits

This is an agent attestation, not an independent proof that implementation or tests
are correct. The report body can still contradict its header; only the structured
outcome decides completion. The runtime does not archive prior reports automatically;
an agent writing a new report may replace the old report during authorized work.
Validation itself never alters it. The attempt ID covers the whole pipeline attempt
and is unique per invocation; it is not a new OpenCode session/resume protocol.
Earlier/custom stages continue to use their existing artifact and checkpoint checks.
