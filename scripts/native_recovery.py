"""Opt-in real OpenCode interruption drill with a loopback-only model configuration."""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from tests import _bootstrap as _bootstrap

# isort: split

from flowforge_storage import atomic_json, read_tasks_jsonl
from tests.support.projects import ROOT, ProjectCase


def check(condition: object, message: str) -> None:
    if not condition:
        raise RuntimeError(message)


class Probe(ProjectCase):
    def runTest(self) -> None:
        check(
            {name for _, name in socket.if_nameindex()} == {"lo"},
            "Use the network-isolated Bubblewrap command from docs/coordinator-recovery.md",
        )
        executable = shutil.which("opencode")
        check(executable, "OpenCode is required for this opt-in drill")
        hit, finish = threading.Event(), threading.Event()

        class LocalModel(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                pass

            def do_POST(self) -> None:
                self.rfile.read(int(self.headers["Content-Length"]))
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                event = {
                    "id": "chatcmpl-probe",
                    "object": "chat.completion.chunk",
                    "created": 1,
                    "model": "probe",
                    "choices": [
                        {
                            "index": 0,
                            "delta": {"role": "assistant", "content": "started"},
                            "finish_reason": None,
                        }
                    ],
                }
                self.wfile.write(b"data: " + json.dumps(event).encode() + b"\n\n")
                self.wfile.flush()
                hit.set()
                finish.wait(45)

        server = ThreadingHTTPServer(("127.0.0.1", 0), LocalModel)
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        self.addCleanup(finish.set)
        home = self.base / "home"
        home.mkdir()
        # Isolate both the pilot reservation and the subprocess from user configuration.
        self.enter_isolated_home(home)
        cfg = home / ".config/opencode/opencode.json"
        atomic_json(
            cfg,
            {
                "enabled_providers": ["fixture"],
                "provider": {
                    "fixture": {
                        "npm": "@ai-sdk/openai-compatible",
                        "name": "fixture",
                        "options": {
                            "apiKey": "offline",
                            "baseURL": f"http://127.0.0.1:{server.server_port}/v1",
                        },
                        "models": {"probe": {"name": "probe"}},
                    }
                },
                "model": "fixture/probe",
                "small_model": "fixture/probe",
                "autoupdate": False,
            },
        )
        atomic_json(
            self.root / "workflows/default.json",
            {
                "steps": [
                    {
                        "id": "concept",
                        "label": "Probe",
                        "agent": "concept-plan",
                        "model": "fixture/probe",
                    }
                ]
            },
        )
        counter = self.base / "pids"
        # Forward the exact native command with a fresh environment. Never inherit provider credentials.
        env = {
            "HOME": str(home),
            "PATH": os.environ["PATH"],
            "OPENCODE_DISABLE_MODELS_FETCH": "1",
            "OPENCODE_DISABLE_AUTOUPDATE": "1",
            "OPENCODE_DISABLE_DEFAULT_PLUGINS": "1",
            "HTTPS_PROXY": "http://127.0.0.1:1",
            "HTTP_PROXY": "http://127.0.0.1:1",
            "NO_PROXY": "127.0.0.1,localhost",
        }
        self.binary.write_text(
            "#!/usr/bin/env python3\nimport sys,os\n"
            f"env={env!r}\n"
            "env['OPENCODE_CONFIG_DIR']=os.environ['OPENCODE_CONFIG_DIR']\n"
            f"with open({str(counter)!r},'a') as f: print(os.getpid(),file=f)\n"
            f"os.execve({executable!r},[{executable!r}, *sys.argv[1:]],env)\n"
        )
        self.task()
        for args in [
            ["init", "-q"],
            [
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@example.invalid",
                "commit",
                "-qm",
                "base",
                "--allow-empty",
            ],
        ]:
            subprocess.run(["git", *args], cwd=self.workspace, check=True)
        self.invoke("sync", "--project", "one")
        self.invoke("pool", "import", "--project", "one", "--apply", "--actor", "probe")
        self.invoke("coordinator", "init")

        def row() -> dict:
            return read_tasks_jsonl(self.context.tasks_file)[0]

        grant = self.invoke(
            "coordinator",
            "prepare",
            "--project",
            "one",
            "--task-id",
            row()["id"],
            "--expires-at",
            str(int(time.time() + 120)),
            "--max-seconds",
            "30",
        )
        proposal = self.base / "proposal.json"
        atomic_json(proposal, grant)
        cli = [sys.executable, str(ROOT / "flowforge"), "coordinator"]
        tick = [
            *cli,
            "tick",
            "--project",
            "one",
            "--from-file",
            str(proposal),
            "--approve",
            grant["approval_sha256"],
            "--allow-unknown-cost",
            "--json",
        ]
        request = grant["grant"]["request"]
        lookup = ["--project", "one", "--request-id", request]
        # Kill only the fixture owner after the terminal native write and before receipt
        # reconciliation. Production code has no fault-injection flag.
        crash = (
            "import os,sys,runpy; "
            "from flowforge_coordinator_offline import OfflineCoordinator; "
            "OfflineCoordinator.reconcile = lambda *_: os._exit(75); "
            "sys.argv=sys.argv[1:]; runpy.run_path(sys.argv[0],run_name='__main__')"
        )
        with subprocess.Popen(
            [tick[0], "-c", crash, *tick[1:]], stdout=subprocess.DEVNULL
        ) as owner:
            try:
                check(hit.wait(15), "No loopback stream")
                limit = time.monotonic() + 5
                while not row().get("session_id") and time.monotonic() < limit:
                    time.sleep(0.05)
                current = row()
                check(
                    current["status"] == "running" and current.get("session_id"),
                    "No native session",
                )
                receipt = self.invoke("coordinator", "status", *lookup)["receipt"]
                run = receipt["run"]
                self.invoke("coordinator", "stop", *lookup, "--run-id", run["run_id"])
                check(owner.wait(timeout=20) == 75, "Owner did not reach the crash point")
            finally:
                finish.set()
        before = self.context.tasks_file.read_bytes()
        pending = self.invoke("coordinator", "status", *lookup)["receipt"]
        check(pending["state"] in ("running", "unknown", "pending"), "Already terminal")
        for command, code in [([*cli, "reconcile", *lookup, "--json"], 0), (tick, 1)]:
            response = subprocess.run(command, capture_output=True, text=True, timeout=15)
            check(response.returncode == code, "Unexpected recovery exit code")
            seen = json.loads(response.stdout)["receipt"]
            check(
                seen["run"] == run and seen["state"] == "cancelled",
                "Wrong recovery identity or outcome",
            )
        final = row()
        check(
            final["session_id"] == current["session_id"]
            and final["attempt_id"] == current["attempt_id"],
            "Native attempt changed",
        )
        check(
            len(final["history"]) == 1 and final["history"][0]["request_id"] == request,
            "Unexpected history",
        )
        entry = final["history"][0]
        check(
            final["status"] == "failed"
            and entry["platform_run_id"] == run["run_id"]
            and entry["attempt_id"] == current["attempt_id"]
            and entry["phase"] == "terminal"
            and entry["outcome"] == "cancelled",
            "Inconsistent native terminal history",
        )
        check(before == self.context.tasks_file.read_bytes(), "Queue changed on replay")
        pids = counter.read_text().splitlines()
        check(
            len(pids) == 1 and not Path("/proc", pids[0]).exists(), "Duplicate or unreaped process"
        )
        with self.assertRaises(ProcessLookupError):
            os.killpg(int(pids[0]), 0)
        print(
            json.dumps(
                {
                    "run": run,
                    "request": request,
                    "attempt": current["attempt_id"],
                    "session": current["session_id"],
                    "state": "cancelled",
                    "processes": len(pids),
                }
            )
        )

    def enter_isolated_home(self, home: Path) -> None:
        patch = mock.patch.dict(
            os.environ,
            {
                "HOME": str(home),
                "XDG_CONFIG_HOME": str(home / ".config"),
                "PATH": os.environ["PATH"],
                "FLOWFORGE_CONFIG_DIR": str(self.root),
                "FLOWFORGE_STATE_DIR": str(self.state),
                "TELEGRAM_ENABLED": "false",
                "PYTHONPATH": str(ROOT),
            },
            clear=True,
        )
        patch.start()
        self.addCleanup(patch.stop)


if __name__ == "__main__":
    if not sys.platform.startswith("linux"):
        raise SystemExit("Linux /proc is required for process verification")
    import unittest

    unittest.main()
