#!/usr/bin/env python3
"""Stand-in for journalctl: prints a plausible log for the requested unit."""
from __future__ import annotations

import sys


def main(argv: list[str]) -> int:
    args = argv[1:]
    unit = "unit"
    lines = 20
    i = 0
    while i < len(args):
        if args[i] == "-u" and i + 1 < len(args):
            unit = args[i + 1]
            i += 2
        elif args[i] == "-n" and i + 1 < len(args):
            try:
                lines = int(args[i + 1])
            except ValueError:
                lines = 20
            i += 2
        else:
            i += 1
    out = [
        "2026-11-27T09:00:01+02:00 systemd[1]: Started " + unit + ".",
        "2026-11-27T09:00:02+02:00 podman[" + str(1000 + len(unit)) + "]: container started",
        "2026-11-27T09:00:02+02:00 " + unit + "[1]: listening on 0.0.0.0",
        "2026-11-27T10:12:44+02:00 " + unit + "[1]: GET /healthz 200 0.4ms",
        "2026-11-27T10:13:10+02:00 " + unit + "[1]: GET /api/state 200 3.1ms",
    ]
    print("\n".join(out[:lines]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
