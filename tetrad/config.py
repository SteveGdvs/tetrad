from __future__ import annotations

import os
import shlex
from collections.abc import Mapping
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

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8765

TRUE_WORDS = ("1", "true", "yes", "on")
FALSE_WORDS = ("0", "false", "no", "off", "")


class ConfigError(ValueError):
    """A TETRAD_* value is invalid."""


def _environ(environ: Mapping[str, str] | None) -> Mapping[str, str]:
    return os.environ if environ is None else environ


def _uid() -> int:
    """The process owner's uid, or 1 (an ordinary account) where os.getuid
    does not exist, so ``auto`` still means "user" on a development box."""
    return getattr(os, "getuid", lambda: 1)()


def _expand(path: str) -> Path:
    """Expand a leading ``~``, and keep the value as written when there is no
    home directory to expand it to (a service started without HOME)."""
    candidate = Path(path)
    try:
        return candidate.expanduser()
    except RuntimeError:
        return candidate


def _xdg(name: str, fallback: str, environ: Mapping[str, str] | None = None) -> Path:
    value = _environ(environ).get(name)
    return Path(value) if value else _expand(fallback)


def default_state_dir(scope: str, environ: Mapping[str, str] | None = None) -> Path:
    if scope == "system":
        return Path("/var/lib/tetrad")
    return _xdg("XDG_STATE_HOME", "~/.local/state", environ) / "tetrad"


def default_quadlet_dirs(scope: str, environ: Mapping[str, str] | None = None) -> list[Path]:
    """Search path, highest priority first, matching quadlet's own order."""
    if scope == "system":
        return [
            Path("/run/containers/systemd"),
            Path("/etc/containers/systemd"),
            Path("/usr/share/containers/systemd"),
        ]
    uid = _uid()
    return [
        _xdg("XDG_RUNTIME_DIR", f"/run/user/{uid}", environ) / "containers/systemd",
        _xdg("XDG_CONFIG_HOME", "~/.config", environ) / "containers/systemd",
        Path(f"/etc/containers/systemd/users/{uid}"),
        Path("/etc/containers/systemd/users"),
    ]


def _env_bool(environ: Mapping[str, str], name: str, default: bool = False) -> bool:
    """1/true/yes/on and 0/false/no/off, as people write them in a unit file."""
    if name not in environ:
        return default
    raw = (environ.get(name) or "").strip().lower()
    if raw in TRUE_WORDS:
        return True
    if raw in FALSE_WORDS:
        return False
    raise ConfigError(f"{name} must be 1 or 0, not {environ.get(name)!r}")


def _env_int(environ: Mapping[str, str], name: str, default: int, minimum: int = 0) -> int:
    """A decimal count. An empty value keeps the default."""
    if name not in environ:
        return default
    raw = (environ.get(name) or "").strip()
    if not raw:
        return default
    if not (raw.isascii() and raw.isdecimal()):
        raise ConfigError(f"{name} must be a whole number, not {raw!r}")
    value = int(raw)
    if value < minimum:
        raise ConfigError(f"{name} must be {minimum} or more, not {value}")
    return value


def _env_list(environ: Mapping[str, str], name: str) -> list[str]:
    raw = environ.get(name) or ""
    return [part.strip() for part in raw.split(",") if part.strip()]


def _env_paths(environ: Mapping[str, str], name: str) -> list[Path]:
    """A search path. Split on os.pathsep, never on commas, because a colon is
    what PATH-like values use and a Windows drive letter already contains one."""
    raw = environ.get(name) or ""
    return [_expand(part.strip()) for part in raw.split(os.pathsep) if part.strip()]


def _env_cmd(environ: Mapping[str, str], name: str, default: list[str]) -> list[str]:
    """A command prefix, so a quoted path with spaces survives."""
    raw = (environ.get(name) or "").strip()
    if not raw:
        return list(default)
    try:
        return shlex.split(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} is not a valid command line: {exc}")


