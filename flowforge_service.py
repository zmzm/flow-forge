"""Internal asynchronous one-task API, backed by FlowForge's execution lease.

Run with ``python3 -m flowforge_service``. Not a scheduler or a second runner.
"""

from __future__ import annotations

import fcntl
import hmac
import json
import os
import signal
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from flowforge_config import resolve_context
from flowforge_execution import preflight
from flowforge_requests import (
    RUN_ID,
    Failure,
    checked_task,
    input_fingerprint,
    load_record,
    project_record,
    require,
    run_record,
    save_record,
    validate_request,
)
from flowforge_storage import file_transaction

API_VERSION = 2
STATE = Path(os.environ.get("FLOWFORGE_EXECUTION_STATE", "/state"))
SHUTDOWN_GRACE_SECONDS = 15


class ExecutionAPI:
    def __init__(self, state: Path, projects: set[str]) -> None:
        state.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.state, self.projects = state, projects
        self.lock = threading.Lock()
        self.changed = threading.Condition(self.lock)
        self.close_lock = threading.Lock()
        self.closing = False
        self.lifecycle_failed = False
        self.children: dict[str, subprocess.Popen] = {}
        self.singleton = (state / "service.lock").open("a+")
        try:
            fcntl.flock(self.singleton, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.singleton.close()
            raise Failure("EXECUTION_SERVICE_ALREADY_RUNNING", 409) from None
        try:
            for path in state.glob("execution-*.json"):
                with file_transaction(path):
                    record = load_record(path)
                    if record["schema_version"] == 2 and record["process_status"] in {
                        "accepted",
                        "running",
                    }:
                        record.update(process_status="unknown", error="EXECUTION_OUTCOME_UNKNOWN")
                        save_record(path, record)
            self.reaper = threading.Thread(target=self._reap, name="flowforge-reaper")
            self.reaper.start()
        except BaseException:
            self.singleton.close()
            raise

    def _reap(self) -> None:
        while True:
            with self.changed:
                self.changed.wait_for(lambda: self.children or self.closing)
                if not self.children:
                    return
                run_id, child = next(iter(self.children.items()))
            code = child.wait()
            with self.changed:
                try:
                    path = self.state / (run_id + ".json")
                    with file_transaction(path):
                        record = load_record(path)
                        if record["process_status"] in {"accepted", "running"}:
                            record.update(
                                process_status="interrupted",
                                error="EXECUTION_INTERRUPTED_REVIEW_REQUIRED",
                                finished_at=time.time(),
                            )
                        record["process_exit_code"] = code
                        save_record(path, record)
                except Exception:
                    self.lifecycle_failed = True
                    print(
                        "FlowForge process reconciliation failed; review required",
                        file=sys.stderr,
                        flush=True,
                    )
                finally:
                    del self.children[run_id]
                    self.changed.notify_all()

    def submit(self, payload: dict) -> dict:
        data = validate_request(payload, self.projects)
        request_id = payload["request_id"]
        run_id = "execution-" + request_id
        path = self.state / (run_id + ".json")
        with self.changed:
            require(not self.closing and not self.lifecycle_failed, "EXECUTION_SERVICE_FAILED", 503)
            if path.exists():
                record = load_record(path)
                require(
                    record["schema_version"] == 2
                    and all(record.get(k) == v for k, v in data.items()),
                    "IDEMPOTENCY_CONFLICT",
                    409,
                )
                return project_record(record)
            require(not self.children, "WORKFLOW_BUSY", 409)
            context = resolve_context(data["project"])
            task = checked_task(context, data)
            require(
                preflight(context, data["task_id"], comprehensive=False)["ok"],
                "EXECUTION_PREFLIGHT_FAILED",
                409,
            )
            record = {
                "schema_version": 2,
                "run_id": run_id,
                "request_id": request_id,
                "workflow": "task-execution",
                **data,
                "process_status": "accepted",
                "started_at": time.time(),
                "input_fingerprint": input_fingerprint(context, task),
                "native_queue": str(context.tasks_file),
            }
            # Durability before spawn. No startup or HTTP failure can replay this intent.
            save_record(path, record)
            env = dict(os.environ)
            env.pop("FLOWFORGE_EXECUTION_TOKEN", None)
            env["FLOWFORGE_EXECUTION_STATE"] = str(self.state)
            try:
                with (self.state / (run_id + ".log")).open("ab") as log:
                    if os.getuid() == 0:
                        os.fchown(log.fileno(), 1000, 1000)
                    self.children[run_id] = subprocess.Popen(
                        [sys.executable, str(Path(__file__).resolve()), "--worker", run_id],
                        env=env,
                        stdout=log,
                        stderr=log,
                        start_new_session=True,
                        pass_fds=(self.singleton.fileno(),),
                        user=1000 if os.getuid() == 0 else None,
                        group=1000 if os.getuid() == 0 else None,
                        extra_groups=() if os.getuid() == 0 else None,
                    )
                    self.changed.notify_all()
            except Exception:
                record.update(process_status="unknown", error="EXECUTION_START_UNCERTAIN")
                save_record(path, record)
                raise Failure("EXECUTION_START_UNCERTAIN", 503) from None
            # Do not let a projection failure after spawn look like non-acceptance.
            return {
                "success": True,
                "schema_version": 2,
                "run_id": run_id,
                "workflow": "task-execution",
                "project": data["project"],
                "status": "RUNNING",
                "process_status": "accepted",
                "outcome_known": False,
            }

    def get(self, run_id: str) -> dict:
        require(RUN_ID.fullmatch(run_id), "INVALID_RUN_ID")
        path = self.state / (run_id + ".json")
        require(path.is_file(), "RUN_NOT_FOUND", 404)
        return project_record(load_record(path))

    def close(self) -> None:
        with self.close_lock:
            with self.changed:
                self.closing = True
                children = list(self.children.values())
                self.changed.notify_all()
            for child in children:
                if child.poll() is None:
                    self._signal_worker(child, signal.SIGTERM)
                    try:
                        child.wait(timeout=SHUTDOWN_GRACE_SECONDS)
                    except subprocess.TimeoutExpired:
                        self._signal_worker(child, signal.SIGKILL)
                        child.wait()
            self.reaper.join()
            # Inherited FD fences a worker that survives supervisor death.
            self.singleton.close()

    @staticmethod
    def _signal_worker(child: subprocess.Popen, sig: int) -> None:
        try:
            os.killpg(child.pid, sig)
        except ProcessLookupError:
            pass


def create_server(address: tuple[str, int], token: str, api: ExecutionAPI) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            self.dispatch()

        def do_POST(self):
            self.dispatch()

        def dispatch(self):
            try:
                require(
                    hmac.compare_digest(self.headers.get("Authorization", ""), "Bearer " + token),
                    "UNAUTHORIZED",
                    401,
                )
                if self.command == "GET" and self.path == "/health":
                    result = {
                        "success": True,
                        "api_version": API_VERSION,
                        "ready": all(preflight(resolve_context(p))["ok"] for p in api.projects),
                        "supports_fresh_session": True,
                    }
                elif self.command == "GET" and self.path.startswith("/runs/"):
                    result = api.get(self.path.removeprefix("/runs/"))
                else:
                    require(self.command == "POST" and self.path == "/run", "NOT_FOUND", 404)
                    length = int(self.headers.get("Content-Length", "0"))
                    require(0 < length <= 10000)
                    result = api.submit(json.loads(self.rfile.read(length)))
                self.reply(200, result)
            except Failure as error:
                self.reply(error.status, {"success": False, "error": error.code})
            except Exception:
                self.reply(503, {"success": False, "error": "EXECUTION_SERVICE_FAILED"})

        def reply(self, status, value):
            raw = json.dumps(value).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    return ThreadingHTTPServer(address, Handler)


def serve() -> None:
    os.umask(0o077)
    require(os.getuid() == 0, "EXECUTION_ISOLATION_REQUIRED", 503)
    token = os.environ["FLOWFORGE_EXECUTION_TOKEN"]
    require(len(token) >= 32, "INVALID_TOKEN_CONFIG", 503)
    projects = set(os.environ.get("FLOWFORGE_EXECUTION_PROJECTS", "mentory").split(","))
    api = ExecutionAPI(STATE, projects)

    server = None
    try:
        server = create_server(("0.0.0.0", 8084), token, api)
        signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(KeyboardInterrupt()))
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        try:
            api.close()
        finally:
            if server is not None:
                server.server_close()


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--worker":
        require(RUN_ID.fullmatch(sys.argv[2]), "INVALID_RUN_ID")
        # A manually launched worker also never retains the supervisor token.
        os.environ.pop("FLOWFORGE_EXECUTION_TOKEN", None)
        try:
            sys.exit(run_record(STATE / (sys.argv[2] + ".json")))
        except Exception:
            sys.exit(2)
    else:
        serve()
