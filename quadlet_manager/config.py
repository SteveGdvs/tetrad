from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

# Quadlet file kinds and the suffix of the systemd unit each one generates.
UNIT_SUFFIX = {
    "container": ".service",
    "kube": ".service",
    "pod": "-pod.service",
    "network": "-network.service",
    "volume": "-volume.service",
    "build": "-build.service",
    "image": "-image.service",
    "socket": "-socket.socket",
}

KINDS = tuple(UNIT_SUFFIX)


def _xdg(name: str, fallback: str) -> Path:
    value = os.environ.get(name)
    return Path(value) if value else Path(fallback).expanduser()


def default_state_dir(scope: str) -> Path:
    if scope == "system":
        return Path("/var/lib/quadlet-manager")
    return _xdg("XDG_STATE_HOME", "~/.local/state") / "quadlet-manager"


def default_quadlet_dirs(scope: str) -> list[Path]:
    """Search path, highest priority first, matching quadlet's own order."""
    if scope == "system":
        return [
            Path("/run/containers/systemd"),
            Path("/etc/containers/systemd"),
            Path("/usr/share/containers/systemd"),
        ]
    uid = getattr(os, "getuid", lambda: 0)()
    return [
        _xdg("XDG_RUNTIME_DIR", f"/run/user/{uid}") / "containers/systemd",
        _xdg("XDG_CONFIG_HOME", "~/.config") / "containers/systemd",
        Path(f"/etc/containers/systemd/users/{uid}"),
        Path("/etc/containers/systemd/users"),
    ]


# Directories that are never edited, even when the process has permission:
# vendor units shipped by packages and transient units in /run.
READ_ONLY_DIRS = ("/usr/share/containers/systemd", "/run/containers/systemd")


@dataclass
class Config:
    scope: str = "system"
    quadlet_dirs: list[Path] = field(default_factory=list)
    state_dir: Path = field(default_factory=lambda: default_state_dir("system"))
    host: str = "127.0.0.1"
    port: int = 8765
    token: str = ""
    allow_origins: list[str] = field(default_factory=list)
    podman: list[str] = field(default_factory=lambda: ["podman"])
    systemctl: list[str] = field(default_factory=lambda: ["systemctl"])
    journalctl: list[str] = field(default_factory=lambda: ["journalctl"])
    quadlet_bin: str = ""
    insecure_registries: set[str] = field(default_factory=set)
    check_ttl: int = 1800
    backup_keep: int = 100
    write_enabled: bool = True

    # Multi-account support. One Config describes one account; the manager
    # builds a Config per account from a base Config.
    context_id: str = "system"
    context_label: str = "system"
    context_user: str | None = None
    uid: int | None = None
    gid: int | None = None
    home: Path | None = None
    runtime_dir: Path | None = None
    run_as: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    manager_running: bool = True
    multi_user: bool = False
    all_users: bool = False
    users: list[str] = field(default_factory=list)
    user_runner: list[str] = field(default_factory=lambda: ["runuser", "-u"])

    def __post_init__(self) -> None:
        self.quadlet_dirs = [Path(p) for p in self.quadlet_dirs]
        self.state_dir = Path(self.state_dir)
        if self.home is not None:
            self.home = Path(self.home)
        if self.runtime_dir is not None:
            self.runtime_dir = Path(self.runtime_dir)

    def run_env(self) -> dict[str, str]:
        env = dict(os.environ)
        env.update(self.env)
        return env

    @property
    def unit_dirs(self) -> list[Path]:
        return [p for p in self.quadlet_dirs if p.is_dir()]

    def systemctl_argv(self) -> list[str]:
        argv = list(self.systemctl)
        if self.scope == "user":
            argv.append("--user")
        return argv

    def journalctl_argv(self) -> list[str]:
        argv = list(self.journalctl)
        if self.scope == "user":
            argv.append("--user")
        return argv

    def writable(self, path: Path) -> bool:
        """A file can be edited when it sits in a configured quadlet directory,
        that directory is not a vendor/runtime location, and the process may
        actually write there."""
        if not self.write_enabled:
            return False
        target = Path(path).resolve()
        inside = False
        for directory in self.quadlet_dirs:
            try:
                target.relative_to(Path(directory).resolve())
            except ValueError:
                continue
            inside = True
            break
        if not inside:
            return False
        for read_only in READ_ONLY_DIRS:
            try:
                target.relative_to(Path(read_only).resolve())
                return False
            except ValueError:
                continue
        probe = target.parent
        while not probe.exists() and probe != probe.parent:
            probe = probe.parent
        return os.access(probe, os.W_OK)

    def writable_quadlet_dirs(self) -> list[Path]:
        return [d for d in self.quadlet_dirs if self.writable(d / "probe.container")]

    @property
    def backup_dir(self) -> Path:
        return self.state_dir / "backups"

    @property
    def cache_file(self) -> Path:
        return self.state_dir / "updates-cache.json"