def _parse_listen(value: str) -> tuple[str, int]:
    """``host:port``, ``:port``, ``port`` (loopback) or ``[v6]:port``.

    A value with more than one colon and no brackets is refused rather than
    guessed at: there is no way to tell which colon separates the port.
    """
    value = (value or "").strip()
    if not value:
        return DEFAULT_HOST, DEFAULT_PORT

    if value.startswith("["):
        end = value.find("]")
        if end < 0:
            raise ConfigError(f"TETRAD_LISTEN is missing the closing bracket: {value!r}")
        host = value[1:end].strip()
        rest = value[end + 1:]
        if not rest.startswith(":"):
            raise ConfigError(f"TETRAD_LISTEN needs a port after the bracket: {value!r}")
        port_text = rest[1:]
    elif value.count(":") == 0:
        host, port_text = DEFAULT_HOST, value
    elif value.count(":") == 1:
        host, port_text = value.split(":")
        host = host.strip() or DEFAULT_HOST
    else:
        raise ConfigError(
            f"TETRAD_LISTEN: put an IPv6 address in brackets, as in [::1]:{DEFAULT_PORT}"
        )

    if not host:
        raise ConfigError(f"TETRAD_LISTEN has no host: {value!r}")
    port_text = port_text.strip()
    if not port_text:
        raise ConfigError(f"TETRAD_LISTEN needs a port, as in {DEFAULT_HOST}:{DEFAULT_PORT}")
    if not (port_text.isascii() and port_text.isdecimal()):
        raise ConfigError(f"TETRAD_LISTEN port must be a number, not {port_text!r}")
    port = int(port_text)
    if not 1 <= port <= 65535:
        raise ConfigError(f"TETRAD_LISTEN port must be between 1 and 65535, not {port}")
    return host, port


# Directories that are never edited, even when the process has permission:
# vendor units shipped by packages and transient units in /run.
READ_ONLY_DIRS = ("/usr/share/containers/systemd", "/run/containers/systemd")


@dataclass
class Config:
    scope: str = "system"
    quadlet_dirs: list[Path] = field(default_factory=list)
    state_dir: Path = field(default_factory=lambda: default_state_dir("system"))
    host: str = DEFAULT_HOST
    port: int = DEFAULT_PORT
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

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> "Config":
        """Build the configuration from the TETRAD_* environment variables.

        ``environ`` defaults to ``os.environ``; pass a mapping to parse a fixed
        set of values (the tests do, so a developer's shell cannot leak in).
        """
        env = _environ(environ)

        scope = (env.get("TETRAD_SCOPE") or "").strip().lower() or "auto"
        if scope not in ("system", "user", "auto"):
            raise ConfigError(f"TETRAD_SCOPE must be system, user or auto, not {scope!r}")
        if scope == "auto":
            scope = "system" if _uid() == 0 else "user"

        dirs = _env_paths(env, "TETRAD_QUADLET_DIRS") or default_quadlet_dirs(scope, env)
        state = (env.get("TETRAD_STATE_DIR") or "").strip()
        state_dir = _expand(state) if state else default_state_dir(scope, env)
        host, port = _parse_listen(env.get("TETRAD_LISTEN") or "")
        users = _env_list(env, "TETRAD_USERS")
        all_users = _env_bool(env, "TETRAD_ALL_USERS", False)
        read_only = _env_bool(env, "TETRAD_READ_ONLY", False)

        return cls(
            scope=scope,
            quadlet_dirs=dirs,
            state_dir=state_dir,
            host=host,
            port=port,
            token=(env.get("TETRAD_TOKEN") or "").strip(),
            allow_origins=_env_list(env, "TETRAD_ALLOW_ORIGIN"),
            podman=_env_cmd(env, "TETRAD_PODMAN", ["podman"]),
            systemctl=_env_cmd(env, "TETRAD_SYSTEMCTL", ["systemctl"]),
            journalctl=_env_cmd(env, "TETRAD_JOURNALCTL", ["journalctl"]),
            quadlet_bin=(env.get("TETRAD_QUADLET_BIN") or "").strip(),
            insecure_registries=set(_env_list(env, "TETRAD_INSECURE_REGISTRY")),
            check_ttl=_env_int(env, "TETRAD_CHECK_TTL", 1800),
            backup_keep=_env_int(env, "TETRAD_BACKUP_KEEP", 100),
            write_enabled=not read_only,
            multi_user=bool(users or all_users),
            all_users=all_users,
            users=users,
            user_runner=_env_cmd(env, "TETRAD_USER_RUNNER", ["runuser", "-u"]),
        )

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
        """The systemctl command for this scope.

        A user's units live in that account's own manager, so every call needs
        ``--user``; without it systemctl answers for the system manager and
        reports every rootless unit as not found.
        """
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

    def transient(self, path: Path) -> bool:
        """True for a directory that does not survive a reboot.

        The system's /run and an account's own runtime directory are both
        written to without error and both empty after a restart, so a unit put
        there works until the machine goes down and then is simply gone.
        """
        target = Path(path).resolve()
        roots = [Path("/run")]
        if self.runtime_dir:
            roots.append(Path(self.runtime_dir))
        for root in roots:
            try:
                target.relative_to(root.resolve())
                return True
            except (OSError, ValueError):
                continue
        return False

    def persistent_quadlet_dirs(self) -> list[Path]:
        """Writable quadlet directories that still hold files tomorrow."""
        return [d for d in self.writable_quadlet_dirs() if not self.transient(d)]

    @property
    def backup_dir(self) -> Path:
        return self.state_dir / "backups"

    @property
    def cache_file(self) -> Path:
        return self.state_dir / "updates-cache.json"
