# FP-06 — Trello Integration Implementation Plan

> **For agentic workers:** Follow the repository's delegation policy and use superpowers:subagent-driven-development or superpowers:executing-plans for implementation. Track work using the checkboxes below.

**Goal** — Import explicitly opted-in Trello cards into a registered FlowForge project and manually export FlowForge statuses and verified results to their original cards.

**Architecture** — A dedicated Trello adapter maps immutable board and list IDs to a registered project. The project queue and native attempt history own execution progress. The adapter persists card revisions, bindings and outbound delivery receipts, and exposes manual operations through the CLI.

**Tech stack** — Python 3.10+, standard library HTTP and JSON, existing FlowForge project and queue APIs, and offline unittest fixtures.

**Accepted specifications** — [FP-01 platform design](../specs/2026-12-06-flowforge-platform-design.md) and [FP-02 platform contracts](../specs/2026-12-06-flowforge-platform-contracts-design.md).

## Readiness and scope

- [START](https://trello.com/c/mtb3bBNA) and [FP-06](https://trello.com/c/QcvHkXzb) require a separate implementation plan and acceptance of scope and verification criteria before implementation.
- [FP-01](https://trello.com/c/z2zPCfiA) and [FP-02](https://trello.com/c/BBe4l49Z) are accepted. [FP-05](https://trello.com/c/8MPtLfmJ) is present in the starting revision `f0c5f81` of `main`. Both its code revision `e638016` and report `a1d1075` are ancestors of that revision.
- The initial interface is manual and project-scoped. Scheduling uses the same operations in a later stage, after manual reconciliation is proven and the schedule and write scope are approved. FP-10 owns the integration screen.
- Approving this plan authorizes the scoped implementation and offline checks. Live writes require an explicitly approved test board, list and card scope. START and FP-06 also constrain deployment, production changes and paid live runs.

## Constraints

- Import requires an affirmative Trello Ready signal. Sync creates no RunRequest and launches no agent. Project routing comes from trusted local mapping. Card text never controls project selection, storage paths, runner, model, execution permissions or outbound URLs.
- Preserve scoped `TaskRef` and `RunRef`, project isolation, canonical queue mutation and native status semantics. A failed or uncertain delivery changes only adapter state.
- Use a separate runtime credential pair with access limited to mapped boards where practical. The ChatGPT Trello connection is used only for planning context. Keep credentials out of CLI arguments, persisted mapping, output, error bodies and request URLs.
- Trello owns title, description, manual intake, priority and tags. FlowForge owns authoritative execution status, attempts, review and acceptance. The adapter owns only explicitly mapped status writes and its own result comments.
- Treat legacy native `done` as execution completion. Publishing a result as accepted requires current evidence for the exact result under FP-02.

## Trello REST contract

- Use the fixed HTTPS origin `api.trello.com` and send the key/token in the documented OAuth authorization header. Disable redirects for authenticated requests. Bound timeouts and response size. Map 401/403 to actionable authorization diagnostics. [Trello authorization](https://developer.atlassian.com/cloud/trello/guides/rest-api/authorization/)
- Page supported card and action collections with stable IDs and `before`; deduplicate by remote ID and abort on a cursor that makes no progress. Confirm action cursor semantics against the endpoint used. Reconcile previously bound cards with direct reads when they disappear from an intake listing. [Paging](https://developer.atlassian.com/cloud/trello/guides/rest-api/api-introduction/#paging)
- Serialize calls per adapter invocation. Bound retries and total delay for GET over transient errors, honoring a valid `Retry-After` on 429 and using bounded backoff otherwise. Preserve ambiguous writes for reconciliation. Atlassian documents limits per key and per token. [Rate limits](https://developer.atlassian.com/cloud/trello/guides/rest-api/rate-limits/)
- Use single-card reads, list-ID updates and card comments. Where a read followed by a write leaves a race with Trello humans, record that limitation and re-read after the write. A subsequent mismatch is a conflict for manual resolution. [Cards API](https://developer.atlassian.com/cloud/trello/rest/api-group-cards/)

## Proposed implementation decisions

- Keep one active board per project in the initial CLI. Configure it explicitly in the trusted operator's FlowForge configuration root under `trello/<project-uuid>.json`. Use `schema_version: 1`, `binding_id`, `project_id`, `workspace_id` (Trello), `board_id`, `ready_list_id` and optional `status_lists` and `publish_results` (default false). Reject a board claimed by two projects. A full list ID is the intake list and its membership is the Ready signal. Optional distinct outbound list IDs map only `running`, `review`, `blocked` and `done`; unmapped states produce no move. The Ready list authorizes intake only. A legitimate outbound move does not withdraw an already imported card. Flag unacknowledged manual moves, archive, and confirmed board transfers. Check binding uniqueness for the full Trello card ID across registered mappings under the registry transaction so a transfer cannot create a second task. Rebinding after a transfer requires an explicit operator decision. FP-06 surfaces the conflict and leaves the original binding in place.
- Use `flowforge trello status`, `trello pull` and `trello push`, all with `--project`. Pull and push preview by default. Apply with `--apply --expected-plan DIGEST`. The digest covers scoped candidates and revisions, including current mapping and expected remote fields. Regenerate and compare the preview before mutation. The initial local binding comes from operator-supplied configuration and is confirmed by the first matching pull apply. Use the existing JSON CLI envelope and return machine-readable per-card outcomes, including `conflict`, `deferred`, `auth_required`, `needs_reconciliation` and `acceptance_unavailable`.
- Use a transient observation of title, description, allowed source links, closed state and list plus latest relevant Trello action ID. Use a typed canonical digest of imported inputs and a separate digest of export-owned fields. A per-card observation generation makes A→B→A distinct and consecutive identical reads a no-op. Status exports and adapter comments are excluded from source-input changes.
- Store integration state under `context.artifacts_dir/platform/v1/integrations/<binding-uuid>/` per FP-02. Use versioned, validated `CardRef`, `SyncBinding`, receipts and `ExportIntent`. `CardRef` contains provider, workspace, board and full card IDs. The short URL is a locator. The queue contains the scoped task reference and a binding pointer, not a second integration ledger. A deterministic local task ID from the full provider/workspace/card identity prevents duplicate rows. A pre-existing unrelated row at that ID is a conflict.
- New rows include the native source snapshot and `platform_task_ref`/policy on the first write. Store generated task Markdown outside the directory-source scan and isolate per-card files. Use the existing FP-05 policy codec and canonical queue transaction. The current policy CAS only edits profile/dependencies. For import, revalidate expected policy revision and atomically update queue source fields and policy hash together. Preserve native status, outputs, checkpoints and local policy. Use the existing source-changed sentinel for material revisions that require an explicit reset.
- Current legacy admission blocks dependencies but does not recognize Trello intake. Add a narrow check at the shared admission entry point that rejects Trello-bound rows pending platform authorization, including explicit CLI, API and TUI execution. Keep them visible in the queue and pool. The legacy scheduler cannot turn a newly imported `todo` into execution; no platform authorization mechanism is added here.
- During a run, record the observed card revision and defer source changes. The queue and in-use task file stay untouched. After the run, apply only a freshly previewed revision. If a local override or direct local edit conflicts, expose both sides and leave the binding unresolved until the input or override is explicitly corrected. Archived, moved or inaccessible cards keep their local rows, results and history. Treat access loss separately from confirmed archive or move.
- Export status through the read-only pool/native projection. A manual push can publish an allowlisted result summary and verified link references only when current exact result, review and acceptance evidence is available. Production acceptance is intentionally unavailable before [FP-08](https://trello.com/c/Z9rLiZF9). Publish the `review` projection as appropriate and surface `acceptance_unavailable` for `done` or result export. Exercise the verified-result path with injected evidence. Treat output paths, full artifacts, logs, credentials and arbitrary remote text as outside the export payload.

## Review focus

- An imported row with no dependencies is still rejected at the legacy admission entry point.
- A source edit during a run followed by an archive or a board move preserves the task and history without duplicate intake.
- A card changed after preview or a local override edited concurrently causes a conflict before automatic overwrite.
- The server creates a comment before the response is lost. Concurrent sync and subsequent retries do not post another comment.
- A changed exact-result fingerprint or unavailable acceptance authority prevents a Done move and a result comment.

### Task 1 — REST client and binding model

**Files** — Create `flowforge_trello_client.py`, `flowforge_trello_state.py` and `tests/test_trello_client.py`.

**Interfaces** — `TrelloClient.cards(board_id: str) -> Iterator[RemoteCard]`, `card(card_id: str) -> RemoteCard`, `actions(card_id: str) -> Iterator[RemoteAction]`, `move(card_id: str, list_id: str) -> None`, `comment(card_id: str, text: str) -> str`. `read_mapping(context: RuntimeContext) -> TrelloMapping` validates IDs, project identity and direction. Keep credential loading injectable for tests. Use `FLOWFORGE_TRELLO_API_KEY` and `FLOWFORGE_TRELLO_API_TOKEN` in the operator process.

- [x] Add fixtures for board and action pagination, duplicate IDs, stuck cursor, missing/denied credentials, a bounded 429 retry, malformed responses, redirects and secret redaction. Include a transport assertion that credentials never reach the URL.
- [x] Run `.venv/bin/python -m unittest tests.test_trello_client` and confirm failures against the missing adapter.
- [x] Implement the client and mapping validator. Use named status/error outcomes and retryable versus ambiguous delivery distinctions. Treat incomplete remote reads as partial, without inferring deletions.
- [x] Run the client tests and confirm they pass with all HTTP and waits simulated.

### Task 2 — Preview, import and conflict handling

**Files** — Create `flowforge_trello.py` and `tests/test_trello_import.py`. Extend `flowforge_trello_state.py` and the shared legacy admission check in `flowforge_storage.py`.

**Interfaces** — `preview_pull(context: RuntimeContext, client: TrelloClient) -> PullPlan` and `apply_pull(context: RuntimeContext, client: TrelloClient, expected_plan: str) -> SyncReport`. A `PullPlan` contains the digest and per-card disposition, scoped reference if known, and expected policy/remote revisions. Reuse `read_valid_identity`, `TaskPolicy` and the queue storage helpers.

- [x] Add fixture tests for opt-in only, identical second pull, missing identity, two projects and one board, board move, ID collision, byte-for-byte preview, stale preview, local override, running versus idle apply, A→B→A, and archive/access loss. Exercise legacy auto selection and explicit admission. Inject a crash after the import intent and another after queue replacement but before receipt.
- [x] Run `.venv/bin/python -m unittest tests.test_trello_import` and confirm the new cases fail before implementation.
- [x] Implement a durable prepared import intent, immutable input snapshot, queue mutation and receipt in that order. Give each immutable source revision its own input directory so new snapshots cannot replace files an earlier attempt used. Do remote reads before native locks. Acquire canonical execution locks without waiting under a sidecar lock, then take the existing registry lock and queue mutation transaction and check identity, scope, revision and row digest. On restart compare intent, snapshot and canonical row to finish the receipt or report conflict. Unknown schema, corrupt records or ambiguous ownership block writes. Preview creates no lockfile, state directory, task file or intent.
- [x] Run the import tests and confirm no code path in preview or apply dispatches an agent.

### Task 3 — Status and result delivery

**Files** — Create `flowforge_trello_export.py` and `tests/test_trello_export.py`. Extend `flowforge_trello_state.py` with durable export intents.

**Interfaces** — `preview_push(context: RuntimeContext, client: TrelloClient, evidence: ExportEvidenceSource) -> PushPlan` and `apply_push(context: RuntimeContext, client: TrelloClient, evidence: ExportEvidenceSource, expected_plan: str) -> SyncReport`. The evidence source projects native state and supplies optional exact accepted result references. Production wiring uses FP-05 and reports accepted results unavailable until FP-08 provides an authority. `PushPlan` contains the digest and explicit per-card operations.

- [x] Add fixture tests for scope isolation, changed remote list, stale evidence, native `done` without acceptance, approved exact-result payload, successful replay, competing push, and a lost move or comment response. Assert the native queue, request store and history are untouched by push. Exercise a crash immediately before send from a persisted in-flight claim.
- [ ] Run `.venv/bin/python -m unittest tests.test_trello_export` and confirm failures before implementation. Skipped as a process step per the implementation instruction to use test-first selectively.
- [x] Build one intent for each independent list move and comment. Key it by operation, scoped binding/target, observation generation and current task/run/result revision as applicable. Persist expected remote digest, desired fields and evidence refs before claiming delivery. Under short record CAS, mark it in-flight before the first write. Release locks for HTTP. Re-read current fields and evidence before external mutation and re-read the remote state afterward. Binding change or stale evidence retires a pending intent. Read back an ambiguous list move; acknowledge it only when the expected desired state can be verified. For a comment, reconcile by a deterministic visible marker and the writer identity or returned action ID. After an ambiguous POST, zero markers stays `needs_reconciliation`, one matching action acknowledges, and multiple matches surface conflict. Never silently repost an unknown comment. Keep the delivery receipt per intent so partial success does not replay a successful operation.
- [x] Run the export tests and confirm all fixtures pass including the committed-but-lost response case.

### Task 4 — Wire CLI and verify the delivery boundary

**Files** — Modify `flowforge_cli.py`, add `tests/test_trello_cli.py` and document the operator workflow in `docs/trello.md`.

- [x] Add CLI tests for project resolution, legacy rejection, config and credential diagnostics, no-write preview, both apply paths, wrong digest, partial outcomes and stable JSON envelopes. Check the same commands remain manual and independent of existing project sync, execution and scheduling.
- [ ] Run `.venv/bin/python -m unittest tests.test_trello_cli` and confirm failures before wiring. Skipped as a process step per the implementation instruction to use test-first selectively.
- [x] Wire CLI to the adapter and document mappings, credential provisioning, manual conflict reconciliation, FP-08 evidence availability and the future schedule using the same operations. Booleans and flags in a card cannot broaden the write map or change the execution authority.
- [x] Run `.venv/bin/python -m unittest tests.test_trello_client tests.test_trello_import tests.test_trello_export tests.test_trello_cli`, `.venv/bin/python scripts/check.py` and `git diff --check`. Record exit codes and counts in the FP-06 report. Have one independent read-only reviewer check the isolated implementation diff under the repository's executor policy, then resolve material findings before acceptance.
- [ ] If live test scope is separately approved, use only the authorized sandbox mapping and dedicated runtime credentials. Record preview, one repeat pull, one repeat push on synthetic test cards, remote conflict, resulting counts and limitations. Otherwise report live delivery as unverified. Keep the planning board and project data outside the test scope.

## Planning baseline

- At `f0c5f81`, `.venv/bin/python scripts/check.py` exited 0. Ruff, formatting, mypy and compilation passed. The existing suite ran 452 tests successfully.
- That baseline covers the repository before FP-06. The implementation and fixture checks above remain open.

## Execution report

- Implemented in the `fp-06-trello` worktree from `f0c5f81`. The client and import module checks initially exited 1 against missing modules. The completed Trello suites exited 0 with 26 tests. Its fixtures include crash recovery, transfer ownership, stale evidence, replay, and concurrent outbound action detection.
- Final `.venv/bin/python scripts/check.py` exited 0 with 478 tests. Ruff lint and format, mypy and compilation passed. Final `git diff --check` exited 0.
- The independent, read-only GLM‑5.3 review took one session. The initial invocation timed out with exit 124. Resuming the same session for its findings exited 0. Review identified two blockers. Move readback now verifies the preceding list action and writer before acknowledgement, and result validation uses the canonical run reference parser for native `platform_run_id` and migrated references. Both paths have regression fixtures.
- A prepared export is retired when the mapping changes. A definitive denial permits a new explicitly approved preview and apply. Missing confirmation for an in-flight write remains reconcilable without automatic replay.
- The live Trello smoke test awaits an explicitly approved test board, list and card scope. Production acceptance is pending FP-08. DeepSeek usage for this implementation and review was zero.
