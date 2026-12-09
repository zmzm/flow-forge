"""Async request integration tests: disposable projects and local fake OpenCode only."""

import hashlib
import json
import os
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from unittest import mock

import flowforge_pool_models as models
import flowforge_requests as requests
import flowforge_service as service
import flowforge_storage as storage
import flowforge_sync as sync
from flowforge_execution import Execution
from tests import _bootstrap  # noqa: F401
from tests.support.projects import ROOT, ProjectCase


class ServiceTests(ProjectCase):
    def setUp(self):
        super().setUp()
        self.task()
        self.task("b", "Only selected tasks run")
        sync.sync(self.context)
        row = storage.read_tasks_jsonl(self.context.tasks_file)[0]
        self.data = {
            "workflow": "task-execution",
            "request_id": str(uuid.uuid4()),
            "input": {
                "project": "one",
                "task_id": row["id"],
                "task_sha256": hashlib.sha256(self.task().read_bytes()).hexdigest(),
            },
        }
        self.api = service.ExecutionAPI(self.base / "requests", {"one"})
        self.addCleanup(self.api.close)

    def wait_result(self, run_id):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            value = self.api.get(run_id)
            if value["status"] != "RUNNING":
                # Wait until reaping before testing another submission.
                with self.api.changed:
                    self.api.changed.wait_for(lambda: not self.api.children, timeout=5)
                return value
            time.sleep(0.01)
        self.fail("Worker did not finish")

    def accepted_record(self):
        record = {
            "schema_version": 2,
            "run_id": "execution-" + self.data["request_id"],
            "request_id": self.data["request_id"],
            "workflow": "task-execution",
            **self.data["input"],
            "fresh_session": False,
            "process_status": "accepted",
            "started_at": 1,
            "native_queue": str(self.context.tasks_file),
        }
        task = requests.checked_task(self.context, record)
        record["input_fingerprint"] = requests.input_fingerprint(self.context, task)
        path = self.api.state / (record["run_id"] + ".json")
        storage.atomic_json(path, record)
        return path

    def add_dependency(self):
        import flowforge_pool_migration as migration

        migration.apply_import(self.context, actor="test")
        rows = storage.read_tasks_jsonl(self.context.tasks_file)
        task_ref = models.TaskRef.from_json(rows[0]["platform_task_ref"])
        policy = rows[0]["platform_policy"]["pool"]
        policy["dependencies"] = [
            models.Dependency(
                task_ref,
                models.DependencySelector.exact(1, "0" * 64),
            ).to_json()
        ]
        storage.write_tasks_jsonl(self.context.tasks_file, rows)

    def test_duplicate_receipt_returns_before_preflight(self):
        self.accepted_record()
        with mock.patch.object(
            service,
            "preflight",
            side_effect=AssertionError("duplicate receipt must not preflight"),
        ) as check:
            value = self.api.submit(self.data)
        check.assert_not_called()
        self.assertEqual(value["run_id"], "execution-" + self.data["request_id"])

    def test_dependency_rejects_api_submit_before_claim_and_worker_after_claim(self):
        path = self.accepted_record()
        self.add_dependency()
        blocked = {**self.data, "request_id": str(uuid.uuid4())}
        with mock.patch.object(
            service.subprocess,
            "Popen",
            side_effect=AssertionError("blocked task spawned"),
        ) as spawn:
            with self.assertRaisesRegex(requests.Failure, "EXECUTION_PREFLIGHT_FAILED"):
                self.api.submit(blocked)
        spawn.assert_not_called()
        self.assertTrue(path.is_file())

        with mock.patch.object(
            requests.Execution,
            "run_task",
            side_effect=AssertionError("worker spawned a blocked task"),
        ) as worker:
            code = requests.run_record(path)
        worker.assert_not_called()
        self.assertEqual(code, 1)
        record = json.loads(path.read_text())
        self.assertEqual(record["process_status"], "rejected")
        self.assertEqual(record["error"], "EXECUTION_PREFLIGHT_FAILED")

    def test_exact_task_native_history_and_idempotency_even_after_later_cli_attempt(self):
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: self.api.submit(self.data), range(2)))
        self.assertEqual(results[0]["run_id"], results[1]["run_id"])
        value = self.wait_result(results[0]["run_id"])
        self.assertEqual(value["status"], "DONE")
        self.assertTrue(value["outcome_known"])
        rows = storage.read_tasks_jsonl(self.context.tasks_file)
        self.assertEqual([r["status"] for r in rows], ["done", "todo"])
        self.assertEqual(len(rows[0]["history"]), 1)
        self.assertEqual(rows[0]["history"][0]["request_id"], self.data["request_id"])
        attempt = value["diagnostics"]["attempt_id"]
        # A later CLI attempt must not replace the result of this request.
        (self.workspace / "fail").touch()
        self.invoke("run", "--project", "one", "--task-id", rows[0]["id"], expected=1)
        self.assertEqual(self.api.get(value["run_id"])["status"], "DONE")
        self.assertEqual(self.api.get(value["run_id"])["diagnostics"]["attempt_id"], attempt)
        self.assertEqual(self.api.submit(self.data)["run_id"], value["run_id"])
        self.assertEqual(len(storage.read_tasks_jsonl(self.context.tasks_file)[0]["history"]), 2)
        record = json.loads((self.api.state / (value["run_id"] + ".json")).read_text())
        for forbidden in ("status", "outputs", "steps", "checkpoints", "completed", "failed"):
            self.assertNotIn(forbidden, record)

    def test_same_key_other_payload_and_unselected_project_rejected(self):
        path = self.accepted_record()
        other = {**self.data, "input": {**self.data["input"], "task_sha256": "0" * 64}}
        with self.assertRaisesRegex(requests.Failure, "IDEMPOTENCY_CONFLICT"):
            self.api.submit(other)
        with self.assertRaisesRegex(requests.Failure, "PROJECT_NOT_ALLOWED"):
            self.api.submit({**self.data, "input": {**self.data["input"], "project": "other"}})
        self.assertEqual(json.loads(path.read_text())["process_status"], "accepted")

    def test_changed_approved_source_before_submit_or_worker_never_mutates_queue(self):
        path = self.accepted_record()
        before = self.context.tasks_file.read_bytes()
        self.task(text="Changed after approval")
        with self.assertRaisesRegex(requests.Failure, "TASK_CHANGED_REVIEW_AGAIN"):
            self.api.submit({**self.data, "request_id": str(uuid.uuid4())})
        self.assertEqual(requests.run_record(path), 1)
        self.assertEqual(self.context.tasks_file.read_bytes(), before)
        self.assertEqual(self.api.get(path.stem)["error"], "TASK_CHANGED_REVIEW_AGAIN")

    def test_cli_and_api_share_locks_both_directions(self):
        with Execution.open(self.context):
            run = self.api.submit(self.data)
            result = self.wait_result(run["run_id"])
        self.assertEqual(result["error"], "WORKFLOW_BUSY")
        self.assertEqual(storage.read_tasks_jsonl(self.context.tasks_file)[0]["status"], "todo")
        (self.workspace / "pause").touch()
        run = self.api.submit({**self.data, "request_id": str(uuid.uuid4())})
        deadline = time.monotonic() + 5
        while not (self.workspace / "calls.jsonl").exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertIsNone(Execution.open(self.context))
        value = self.invoke("run", "--project", "one", "--task-id", self.data["input"]["task_id"])
        self.assertTrue(value["busy"])
        self.assertEqual(self.wait_result(run["run_id"])["status"], "DONE")

    def test_restart_unknown_acceptance_and_lost_spawn_response_never_replay(self):
        path = self.accepted_record()
        self.api.close()
        with mock.patch.object(service.subprocess, "Popen") as spawn:
            self.api = service.ExecutionAPI(self.api.state, {"one"})
            self.addCleanup(self.api.close)
            value = self.api.submit(self.data)
            spawn.assert_not_called()
        self.assertEqual(value["process_status"], "unknown")
        self.assertFalse(value["outcome_known"])
        self.assertEqual(json.loads(path.read_text())["process_status"], "unknown")
        other = {**self.data, "request_id": str(uuid.uuid4())}
        with mock.patch.object(service.subprocess, "Popen", side_effect=OSError):
            with self.assertRaisesRegex(requests.Failure, "EXECUTION_START_UNCERTAIN"):
                self.api.submit(other)
        with mock.patch.object(service.subprocess, "Popen") as spawn:
            self.assertEqual(self.api.submit(other)["process_status"], "unknown")
            spawn.assert_not_called()

    def test_worker_claim_is_one_shot_and_workflow_changes_are_fenced(self):
        path = self.accepted_record()
        storage.atomic_json(
            self.root / "workflows" / "changed.json", {"steps": self.workflow("changed")}
        )
        project = self.root / "projects" / "one.json"
        data = json.loads(project.read_text())
        data["workflow"] = "changed"
        storage.atomic_json(project, data)
        self.assertEqual(requests.run_record(path), 1)
        self.assertEqual(self.api.get(path.stem)["error"], "TASK_CHANGED_REVIEW_AGAIN")
        with self.assertRaisesRegex(requests.Failure, "EXECUTION_ALREADY_CLAIMED"):
            requests.run_record(path)

    def test_supervisor_token_not_passed_to_worker(self):
        original = subprocess.Popen
        environments = []

        def capture(*args, **kwargs):
            environments.append(kwargs["env"])
            return original(*args, **kwargs)

        with (
            mock.patch.dict(os.environ, {"FLOWFORGE_EXECUTION_TOKEN": "private-supervisor-token"}),
            mock.patch.object(service.subprocess, "Popen", side_effect=capture),
        ):
            run = self.api.submit(self.data)
        self.wait_result(run["run_id"])
        self.assertNotIn("FLOWFORGE_EXECUTION_TOKEN", environments[0])

    def test_legacy_records_read_unchanged_and_not_recovered_or_spawned(self):
        for status in ("RUNNING", "DONE", "FAILED"):
            run_id = "execution-" + str(uuid.uuid4())
            record = {
                "schema_version": 1,
                "run_id": run_id,
                "workflow": "task-execution",
                "project": "mentory",
                "status": status,
                "outputs": {"fixture": "retained"},
            }
            storage.atomic_json(self.api.state / (run_id + ".json"), record)
            value = self.api.get(run_id)
            self.assertEqual(value["outputs"], record["outputs"])
            if status == "RUNNING":
                self.assertEqual(value["process_status"], "unknown")
            else:
                self.assertEqual(value["status"], status)
            self.assertEqual(json.loads((self.api.state / (run_id + ".json")).read_text()), record)

    def test_abrupt_worker_exit_preserves_uncertainty_not_native_failure(self):
        (self.workspace / "pause").touch()
        run = self.api.submit(self.data)
        deadline = time.monotonic() + 5
        while not (self.workspace / "calls.jsonl").exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        with self.api.lock:
            child = next(iter(self.api.children.values()))
        service.ExecutionAPI._signal_worker(child, 9)
        value = self.wait_result(run["run_id"])
        self.assertEqual(value["process_status"], "interrupted")
        self.assertFalse(value["outcome_known"])
        self.assertEqual(value["task_status"], "running")
        with mock.patch.object(service.subprocess, "Popen") as spawn:
            self.api.submit(self.data)
            spawn.assert_not_called()

    def test_orphan_worker_fences_new_supervisor(self):
        path = self.accepted_record()
        # A separate process holds the inherited singleton descriptor, modeling
        # a worker surviving its supervisor. No engine execution is necessary.
        child = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(10)"],
            pass_fds=(self.api.singleton.fileno(),),
            cwd=ROOT,
        )
        self.addCleanup(child.wait)
        self.addCleanup(child.terminate)
        self.api.close()
        with self.assertRaisesRegex(requests.Failure, "EXECUTION_SERVICE_ALREADY_RUNNING"):
            service.ExecutionAPI(path.parent, {"one"})

    def test_http_auth_validation_and_lost_acceptance_lookup(self):
        server = service.create_server(("127.0.0.1", 0), "test-token", self.api)
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)

        def request(path, data=None, token="test-token"):
            req = urllib.request.Request(
                f"http://127.0.0.1:{server.server_port}" + path,
                data=json.dumps(data).encode() if data is not None else None,
                headers={"Authorization": "Bearer " + token},
            )
            try:
                with urllib.request.urlopen(req) as response:
                    return response.status, json.load(response)
            except urllib.error.HTTPError as error:
                return error.code, json.load(error)

        self.assertEqual(request("/health", token="wrong")[0], 401)
        self.assertEqual(request("/health")[1]["api_version"], 2)
        self.assertEqual(request("/run", {**self.data, "extra": True})[0], 400)
        self.assertEqual(
            request("/run", {"workflow": "task-execution", "input": self.data["input"]})[0], 400
        )
        code, first = request("/run", self.data)
        self.assertEqual(code, 200)
        # A caller that loses this HTTP response can derive the same lookup ID.
        run_id = "execution-" + self.data["request_id"]
        self.assertEqual(request("/run", self.data)[1]["run_id"], run_id)
        self.assertEqual(self.wait_result(first["run_id"])["status"], "DONE")
        self.assertEqual(request("/runs/" + run_id)[1]["status"], "DONE")
        self.assertEqual(len(storage.read_tasks_jsonl(self.context.tasks_file)[0]["history"]), 1)

    def test_restart_reconciles_native_result_without_changing_task_or_replaying(self):
        path = self.accepted_record()
        self.assertEqual(requests.run_record(path), 0)
        record = json.loads(path.read_text())
        record["process_status"] = "running"
        storage.atomic_json(path, record)
        before = self.context.tasks_file.read_bytes()
        self.api.close()
        with mock.patch.object(service.subprocess, "Popen") as spawn:
            self.api = service.ExecutionAPI(self.api.state, {"one"})
            self.addCleanup(self.api.close)
            value = self.api.submit(self.data)
            spawn.assert_not_called()
        self.assertEqual(value["process_status"], "unknown")
        self.assertEqual(value["status"], "DONE")
        self.assertTrue(value["outcome_known"])
        self.assertEqual(self.context.tasks_file.read_bytes(), before)

    def test_retained_result_uses_original_native_queue_after_project_reconfiguration(self):
        run = self.api.submit(self.data)
        self.assertEqual(self.wait_result(run["run_id"])["status"], "DONE")
        project = self.root / "projects" / "one.json"
        data = json.loads(project.read_text())
        data["workspace"] = str(self.base / "new-workspace")
        storage.atomic_json(project, data)
        self.assertEqual(self.api.get(run["run_id"])["status"], "DONE")
