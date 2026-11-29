"""Accounts that the manager can act on.

A "context" is either the system manager (root, /etc/containers/systemd) or one
user's rootless manager (that user's XDG directories, `systemctl --user` and
their own podman storage). One process can serve several contexts; commands for
a user context are wrapped in `runuser -u <name> --` and given that user's HOME
and XDG_RUNTIME_DIR.
"""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from pathlib import Path

from .config import Config, default_quadlet_dirs

log = logging.getLogger("quadlet-manager")


@dataclass
class Context:
    id: str
    label: str
    scope: str
    user: str | None = None
    uid: int | None = None
    gid: int | None = None
    home: Path | None = None
    runtime_dir: Path | None = None
    dirs: list[Path] = field(default_factory=list)
    state_dir: Path = field(default_factory=Path("/var/lib/quadlet-manager"))
    manager_running: bool = True
    run_as: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)

    @property
    def is_system(self) -> bool:
        return self.scope == "system"

    def config(self, base: Config) -> Config:
        return Config(
            scope=self.scope,
            quadlet_dirs=list(self.dirs),
            state_dir=self.state_dir,
            podman=[*self.run_as, *base.podman],
            systemctl=[*self.run_as, *base.systemctl],
            journalctl=[*self.run_as, *base.journalctl],
            quadlet_bin=base.quadlet_bin,
            insecure_registries=set(base.insecure_registries),
            check_ttl=base.check_ttl,
            backup_keep=base.backup_keep,
            write_enabled=base.write_enabled,
            context_id=self.id,
            context_label=self.label,
            context_user=self.user,
            uid=self.uid,
            gid=self.gid,
            home=self.home,
            runtime_dir=self.runtime_dir,
            run_as=list(self.run_as),
            env=dict(self.env),
            manager_running=self.manager_running,
            multi_user=base.multi_user,
            all_users=base.all_users,
            users=list(base.users),
            user_runner=list(base.user_runner),
        )

    def describe(self, config: Config) -> dict:
        return {
            "id": self.id,
            "label": self.label,
            "scope": self.scope,
            "user": self.user,
            "uid": self.uid,
            "home": str(self.home) if self.home else "",
            "runtime_dir": str(self.runtime_dir) if self.runtime_dir else "",
            "dirs": [str(p) for p in self.dirs],
            "writable_dirs": [str(p) for p in config.writable_quadlet_dirs()],
            "manager_running": self.manager_running,
        }


def _passwd_entries() -> list:
    try:
        import pwd
    except ImportError:
        return []
    try:
        return list(pwd.getpwall())
    except OSError:
        return []


def _entry_for(name: str):
    try:
        import pwd
    except ImportError:
        return None
    try:
        return pwd.getpwnam(name)
    except KeyError:
        return None


def _user_from_entry(entry, base: Config) -> Context:
    uid = entry.pw_uid
    home = Path(entry.pw_dir)
    runtime = Path(f"/run/user/{uid}")
    run_as = [*base.user_runner, entry.pw_name, "--"]
    env = {"HOME": str(home), "USER": entry.pw_name, "LOGNAME": entry.pw_name}
    if runtime.exists():
        env["XDG_RUNTIME_DIR"] = str(runtime)
    dirs = [
        home / ".config/containers/systemd",
        runtime / "containers/systemd",
        Path(f"/etc/containers/systemd/users/{uid}"),
        Path("/etc/containers/systemd/users"),
    ]
    return Context(
        id=entry.pw_name,
        label=entry.pw_name,
        scope="user",
        user=entry.pw_name,
        uid=uid,
        gid=entry.pw_gid,
        home=home,
        runtime_dir=runtime if runtime.exists() else None,
        dirs=dirs,
        state_dir=base.state_dir / "users" / entry.pw_name,
        manager_running=(runtime / "bus").exists() if runtime.exists() else False,
        run_as=run_as,
        env=env,
    )


def _user_from_spec(spec: str, base: Config) -> Context | None:
    """Accept `name` or `name=/home/path`."""
    if "=" in spec:
        name, home_text = spec.split("=", 1)
        name = name.strip()
        home = Path(home_text).expanduser()
        entry = _entry_for(name)
        uid = entry.pw_uid if entry else None
        gid = entry.pw_gid if entry else None
    else:
        name = spec.strip()
        entry = _entry_for(name)
        if entry is None:
            raise ValueError(f"user {name!r} not found; use name=/home/path to manage an account missing from passwd")
        return _user_from_entry(entry, base)

    if not name:
        raise ValueError("empty user name")
    runtime = Path(f"/run/user/{uid}") if uid is not None else None
    env = {"HOME": str(home), "USER": name, "LOGNAME": name}
    if runtime is not None and runtime.exists():
        env["XDG_RUNTIME_DIR"] = str(runtime)
    dirs = [home / ".config/containers/systemd"]
    if runtime is not None:
        dirs.append(runtime / "containers/systemd")
    if uid is not None:
        dirs.append(Path(f"/etc/containers/systemd/users/{uid}"))
    dirs.append(Path("/etc/containers/systemd/users"))
    return Context(
        id=name,
        label=name,
        scope="user",
        user=name,
        uid=uid,
        gid=gid,
        home=home,
        runtime_dir=runtime if runtime is not None and runtime.exists() else None,
        dirs=dirs,
        state_dir=base.state_dir / "users" / name,
        manager_running=True if runtime is None else (runtime / "bus").exists(),
        run_as=[*base.user_runner, name, "--"],
        env=env,
    )


def _has_units(ctx: Context) -> bool:
    for directory in ctx.dirs:
        try:
            if directory.is_dir() and any(directory.iterdir()):
                return True
        except OSError:
            continue
    return False


def build_contexts(base: Config) -> list[Context]:
    contexts = [
        Context(
            id="system",
            label="system",
            scope="system",
            dirs=list(base.quadlet_dirs) or default_quadlet_dirs("system"),
            state_dir=base.state_dir,
            manager_running=True,
            run_as=[],
            env={},
        )
    ]
    if not (base.all_users or base.users):
        return contexts

    if hasattr(os, "getuid") and os.getuid() != 0:
        raise RuntimeError("multi-user mode needs root (it reads other accounts' homes and runs commands as them)")

    seen = {"system"}
    candidates: list[Context] = []

    if base.all_users:
        for entry in _passwd_entries():
            if entry.pw_uid < 1000 or entry.pw_uid >= 65534:
                continue
            if entry.pw_name in seen:
                continue
            home = Path(entry.pw_dir)
            try:
                if not home.is_dir():
                    continue
            except OSError:
                continue
            ctx = _user_from_entry(entry, base)
            if _has_units(ctx) or (ctx.runtime_dir and (ctx.runtime_dir / "bus").exists()):
                candidates.append(ctx)
                seen.add(ctx.id)

    for spec in base.users:
        try:
            ctx = _user_from_spec(spec, base)
        except ValueError as exc:
            log.warning("skipping user %s: %s", spec, exc)
            continue
        if ctx is None or ctx.id in seen:
            continue
        if not _has_units(ctx) and "=" not in spec:
            log.info("user %s has no quadlet files yet", ctx.id)
        candidates.append(ctx)
        seen.add(ctx.id)

    candidates.sort(key=lambda c: c.label)
    return contexts + candidates
