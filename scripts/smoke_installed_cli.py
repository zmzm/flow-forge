"""Exercise the installed console script from a different cwd, with no source imports."""

import fcntl
import json
import os
import pty
import select
import struct
import subprocess
import sys
import tempfile
import termios
import time
from pathlib import Path


def check_project_menu(launcher: Path, cwd: Path, env: dict) -> None:
    """Drive the installed no-args console command in a real terminal."""
    master, slave = pty.openpty()
    try:
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 140, 0, 0))
        process = subprocess.Popen(
            [str(launcher)],
            cwd=cwd,
            env={**env, "TERM": "xterm-256color"},
            stdin=slave,
            stdout=slave,
            stderr=slave,
        )
        os.close(slave)
        slave = -1
        data = bytearray()
        sent = False
        deadline = time.monotonic() + 15
        try:
            while process.poll() is None and time.monotonic() < deadline:
                if select.select([master], [], [], 0.3)[0]:
                    try:
                        data.extend(os.read(master, 65536))
                    except OSError:
                        break
                if b"Demo-project" in data and not sent:
                    os.write(master, b"q")
                    sent = True
            if not sent or process.wait(timeout=2):
                raise RuntimeError(
                    "Installed no-args FlowForge did not render/exit the project menu"
                )
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()
    finally:
        if slave >= 0:
            os.close(slave)
        os.close(master)


def main():
    launcher = Path(sys.argv[1]).resolve(strict=True)
    with tempfile.TemporaryDirectory() as temp:
        base = Path(temp)
        project = base / "Demo project"
        project.mkdir()
        other = base / "unrelated"
        other.mkdir()
        env = {
            "HOME": str(base),
            "PATH": os.defpath,
            "FLOWFORGE_CONFIG_DIR": str(base / "config"),
            "FLOWFORGE_STATE_DIR": str(base / "state"),
        }

        def invoke(*args, cwd=other):
            result = subprocess.run(
                [str(launcher), *args, "--json"], cwd=cwd, env=env, capture_output=True, text=True
            )
            if result.returncode:
                raise RuntimeError(f"{args} failed: {result.stdout} {result.stderr}")
            return json.loads(result.stdout)

        assert invoke("add", cwd=project)["project"] == "Demo-project"
        assert not list(project.iterdir())
        assert invoke("project", "list")["projects"][0]["id"] == "Demo-project"
        assert invoke("project", "show", "Demo-project")["configuration"]["workspace"] == str(
            project
        )
        workflow = invoke("workflow", "show", "default")
        assert workflow["steps"] and Path(workflow["path"]).is_relative_to(launcher.parents[1])
        check_project_menu(launcher, other, env)
        print("Installed flowforge: registration, cross-directory discovery, bundled workflow OK.")


if __name__ == "__main__":
    main()
