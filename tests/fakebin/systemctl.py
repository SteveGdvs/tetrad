#!/usr/bin/env python3
"""Stand-in for systemctl. State changes are written to a JSON file so a
restart from the UI is visible on the next status poll."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

STATE_FILE = Path(os.environ.get("TETRAD_FAKE_STATE", Path(__file__).with_name("fake-state.json")))

DEFAULT = {
    "nginx.service": ("active", "running", "success", "1"),
    "postgres.service": ("active", "running", "success", "0"),
    "redis.service": ("active", "running", "success", "0"),
    "grafana.service": ("inactive", "dead", "success", "0"),
    "uptime-kuma.service": ("failed", "failed", "exit-code", "3"),
    "jellyfin.service": ("active", "running", "success", "0"),
    "alpine.service": ("inactive", "dead", "success", "0"),
    "media-pod.service": ("active", "running", "success", "0"),
    "media-network.service": ("active", "active", "success", "0"),
    "media-volume.service": ("active", "active", "success", "0"),
    "postgres-data.service": ("active", "active", "success", "0"),
    "redis-data.service": ("active", "active", "success", "0"),
    "alice-web.service": ("active", "running", "success", "0"),
    "bob-api.service": ("active", "running", "success", "0"),
    "bob-db.service": ("active", "running", "success", "2"),
    "podman-auto-update.timer": ("active", "waiting", "success", "0"),
}

DESCRIPTIONS = {
    "nginx.service": "NGINX reverse proxy",
    "postgres.service": "PostgreSQL",
    "redis.service": "Redis",
    "grafana.service": "Grafana",
    "uptime-kuma.service": "Uptime Kuma",
    "jellyfin.service": "Jellyfin media server",
    "alpine.service": "Alpine scratch",
    "media-pod.service": "Media pod",
    "media-network.service": "media network",
    "media-volume.service": "media volume",
    "postgres-data.service": "postgres data volume",
    "redis-data.service": "redis data volume",
}


def load() -> dict:
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {name: list(values) for name, values in DEFAULT.items()}


def save(data: dict) -> None:
    try:
        STATE_FILE.write_text(json.dumps(data, indent=1), encoding="utf-8")
    except OSError:
        pass


def main(argv: list[str]) -> int:
    args = [a for a in argv[1:] if a != "--user"]
    if not args:
        return 2
    verb = args[0]
    state = load()

    if verb == "daemon-reload":
        print("reloaded")
        return 0

    if verb == "show":
        unit_args = []
        props = []
        i = 1
        while i < len(args):
            if args[i] == "-p":
                props = args[i + 1].split(",")
                i += 2
            else:
                unit_args.append(args[i])
                i += 1
        for unit in unit_args:
            active, sub, result, restarts = state.get(unit, ("inactive", "dead", "success", "0"))
            values = {
                "Id": unit,
                "LoadState": "loaded" if unit in state else "not-found",
                "ActiveState": active,
                "SubState": sub,
                "UnitFileState": "generated" if unit in state else "",
                "Result": result,
                "ExecMainStatus": "1" if result == "exit-code" else "0",
                "NRestarts": restarts,
                "ActiveEnterTimestamp": "Mon 2026-11-24 12:00:00 EET",
                "Description": DESCRIPTIONS.get(unit, ""),
            }
            for prop in props or values:
                print(f"{prop}={values.get(prop, '')}")
            print()
        return 0

    if verb in ("start", "restart", "stop"):
        for unit in args[1:]:
            if unit not in state:
                print(f"Failed to {verb} {unit}: Unit {unit} not found.", file=sys.stderr)
                return 5
            if verb == "stop":
                state[unit] = ["inactive", "dead", "success", "0"]
            else:
                state[unit] = ["active", "running", "success", "0"]
            print(f"{verb}ed {unit}")
        save(state)
        return 0

    print(f"fake systemctl: unsupported {args}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
