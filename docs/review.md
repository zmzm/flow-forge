# Independent review in the isolated pilot

The trusted operator runs `flowforge review` from the host account that owns
the registered project. The command works on FP-07 isolated results with
sealed bundles. A fresh Python process verifies the full bundle, then compares
selected outputs or the binary Git patch against operator-supplied SHA-256
values. It never runs project commands. This deterministic check covers
byte-exact deliverables. The operator evaluates intent and quality manually.

Prepare a trusted criteria file outside the runner workspace. Compute expected
digests from a known-good reference, independently of executor output. For
example, this generates criteria for an expected execution step output.

```sh
python3 - <<'PY' > criteria.json
import hashlib, json, pathlib
expected = pathlib.Path("expected-execution.md").read_bytes()
print(json.dumps({"schema_version": 1, "artifacts": {
    "output-execution.md": hashlib.sha256(expected).hexdigest()
}}))
PY
```

Use the step names from the workflow. Include `result.patch` to require an
exact change. Keep the criteria available at the same path for validation.
Read the current request ID from `target.request_id` and choose a fresh UUID
for each new review. The examples use shell variables for IDs.

```sh
./flowforge review status --project demo --task-id sample
review_id=$(python3 -c 'import uuid; print(uuid.uuid4())')
./flowforge review start --project demo --task-id sample \
  --request-id "$request_id" --review-id "$review_id" --criteria criteria.json
./flowforge review status --project demo --task-id sample
```

Inspect the checks, findings, run, fingerprint and sealed artifacts. A pass
opens a decision for seven days. Choose one command using the returned
`decision_id`. Reusing an identical request returns its recorded result.

```sh
./flowforge review accept --project demo --task-id sample --decision-id "$decision_id"
./flowforge review return --project demo --task-id sample --decision-id "$decision_id" --reason "Missing coverage"
./flowforge review reject --project demo --task-id sample --decision-id "$decision_id" --reason "Wrong scope"
```

A return or failed comparison makes the review ID a repair request. Launch
it explicitly with `./flowforge review repair --project demo --task-id sample
--review-id "$review_id"`. The isolated fixture receives the parent reference,
fingerprint and feedback. Each repair has its own native attempt and needs
another review. Two started repairs exhaust the allowance for that revision.
The fixture exercises the handoff and produces test artifacts. It cannot
implement arbitrary code corrections.

After an interrupted review, use `review reconcile` with the same project,
task and review ID. An unfinished check becomes inconclusive. Use a new
review ID after an inconclusive outcome or expired decision. The latest
status determines whether acceptance still applies. History lives under
`review-v1` in the operator's FlowForge state directory.

The pilot's Done state is local to `review status`. FP-07 fixture results are
excluded from production pool completion and Trello delivery. Native legacy
workflows keep their technical status. Profile selection belongs to FP-17.
