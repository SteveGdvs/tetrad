#!/usr/bin/env python3
"""Stand-in for `runuser -u <name> --`: drops the account argument and runs the
rest of the command. Environment variables are inherited from the caller, the
same way runuser passes the environment the manager sets."""
from __future__ import annotations

import os
import sys


def main(argv: list[str]) -> int:
    args = argv[1:]
    if "--" in args:
        command = args[args.index("--") + 1:]
    else:
        command = args[1:]
    if not command:
        print("fake runuser: no command", file=sys.stderr)
        return 2
    os.execvp(command[0], command)
    return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
