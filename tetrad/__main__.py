"""``python3 -m tetrad`` starts the web server.

There is no command-line interface. Everything the server needs comes from
``TETRAD_*`` environment variables, so the systemd unit and ``/etc/tetrad.env``
are the only configuration surfaces.
"""
from __future__ import annotations

import sys

from .config import Config, ConfigError


def main(argv: list[str] | None = None) -> int:
    # A Windows console or a redirected pipe can be picky about the encoding of
    # the banner; replace what it cannot print instead of failing to start.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass

    argv = sys.argv[1:] if argv is None else argv
    if argv:
        print(
            "Tetrad takes no arguments. Configure it with TETRAD_* environment "
            "variables and run python3 -m tetrad.",
            file=sys.stderr,
        )
        return 2

    try:
        config = Config.from_env()
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    loopback = config.host in ("127.0.0.1", "::1", "localhost")
    if not loopback and not config.token:
        print("Refusing to listen on a non-loopback address without TETRAD_TOKEN.",
              file=sys.stderr)
        print("Set TETRAD_TOKEN, or bind to 127.0.0.1 and use an SSH tunnel.",
              file=sys.stderr)
        return 2

    from .server import App

    try:
        App(config).serve()
    except RuntimeError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
