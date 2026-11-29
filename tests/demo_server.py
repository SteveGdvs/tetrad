#!/usr/bin/env python3
"""Run the web UI against fake podman/systemctl commands.

Useful for trying the interface without a podman host:

    python tests/demo_server.py                 # system units only
    python tests/demo_server.py --multi         # system + two test accounts

The fake binaries are copied to a temporary directory so that the command
prefixes contain no spaces.
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
# The fakes are copied into a temp tree, so tell them where the package lives.
os.environ.setdefault("QUADLET_MANAGER_ROOT", str(HERE.parent))

from quadlet_manager.__main__ import main  # noqa: E402


def main_demo() -> int:
    multi = "--multi" in sys.argv[1:]
    args = [a for a in sys.argv[1:] if a != "--multi"]

    work = Path(tempfile.mkdtemp(prefix="qm-demo-"))
    shutil.copytree(HERE / "fakebin", work / "fakebin")
    shutil.copytree(HERE / "quadlets", work / "quadlets")
    py = sys.executable
    argv = [
        "serve",
        "--system",
        "--quadlet-dir", str(work / "quadlets"),
        "--state-dir", str(work / "state"),
        "--podman", f"{py} {work / 'fakebin' / 'podman.py'}",
        "--systemctl", f"{py} {work / 'fakebin' / 'systemctl.py'}",
        "--journalctl", f"{py} {work / 'fakebin' / 'journalctl.py'}",
        *args,
    ]

    if multi:
        for name in ("alice", "bob"):
            home = work / "users" / name
            target = home / ".config/containers/systemd"
            target.mkdir(parents=True)
            for fixture in (HERE / "users" / name).glob("*.container"):
                shutil.copy(fixture, target / fixture.name)
            argv += ["--users", f"{name}={home}"]
        argv += ["--user-runner", f"{py} {work / 'fakebin' / 'runuser.py'}"]

    return main(argv)


if __name__ == "__main__":
    raise SystemExit(main_demo())
