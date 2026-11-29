from __future__ import annotations

import json
import logging
import os
import subprocess
from dataclasses import dataclass, field

log = logging.getLogger("quadlet-manager")


@dataclass
class Result:
    argv: list[str]
    rc: int
    out: str
    err: str
    timed_out: bool = False

    @property
    def ok(self) -> bool:
        return self.rc == 0 and not self.timed_out

    @property
    def message(self) -> str:
        text = (self.err or self.out or "").strip()
        return text[-2000:] if text else f"exit code {self.rc}"


class Runner:
    """Runs external commands without a shell. The command prefix is
    configurable so the app can be pointed at a wrapper or a test double.

    `env` is merged over the process environment on every call, which is how a
    user context gets its own HOME and XDG_RUNTIME_DIR."""

    def __init__(self, prefix: list[str] | None = None, env: dict | None = None) -> None:
        self.prefix = list(prefix or [])
        self.env = dict(env or {})

    def run(self, args: list[str], timeout: int = 30, env: dict | None = None,
            cwd: str | None = None) -> Result:
        argv = self.prefix + list(args)
        full_env = dict(os.environ)
        full_env.update(self.env)
        if env:
            full_env.update(env)
        try:
            proc = subprocess.run(
                argv,
                capture_output=True,
                text=True,
                timeout=timeout,
                env=full_env,
                cwd=cwd,
                stdin=subprocess.DEVNULL,
            )
        except FileNotFoundError:
            return Result(argv, 127, "", f"command not found: {argv[0]}")
        except subprocess.TimeoutExpired:
            return Result(argv, 124, "", f"timed out after {timeout}s", timed_out=True)
        except OSError as exc:
            return Result(argv, 126, "", str(exc))
        return Result(argv, proc.returncode, proc.stdout or "", proc.stderr or "")


class Podman:
    def __init__(self, runner: Runner) -> None:
        self.runner = runner
        self._version: str | None = None

    def version(self) -> str:
        if self._version is None:
            res = self.runner.run(["--version"], timeout=10)
            self._version = res.out.strip() if res.ok else ""
        return self._version

    def image_inspect(self, ref: str) -> dict | None:
        res = self.runner.run(
            ["image", "inspect", "--format", "{{json .}}", ref], timeout=20
        )
        if not res.ok:
            return None
        try:
            data = json.loads(res.out)
        except json.JSONDecodeError:
            return None
        if isinstance(data, list):
            data = data[0] if data else None
        return data if isinstance(data, dict) else None

    def ps(self) -> dict[str, dict]:
        """Containers keyed by name, from `podman ps -a --format json`."""
        res = self.runner.run(["ps", "-a", "--format", "json"], timeout=20)
        if not res.ok:
            return {}
        try:
            data = json.loads(res.out)
        except json.JSONDecodeError:
            return {}
        out: dict[str, dict] = {}
        for item in data if isinstance(data, list) else []:
            names = item.get("Names") or []
            if isinstance(names, str):
                names = [names]
            for name in names:
                out[name] = item
        return out

    def pull(self, ref: str) -> Result:
        return self.runner.run(["pull", ref], timeout=600)

    def auto_update_dry_run(self) -> Result:
        return self.runner.run(["auto-update", "--dry-run"], timeout=120)

    def auto_update(self) -> Result:
        return self.runner.run(["auto-update"], timeout=900)


class Systemd:
    PROPS = [
        "Id", "LoadState", "ActiveState", "SubState", "UnitFileState", "Result",
        "ExecMainStatus", "NRestarts", "ActiveEnterTimestamp", "Description",
    ]

    def __init__(self, runner: Runner) -> None:
        self.runner = runner

    def show(self, units: list[str]) -> dict[str, dict]:
        if not units:
            return {}
        out: dict[str, dict] = {}
        # Keep the argument list well under ARG_MAX on hosts with many units.
        for start in range(0, len(units), 40):
            out.update(self._show_chunk(units[start : start + 40]))
        return out

    def _show_chunk(self, units: list[str]) -> dict[str, dict]:
        res = self.runner.run(
            ["show", *units, "-p", ",".join(self.PROPS)], timeout=30
        )
        # systemctl exits non-zero for unknown units but still prints properties.
        out: dict[str, dict] = {}
        block: dict[str, str] = {}
        for line in res.out.splitlines():
            if not line.strip():
                if block.get("Id"):
                    out[block["Id"]] = block
                block = {}
                continue
            if "=" in line:
                key, _, value = line.partition("=")
                block[key] = value
        if block.get("Id"):
            out[block["Id"]] = block
        return out

    def daemon_reload(self) -> Result:
        return self.runner.run(["daemon-reload"], timeout=120)

    def action(self, unit: str, verb: str) -> Result:
        return self.runner.run([verb, unit], timeout=180)

    def journal(self, unit: str, lines: int = 200) -> Result:
        return self.runner.run(
            ["-u", unit, "-n", str(lines), "--no-pager", "-o", "short-iso"], timeout=30
        )

    def timer(self, unit: str = "podman-auto-update.timer") -> dict:
        res = self.runner.run(
            ["show", unit, "-p", "ActiveState,NextElapseUSecRealtime,LastTriggerUSec"],
            timeout=15,
        )
        data: dict[str, str] = {}
        for line in res.out.splitlines():
            if "=" in line:
                key, _, value = line.partition("=")
                data[key] = value
        return data


@dataclass
class ImageInfo:
    ref: str
    found: bool = False
    digest: str = ""
    digests: set[str] = field(default_factory=set)
    arch: str = ""
    os: str = ""
    variant: str = ""
    created: str = ""
    size: int = 0
    error: str = ""

    @property
    def size_text(self) -> str:
        if not self.size:
            return ""
        value = float(self.size)
        for unit in ("B", "kB", "MB", "GB", "TB"):
            if value < 1000 or unit == "TB":
                return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
            value /= 1000
        return ""


def digest_of(value: str) -> str:
    return value.split("@", 1)[1] if "@" in value else ""


def image_info(podman: Podman, ref: str) -> ImageInfo:
    info = ImageInfo(ref=ref)
    data = podman.image_inspect(ref)
    if not data:
        info.error = "image not present locally"
        return info
    info.found = True
    info.digest = (data.get("Digest") or "").strip()
    info.arch = (data.get("Architecture") or "").strip()
    info.os = (data.get("Os") or data.get("OS") or "").strip()
    info.variant = (data.get("Variant") or "").strip()
    info.created = (data.get("Created") or "").strip()
    try:
        info.size = int(data.get("Size") or 0)
    except (TypeError, ValueError):
        info.size = 0
    digests = set()
    if info.digest:
        digests.add(info.digest)
    for repo_digest in data.get("RepoDigests") or []:
        d = digest_of(str(repo_digest))
        if d:
            digests.add(d)
    info.digests = digests
    return info


def container_name(uf) -> str:
    explicit = uf.value("ContainerName", "Container")
    if explicit:
        return explicit
    return f"systemd-{uf.name}"
