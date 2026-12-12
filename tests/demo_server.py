#!/usr/bin/env python3
"""Run the web UI against fake podman/systemctl commands.

Useful for trying the interface without a podman host:

    python tests/demo_server.py                 # system units only
    python tests/demo_server.py --multi         # system + two test accounts
    python tests/demo_server.py --listen 127.0.0.1:8819

The product itself takes no arguments, so this script sets ``TETRAD_*``
environment variables and calls ``main([])``. The fake binaries are copied to a
temporary directory so that the command prefixes contain no surprises.
"""
from __future__ import annotations

import argparse
import os
import shlex
import shutil
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
# The fakes are copied into a temp tree, so tell them where the package lives.
os.environ.setdefault("TETRAD_ROOT", str(HERE.parent))

from tetrad.__main__ import main  # noqa: E402


def main_demo(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Tetrad demo server")
    parser.add_argument("--listen", default="127.0.0.1:8765", metavar="HOST:PORT",
                        help="address to bind (default: 127.0.0.1:8765)")
    parser.add_argument("--multi", action="store_true",
                        help="add two fake accounts to the system scope")
    ns = parser.parse_args(argv)
    py = sys.executable

    work = Path(tempfile.mkdtemp(prefix="tetrad-demo-"))
    shutil.copytree(HERE / "fakebin", work / "fakebin")
    shutil.copytree(HERE / "quadlets", work / "quadlets")

    # Set every key explicitly, including the empty ones: a TETRAD_* variable
    # in the developer's shell must not leak into the demo.
    os.environ.update({
        "TETRAD_SCOPE": "system",
        "TETRAD_QUADLET_DIRS": str(work / "quadlets"),
        "TETRAD_STATE_DIR": str(work / "state"),
        "TETRAD_PODMAN": shlex.join([py, str(work / "fakebin" / "podman.py")]),
        "TETRAD_SYSTEMCTL": shlex.join([py, str(work / "fakebin" / "systemctl.py")]),
        "TETRAD_JOURNALCTL": shlex.join([py, str(work / "fakebin" / "journalctl.py")]),
        "TETRAD_LISTEN": ns.listen,
        "TETRAD_TOKEN": "",
        "TETRAD_ALLOW_ORIGIN": "",
        "TETRAD_QUADLET_BIN": "",
        "TETRAD_INSECURE_REGISTRY": "",
        "TETRAD_CHECK_TTL": "1800",
        "TETRAD_BACKUP_KEEP": "100",
        "TETRAD_ALL_USERS": "0",
        "TETRAD_USERS": "",
        "TETRAD_USER_RUNNER": "runuser -u",
        "TETRAD_READ_ONLY": "0",
    })

    if ns.multi:
        specs = []
        for name in ("alice", "bob"):
            home = work / "users" / name
            target = home / ".config/containers/systemd"
            target.mkdir(parents=True)
            for fixture in (HERE / "users" / name).glob("*.container"):
                shutil.copy(fixture, target / fixture.name)
            specs.append(f"{name}={home}")
        # shlex.join quotes for shlex.split, so a temp path with a space or a
        # backslash round-trips through the product's parser.
        os.environ["TETRAD_USERS"] = ",".join(specs)
        os.environ["TETRAD_USER_RUNNER"] = shlex.join(
            [py, str(work / "fakebin" / "runuser.py")]
        )

    return main([])


if __name__ == "__main__":
    raise SystemExit(main_demo())
