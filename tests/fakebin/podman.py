#!/usr/bin/env python3
"""Stand-in for podman, used by the test suite and the local demo.

It answers the three calls Quadlet Manager makes and keeps no real state.
Point the app at it with: --podman "python tests/fakebin/podman.py"
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

# Digests below are the real ones for these tags as published at the time of
# writing. nginx and grafana are deliberately recorded with an old local digest
# so the update checker has something to report.
IMAGES = {
    "docker.io/library/nginx:1.27": {
        "Id": "sha256:" + "1" * 64,
        "Digest": "sha256:" + "a" * 64,
        "RepoDigests": ["docker.io/library/nginx@sha256:" + "a" * 64],
        "RepoTags": ["docker.io/library/nginx:1.27"],
        "Architecture": "amd64", "Os": "linux", "Variant": "",
        "Created": "2026-10-02T09:14:11Z", "Size": 192_000_000,
    },
    "docker.io/library/postgres:17": {
        "Id": "sha256:" + "2" * 64,
        "Digest": "sha256:e711be2c7ff64c9eb8883fc87571621be6caa2f943d825a49e5d20ac5b0221d7",
        "RepoDigests": ["docker.io/library/postgres@sha256:e711be2c7ff64c9eb8883fc87571621be6caa2f943d825a49e5d20ac5b0221d7"],
        "RepoTags": ["docker.io/library/postgres:17"],
        "Architecture": "amd64", "Os": "linux", "Variant": "",
        "Created": "2026-11-08T12:00:00Z", "Size": 438_000_000,
    },
    "docker.io/library/redis:7": {
        "Id": "sha256:" + "3" * 64,
        "Digest": "sha256:6b645a37f49b0546582468706b32e71a8b7fbb5ba4583d0f9e27a8004716b738",
        "RepoDigests": ["docker.io/library/redis@sha256:6b645a37f49b0546582468706b32e71a8b7fbb5ba4583d0f9e27a8004716b738"],
        "RepoTags": ["docker.io/library/redis:7"],
        "Architecture": "amd64", "Os": "linux", "Variant": "",
        "Created": "2026-11-10T08:30:00Z", "Size": 117_000_000,
    },
    "docker.io/grafana/grafana:11.2.0": {
        "Id": "sha256:" + "4" * 64,
        "Digest": "sha256:" + "b" * 64,
        "RepoDigests": ["docker.io/grafana/grafana@sha256:" + "b" * 64],
        "RepoTags": ["docker.io/grafana/grafana:11.2.0"],
        "Architecture": "amd64", "Os": "linux", "Variant": "",
        "Created": "2026-09-19T16:45:00Z", "Size": 512_000_000,
    },
    "docker.io/jellyfin/jellyfin:10.10.3": {
        "Id": "sha256:" + "5" * 64,
        "Digest": "sha256:" + "c" * 64,
        "RepoDigests": ["docker.io/jellyfin/jellyfin@sha256:" + "c" * 64],
        "RepoTags": ["docker.io/jellyfin/jellyfin:10.10.3"],
        "Architecture": "amd64", "Os": "linux", "Variant": "",
        "Created": "2026-10-28T19:02:00Z", "Size": 764_000_000,
    },
    "localhost/uptime-kuma:latest": {
        "Id": "sha256:" + "6" * 64,
        "Digest": "sha256:" + "d" * 64,
        "RepoDigests": ["localhost/uptime-kuma@sha256:" + "d" * 64],
        "RepoTags": ["localhost/uptime-kuma:latest"],
        "Architecture": "amd64", "Os": "linux", "Variant": "",
        "Created": "2026-11-20T07:10:00Z", "Size": 210_000_000,
    },
}

CONTAINERS = [
    {
        "Id": "e1" * 32, "Names": ["nginx"], "Image": "docker.io/library/nginx:1.27",
        "State": "running", "Status": "Up 3 days",
        "Ports": [{"host_ip": "0.0.0.0", "host_port": 8080, "container_port": 80, "protocol": "tcp"}],
        "Labels": {"PODMAN_SYSTEMD_UNIT": "nginx.service"},
        "Created": "2026-11-24T10:00:00Z",
    },
    {
        "Id": "e2" * 32, "Names": ["postgres"], "Image": "docker.io/library/postgres:17",
        "State": "running", "Status": "Up 3 days (healthy)",
        "Ports": [{"host_ip": "0.0.0.0", "host_port": 5432, "container_port": 5432, "protocol": "tcp"}],
        "Labels": {"PODMAN_SYSTEMD_UNIT": "postgres.service"},
        "Created": "2026-11-24T10:01:00Z",
    },
    {
        "Id": "e3" * 32, "Names": ["redis"], "Image": "docker.io/library/redis:7",
        "State": "running", "Status": "Up 3 days",
        "Ports": [{"host_ip": "127.0.0.1", "host_port": 6379, "container_port": 6379, "protocol": "tcp"}],
        "Labels": {"PODMAN_SYSTEMD_UNIT": "redis.service"},
        "Created": "2026-11-24T10:02:00Z",
    },
    {
        "Id": "e4" * 32, "Names": ["grafana"], "Image": "docker.io/grafana/grafana:11.2.0",
        "State": "exited", "Status": "Exited (0) 2 days ago", "Ports": [],
        "Labels": {"PODMAN_SYSTEMD_UNIT": "grafana.service"},
        "Created": "2026-11-20T10:00:00Z",
    },
    {
        "Id": "e5" * 32, "Names": ["uptime-kuma"], "Image": "localhost/uptime-kuma:latest",
        "State": "exited", "Status": "Exited (1) 5 hours ago", "Ports": [],
        "Labels": {"PODMAN_SYSTEMD_UNIT": "uptime-kuma.service"},
        "Created": "2026-11-20T10:05:00Z",
    },
    {
        "Id": "e6" * 32, "Names": ["jellyfin"], "Image": "docker.io/jellyfin/jellyfin:10.10.3",
        "State": "running", "Status": "Up 3 days",
        "Ports": [{"host_ip": "0.0.0.0", "host_port": 8096, "container_port": 8096, "protocol": "tcp"}],
        "Labels": {"PODMAN_SYSTEMD_UNIT": "jellyfin.service"},
        "Created": "2026-11-24T10:03:00Z",
    },
    {
        "Id": "e7" * 32, "Names": ["alice-web"], "Image": "docker.io/library/nginx:1.27",
        "State": "running", "Status": "Up 2 days",
        "Ports": [{"host_ip": "0.0.0.0", "host_port": 8081, "container_port": 80, "protocol": "tcp"}],
        "Labels": {"PODMAN_SYSTEMD_UNIT": "alice-web.service"},
        "Created": "2026-11-25T10:00:00Z",
    },
    {
        "Id": "e8" * 32, "Names": ["bob-api"], "Image": "docker.io/library/redis:7",
        "State": "running", "Status": "Up 2 days",
        "Ports": [{"host_ip": "0.0.0.0", "host_port": 6380, "container_port": 6379, "protocol": "tcp"}],
        "Labels": {"PODMAN_SYSTEMD_UNIT": "bob-api.service"},
        "Created": "2026-11-25T10:01:00Z",
    },
    {
        "Id": "e9" * 32, "Names": ["bob-db"], "Image": "docker.io/library/postgres:17",
        "State": "running", "Status": "Up 2 days (healthy)",
        "Ports": [{"host_ip": "0.0.0.0", "host_port": 5433, "container_port": 5432, "protocol": "tcp"}],
        "Labels": {"PODMAN_SYSTEMD_UNIT": "bob-db.service"},
        "Created": "2026-11-25T10:02:00Z",
    },
]


def _state_path() -> Path:
    """Where pulls are remembered, keyed by this fake's directory.

    A demo run copies the fakes into a temp tree, so the file stays out of the
    repo and each run starts clean. The name is a stable hash rather than
    ``hash()``, which is salted per process.
    """
    key = hashlib.sha1(str(Path(__file__).resolve().parent).encode()).hexdigest()[:12]
    return Path(tempfile.gettempdir()) / f"qm-fake-pulled-{key}.json"


def _pulled() -> dict:
    try:
        return json.loads(_state_path().read_text())
    except (OSError, ValueError):
        return {}


def _image_name(ref: str) -> str:
    """docker.io/grafana/grafana:11.2.10 -> docker.io/grafana/grafana"""
    head, sep, tail = ref.rpartition(":")
    if sep and "/" not in tail:
        return head
    return ref


def _remote_digest(ref: str) -> str:
    """Ask the registry for the amd64 digest of ``ref``, or "" when offline.

    Recording a real digest is what makes the demo honest: the checker compares
    the digest it finds locally with the registry's, so a made-up value would
    keep reporting an update after one was applied.
    """
    try:
        # The demo copies this file into a temp tree, so the repo root cannot be
        # derived from __file__ there; demo_server exports it instead.
        root = Path(os.environ.get("QUADLET_MANAGER_ROOT") or Path(__file__).resolve().parents[2])
        if str(root) not in sys.path:
            sys.path.insert(0, str(root))
        from quadlet_manager.registry import RegistryClient, parse_image_ref

        manifest = RegistryClient().manifest(parse_image_ref(ref))
        return manifest.platform_digest("amd64", "linux") or manifest.digest
    except Exception:
        return ""


def _record_pull(ref: str) -> None:
    digest = _remote_digest(ref)
    if not digest:
        return
    pulled = _pulled()
    pulled[ref] = {
        "Id": "sha256:" + hashlib.sha256(ref.encode()).hexdigest(),
        "Digest": digest,
        "RepoDigests": [f"{_image_name(ref)}@{digest}"],
        "RepoTags": [ref],
        "Architecture": "amd64", "Os": "linux", "Variant": "",
        "Created": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "Size": 0,
    }
    try:
        _state_path().write_text(json.dumps(pulled))
    except OSError:
        pass


def main(argv: list[str]) -> int:
    args = argv[1:]
    if not args:
        return 2
    if args[0] == "--version":
        print("podman version 5.2.2")
        return 0
    if args[0] == "ps":
        print(json.dumps(CONTAINERS))
        return 0
    if args[0] == "image" and args[1:2] == ["inspect"]:
        ref = args[-1]
        data = IMAGES.get(ref) or _pulled().get(ref)
        if data is None:
            print(f"Error: {ref}: image not known", file=sys.stderr)
            return 125
        print(json.dumps(data))
        return 0
    if args[0] == "pull":
        ref = args[-1]
        _record_pull(ref)
        print(f"Trying to pull {ref}...")
        print("Writing manifest to image destination")
        return 0
    if args[0] == "auto-update":
        print("Checking for updates...")
        print("nginx.service: image updated")
        return 0
    print(f"fake podman: unsupported command {args}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
