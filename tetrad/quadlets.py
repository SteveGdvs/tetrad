from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from .config import KINDS, UNIT_SUFFIX, Config

COMMENT_PREFIXES = ("#", ";")


@dataclass
class Entry:
    section: str | None
    key: str
    value: str
    line: int


@dataclass
class UnitFile:
    path: Path
    kind: str
    name: str
    text: str
    entries: list[Entry] = field(default_factory=list)
    shadowed_by: Path | None = None
    dropins: list[Path] = field(default_factory=list)
    conflict: list[str] = field(default_factory=list)
    error: str | None = None

    @property
    def id(self) -> str:
        return self.path.name

    @property
    def filename(self) -> str:
        return self.path.name

    @property
    def unit(self) -> str:
        return unit_name(self.name, self.kind)

    def values(self, key: str, section: str | None = None) -> list[str]:
        out = []
        for entry in self.entries:
            if entry.key != key:
                continue
            if section is not None and entry.section != section:
                continue
            out.append(entry.value)
        return out

    def value(self, key: str, section: str | None = None, default: str | None = None) -> str | None:
        vals = self.values(key, section)
        return vals[-1] if vals else default

    def has(self, key: str, section: str | None = None) -> bool:
        return bool(self.values(key, section))


def unit_name(name: str, kind: str) -> str:
    return name + UNIT_SUFFIX.get(kind, ".service")


def parse_unit_text(text: str) -> tuple[list[Entry], list[str]]:
    """Parse systemd unit syntax into entries. Returns (entries, problems)."""
    entries: list[Entry] = []
    problems: list[str] = []
    section: str | None = None
    pending = ""
    start_line = 0

    for lineno, raw in enumerate(text.splitlines(), 1):
        line = raw
        if pending:
            line = pending + line.lstrip()
            pending = ""
        else:
            start_line = lineno

        stripped = line.strip()
        if not stripped or stripped.startswith(COMMENT_PREFIXES):
            continue

        if stripped.startswith("[") and stripped.endswith("]"):
            section = stripped[1:-1].strip()
            continue

        if line.rstrip().endswith("\\"):
            pending = line.rstrip()[:-1].rstrip() + " "
            continue

        if "=" not in line:
            problems.append(f"line {start_line}: expected Key=Value, got {stripped!r}")
            continue

        key, _, value = line.partition("=")
        entries.append(
            Entry(section=section, key=key.strip(), value=value.strip(), line=start_line)
        )

    if pending:
        problems.append(f"line {start_line}: line continuation at end of file")
    return entries, problems


def load(path: Path, kind: str | None = None) -> UnitFile:
    kind = kind or path.suffix.lstrip(".")
    name = path.name[: -(len(kind) + 1)]
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        return UnitFile(path=path, kind=kind, name=name, text="", error=str(exc))
    except UnicodeDecodeError:
        return UnitFile(path=path, kind=kind, name=name, text="", error="file is not valid UTF-8")
    entries, problems = parse_unit_text(text)
    uf = UnitFile(path=path, kind=kind, name=name, text=text, entries=entries)
    if problems:
        uf.error = "; ".join(problems)
    return uf


def _walk_quadlets(directory: Path, scope: str, uid: int | None):
    """Yield (path, kind) for quadlet files under a search directory.

    Quadlet recurses into subdirectories, but skips drop-in directories (*.d).
    The per-user tree is filtered the same way the generator does it: a system
    generator ignores /etc/containers/systemd/users entirely, and a user
    generator reads only that user's uid directory plus the shared files beside
    the numeric directories.
    """
    kinds = {f".{kind}": kind for kind in KINDS}
    stack = [directory]
    visited: set[Path] = set()
    while stack:
        current = stack.pop()
        try:
            real = current.resolve()
        except (OSError, RuntimeError):
            continue
        if real in visited:
            continue
        visited.add(real)
        try:
            rel = current.relative_to(directory)
        except ValueError:
            continue
        parts = rel.parts
        if directory.name == "users":
            if scope != "user":
                continue
            if parts and parts[0].isdigit() and (uid is None or parts[0] != str(uid)):
                continue
        elif parts and parts[0] == "users":
            if scope != "user":
                continue
            if len(parts) >= 2 and parts[1].isdigit() and (uid is None or parts[1] != str(uid)):
                continue
        try:
            entries = sorted(os.scandir(current), key=lambda e: e.name)
        except OSError:
            continue
        children = []
        for entry in entries:
            if entry.name.endswith(".d"):
                continue
            try:
                if entry.is_dir(follow_symlinks=True):
                    children.append(Path(entry.path))
                    continue
            except OSError:
                continue
            kind = kinds.get(Path(entry.name).suffix)
            if kind is None:
                continue
            path = Path(entry.path)
            try:
                if path.is_file():
                    yield path, kind
            except OSError:
                continue
        stack.extend(reversed(children))


def discover(config: Config) -> list[UnitFile]:
    """Collect quadlet files from the configured search path.

    Each search directory is walked recursively. A unit already provided by a
    higher-priority directory is skipped; two files in the same directory that
    generate the same unit are kept and flagged as a conflict.
    """
    seen: set[str] = set()
    result: list[UnitFile] = []
    uid = config.uid if config.uid is not None else getattr(os, "getuid", lambda: None)()

    for directory in config.quadlet_dirs:
        if not directory.is_dir():
            continue
        found: list[UnitFile] = []
        for path, kind in _walk_quadlets(directory, config.scope, uid):
            uf = load(path, kind)
            if uf.unit in seen:
                # A higher-priority directory already provides this unit.
                continue
            dropin_dir = path.with_name(f"{path.name}.d")
            if dropin_dir.is_dir():
                uf.dropins = sorted(p for p in dropin_dir.glob("*.conf") if p.is_file())
            found.append(uf)
        result.extend(found)
        seen.update(uf.unit for uf in found)

    # Different file types can share a stem (media.pod, media.network), which is
    # fine. Two files that generate the same systemd unit are not.
    by_unit: dict[str, list[UnitFile]] = {}
    for uf in result:
        by_unit.setdefault(uf.unit, []).append(uf)
    for group in by_unit.values():
        if len(group) > 1:
            for uf in group:
                uf.conflict = [other.path.name for other in group if other is not uf]

    return sorted(result, key=lambda u: (u.kind, u.name.lower()))


# --- lint ------------------------------------------------------------------

KNOWN_KEYS: dict[str, set[str]] = {
    "container": {
        "Image", "ContainerName", "AutoUpdate", "PublishPort", "Volume", "Network", "Pod",
        "Environment", "EnvironmentFile", "Exec", "Entrypoint", "Command", "WorkingDir",
        "User", "Group", "GroupAdd", "HostName", "AddHost", "DNS", "DNSSearch", "DNSServers",
        "CapAdd", "CapDrop", "Device", "SecurityLabelDisable", "SecurityLabelFileType",
        "SecurityLabelLevel", "SecurityLabelType", "ReadOnly", "ReadOnlyTmpfs", "Tmpfs",
        "NoNewPrivileges", "Pid", "IPC", "UTS", "UserNS", "RemapUsers", "RemapUid",
        "RemapGid", "RemapUidSize", "RemapUidStart", "RemapGidStart", "SubUidMap",
        "SubGidMap", "Mount", "LogDriver", "LogOpt", "NetworkAlias", "HealthCmd",
        "HealthInterval", "HealthOnFailure", "HealthRetries", "HealthStartPeriod",
        "HealthStartupCmd", "HealthStartupInterval", "HealthStartupRetries",
        "HealthStartupSuccess", "HealthStartupTimeout", "HealthTimeout", "Notify", "Pull",
        "Rootfs", "ShmSize", "Sysctl", "Timezone", "Ulimit", "Secret", "RunInit",
        "StopTimeout", "StartWithPod", "PodmanArgs", "GlobalArgs", "Label", "Annotation",
        "Mask", "Unmask", "ExitCodePropagation", "PidsLimit", "HttpProxy", "HostUsers",
        "RequiresMountsFor", "ContainersConfModule", "ServiceName",
    },
    "kube": {
        "Yaml", "ConfigMap", "UserNS", "RemapUsers", "RemapUid", "RemapGid", "RemapUidSize",
        "RemapUidStart", "RemapGidStart", "SubUidMap", "SubGidMap", "PublishPort",
        "SetWorkingDirectory", "ExitCodePropagation", "PodmanArgs", "GlobalArgs",
        "LogDriver", "ContainersConfModule",
    },
    "network": {
        "NetworkName", "Driver", "Subnet", "Gateway", "IPRange", "IPv6", "Internal",
        "DisableDNS", "Options", "Label", "PodmanArgs", "GlobalArgs", "ContainersConfModule",
    },
    "volume": {
        "VolumeName", "Driver", "Device", "Type", "Options", "Copy", "Group", "User",
        "Image", "Label", "PodmanArgs", "GlobalArgs", "ContainersConfModule",
    },
    "pod": {
        "PodName", "Network", "PublishPort", "Volume", "PodmanArgs", "GlobalArgs",
        "ContainersConfModule", "UserNS", "RemapUsers", "RemapUid", "RemapGid",
        "RemapUidSize", "RemapUidStart", "RemapGidStart", "SubUidMap", "SubGidMap",
        "ExitCodePropagation", "ShmSize", "ServiceName", "Label",
    },
    "build": {
        "ImageTag", "File", "SetWorkingDirectory", "ForceRM", "Group", "User",
        "WorkingDir", "Label", "Annotation", "PodmanArgs", "GlobalArgs",
        "ContainersConfModule", "Network", "Volume", "Secret", "TLSVerify", "ServiceName",
    },
    "image": {
        "Image", "ImageTag", "AuthFile", "CertDir", "Creds", "DecryptionKey", "Retry",
        "RetryDelay", "TLSVerify", "AllTags", "Arch", "OS", "Variant", "PodmanArgs",
        "GlobalArgs", "ServiceName",
    },
    "socket": {
        "ListenStream", "Service", "SocketMode", "DirectoryMode", "SocketUser",
        "SocketGroup", "RemoveOnStop", "Symlinks", "Entrypoint", "ExecStart",
    },
}

SECTION_KIND = {
    "container": "Container",
    "kube": "Kube",
    "network": "Network",
    "volume": "Volume",
    "pod": "Pod",
    "build": "Build",
    "image": "Image",
    "socket": "Socket",
}

COMMON_SECTIONS = {"Unit", "Service", "Install"}

# Keys that may legitimately appear more than once.
LIST_KEYS = {
    "PublishPort", "Volume", "Network", "Environment", "EnvironmentFile", "Exec",
    "Entrypoint", "Command", "AddHost", "DNS", "DNSSearch", "DNSServers", "CapAdd",
    "CapDrop", "Device", "Tmpfs", "Mount", "NetworkAlias", "Secret", "Label",
    "Annotation", "GroupAdd", "Sysctl", "Ulimit", "Mask", "Unmask", "SubUidMap",
    "SubGidMap", "Options", "ListenStream", "Symlinks", "ImageTag", "PodmanArgs",
    "GlobalArgs",
}

REQUIRED: dict[str, tuple[str, ...]] = {
    "container": ("Image",),
    "kube": ("Yaml",),
    "build": ("File",),
    "image": ("Image",),
}


def lint(uf_text: str, kind: str) -> list[tuple[str, str]]:
    """Return a list of (severity, message). Severity is 'error' or 'warning'."""
    entries, problems = parse_unit_text(uf_text)
    issues: list[tuple[str, str]] = [("error", p) for p in problems]
    section_name = SECTION_KIND.get(kind)

    if not uf_text.strip():
        return [("error", "file is empty")]

    if section_name and not any(e.section == section_name for e in entries):
        issues.append(("error", f"missing [{section_name}] section"))

    known_sections = COMMON_SECTIONS | ({section_name} if section_name else set())
    for entry in entries:
        if entry.section is None:
            issues.append(("error", f"line {entry.line}: setting outside a section"))
            continue
        if entry.section not in known_sections:
            issues.append(("warning", f"line {entry.line}: unknown section [{entry.section}]"))
            continue
        keys = KNOWN_KEYS.get(kind, set())
        if entry.section == section_name and keys and entry.key not in keys:
            issues.append(("warning", f"line {entry.line}: unknown key {entry.key}="))

    for key in REQUIRED.get(kind, ()):
        if not any(e.key == key and e.section == section_name for e in entries):
            issues.append(("error", f"missing required {key}="))

    if kind == "container":
        auto = [e.value for e in entries if e.key == "AutoUpdate"]
        for value in auto:
            if value.strip().lower() not in ("registry", "none", ""):
                issues.append(("warning", f"AutoUpdate={value} is not a known value (registry)"))

    counts: dict[tuple[str | None, str], int] = {}
    for entry in entries:
        counts[(entry.section, entry.key)] = counts.get((entry.section, entry.key), 0) + 1
    for (section, key), count in counts.items():
        if count > 1 and key not in LIST_KEYS:
            issues.append(("warning", f"{key}= is set {count} times; the last one wins"))

    return issues


# --- editing helpers -------------------------------------------------------


def set_key(text: str, section: str, key: str, value: str | None) -> str:
    """Set (or remove, when value is None) a key inside a section."""
    lines = text.splitlines()
    in_section = False
    section_end = None
    key_line = None

    for i, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            if in_section and section_end is None:
                section_end = i
            in_section = stripped[1:-1].strip() == section
            if in_section:
                section_end = None
            continue
        if in_section and "=" in line and not stripped.startswith(COMMENT_PREFIXES):
            k = line.split("=", 1)[0].strip()
            if k == key:
                key_line = i

    if key_line is not None:
        if value is None:
            del lines[key_line]
        else:
            lines[key_line] = f"{key}={value}"
        return "\n".join(lines) + ("\n" if text.endswith("\n") else "")

    if value is None:
        return text

    if section_end is None:
        # Section absent: append it.
        block = [f"[{section}]", f"{key}={value}", ""]
        body = "\n".join(lines).rstrip("\n")
        return body + "\n\n" + "\n".join(block) if body else "\n".join(block)

    insert_at = section_end
    while insert_at > 0 and not lines[insert_at - 1].strip():
        insert_at -= 1
    lines.insert(insert_at, f"{key}={value}")
    return "\n".join(lines) + ("\n" if text.endswith("\n") else "")


def backup(config: Config, path: Path) -> Path | None:
    if not path.is_file():
        return None
    from datetime import datetime

    now = datetime.now()
    stamp = now.strftime("%Y%m%d-%H%M%S-") + f"{now.microsecond // 1000:03d}"
    target_dir = config.backup_dir / stamp
    counter = 2
    while target_dir.exists():
        target_dir = config.backup_dir / f"{stamp}-{counter}"
        counter += 1
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / path.name
    shutil.copy2(path, target)
    _prune_backups(config)
    return target


def _prune_backups(config: Config) -> None:
    # TETRAD_BACKUP_KEEP sets the number of sets kept; the newest one always
    # survives, because it holds the copy that was just written.
    keep = max(1, config.backup_keep)
    dirs = sorted((p for p in config.backup_dir.glob("*") if p.is_dir()), key=lambda p: p.name)
    for old in dirs[: max(0, len(dirs) - keep)]:
        shutil.rmtree(old, ignore_errors=True)


def backups_for(config: Config, name: str) -> list[dict]:
    out = []
    for directory in sorted(config.backup_dir.glob("*"), reverse=True):
        path = directory / name
        if path.is_file():
            out.append({"stamp": directory.name, "path": str(path)})
    return out


# --- templates -------------------------------------------------------------

TEMPLATES: dict[str, str] = {
    "container-nginx": """[Unit]
Description={name}

[Container]
Image=docker.io/library/nginx:1.27
ContainerName={name}
AutoUpdate=registry
PublishPort=8080:80
# Volume={name}-data:/usr/share/nginx/html:Z

[Service]
Restart=always

[Install]
WantedBy=default.target
""",
    "container-blank": """[Unit]
Description={name}

[Container]
Image=

[Service]
Restart=always

[Install]
WantedBy=default.target
""",
    "volume": """[Unit]
Description={name} volume

[Volume]
VolumeName={name}

[Install]
WantedBy=default.target
""",
    "network": """[Unit]
Description={name} network

[Network]
NetworkName={name}

[Install]
WantedBy=default.target
""",
    "kube": """[Unit]
Description={name}

[Kube]
Yaml={name}.yaml
# PublishPort=8080:80

[Service]
Restart=always

[Install]
WantedBy=default.target
""",
    "container-postgres": """[Unit]
Description=PostgreSQL

[Container]
Image=docker.io/library/postgres:17
ContainerName=postgres
AutoUpdate=registry
PublishPort=5432:5432
Volume=postgres-data:/var/lib/postgresql/data:Z
Environment=POSTGRES_PASSWORD=change-me
Environment=POSTGRES_DB=app
HealthCmd=pg_isready -U postgres
HealthInterval=10s
HealthRetries=5

[Service]
Restart=always

[Install]
WantedBy=default.target
""",
    "container-redis": """[Unit]
Description=Redis

[Container]
Image=docker.io/library/redis:7
ContainerName=redis
AutoUpdate=registry
PublishPort=6379:6379
Volume=redis-data:/data:Z
Exec=redis-server --appendonly yes

[Service]
Restart=always

[Install]
WantedBy=default.target
""",
    # Every kind the New unit form offers needs a body of its own: the empty
    # value is filled in by whoever creates the unit, the way the blank
    # container's Image= is.
    "pod": """[Unit]
Description={name} pod

[Pod]
PodName={name}-pod

[Install]
WantedBy=default.target
""",
    "build": """[Unit]
Description={name} build

[Build]
File=

[Install]
WantedBy=default.target
""",
    "image": """[Unit]
Description={name} image

[Image]
Image=

[Install]
WantedBy=default.target
""",
    "socket": """[Unit]
Description={name} socket

[Socket]
ListenStream=

[Install]
WantedBy=sockets.target
""",
}


def _volume_unit(volume: str) -> str:
    """A named volume unit, in the shape the units on this machine use."""
    return "\n".join([
        "[Unit]",
        f"Description=Volume for {volume}",
        "",
        "[Volume]",
        f"VolumeName={volume}",
        "",
    ])


def pod_bundle(name: str, members: list[dict], publish: list[str] | None = None,
               volumes: list[str] | None = None) -> dict[str, str]:
    """The files a new pod needs, keyed by the file name each one becomes.

    A pod and its members have to sit in one directory: a container names its
    pod with ``Pod=<name>.pod``, and quadlet looks that file up beside it. The
    members are wanted by the pod, so starting the pod starts the containers
    and stopping it stops them together.

    A member's ``volumes`` are the lines that go into ``Volume=``. A line that
    names a quadlet volume (``data.volume:/x``) also puts that file in the
    container's ``Requires=``, so the volume is created before the container
    tries to mount it.
    """
    files: dict[str, str] = {}
    for volume in volumes or []:
        if volume:
            files[f"{volume}.volume"] = _volume_unit(volume)

    lines = ["[Unit]", f"Description=Pod for {name}"]
    wanted = [f"{m['name']}.container" for m in members]
    if wanted:
        lines.append(f"Requires={' '.join(wanted)}")
    lines += ["", "[Pod]", f"PodName={name}-pod"]
    lines += [f"PublishPort={port}" for port in (publish or []) if port]
    lines += ["", "[Install]", "WantedBy=default.target", ""]
    files[f"{name}.pod"] = "\n".join(lines)

    for member in members:
        mounts = [line for line in (member.get("volumes") or []) if line]
        required = sorted({mount.split(":", 1)[0] for mount in mounts
                           if mount.split(":", 1)[0].endswith(".volume")})
        unit = ["[Unit]", f"Description={member['name']}"]
        if required:
            unit.append(f"Requires={' '.join(required)}")
        unit += ["", "[Container]",
                 f"Pod={name}.pod",
                 f"ContainerName={member['name']}",
                 f"Image={member['image']}"]
        unit += [f"Volume={line}" for line in mounts]
        unit += ["", "[Install]", f"WantedBy={name}.pod", ""]
        files[f"{member['name']}.container"] = "\n".join(unit)
    return files


def template(kind: str, name: str) -> str:
    key = kind if kind in TEMPLATES else f"{kind}-blank"
    body = TEMPLATES.get(key) or TEMPLATES["container-blank"]
    return body.format(name=name)


# --- generator validation --------------------------------------------------


QUADLET_REF_KEYS = ("Pod", "Network", "Image", "Build", "Volume")
REFERENCE_SUFFIXES = (".pod", ".network", ".volume", ".image", ".build")


def _refs_in(text: str) -> list[str]:
    """File names a unit body points at, such as ``authentik.pod``."""
    names: list[str] = []
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line or line.startswith(("#", ";")) or "=" not in line:
            continue
        key, _, value = line.partition("=")
        if key.strip() not in QUADLET_REF_KEYS:
            continue
        value = value.strip().strip('"')
        # A volume is `name.volume:/container/path`; a network can carry
        # `:alias=` options. The file name is the part before the first colon.
        candidate = value.split(":", 1)[0].strip()
        if not candidate or "/" in candidate:
            continue
        if candidate.endswith(REFERENCE_SUFFIXES):
            names.append(candidate)
    return names


def _referenced_units(config: Config, text: str) -> list[Path]:
    """Quadlet files this unit names, so the generator can resolve them.

    The generator is run against a temporary directory that holds only the
    edited file. A container that joins a pod, or mounts a quadlet volume,
    names a file that is not in that directory, and the generator rejects the
    unit over a dependency that does exist on the host. Copying the referenced
    files in makes the isolated run match the real directory.
    """
    found: list[Path] = []
    seen: set[str] = set()
    pending = [text]
    while pending:
        for name in _refs_in(pending.pop()):
            if name in seen:
                continue
            seen.add(name)
            for directory in config.quadlet_dirs:
                path = Path(directory) / name
                if not path.is_file():
                    # Quadlet's own search is recursive, so a pod file can sit
                    # in a subdirectory of the quadlet root.
                    nested = sorted(Path(directory).rglob(name)) if Path(directory).is_dir() else []
                    path = nested[0] if nested else path
                if not path.is_file():
                    continue
                found.append(path)
                try:
                    pending.append(path.read_text(encoding="utf-8", errors="replace"))
                except OSError:
                    pass
                break
    return found


GENERATOR_NOISE = ("loading source unit file", "processing encountered some errors")


def generator_errors(output: str) -> dict[str, str]:
    """Complaints from a quadlet generator run, keyed by file name.

    The generator logs a ``Loading source unit file`` line for every file it
    reads, even when everything converts, so those lines say nothing about a
    failure. What matters is ``converting "<file>": <why>``; anything else that
    is not a generated-unit dump is kept under the empty key.
    """
    problems: dict[str, str] = {}
    scraps: list[str] = []
    for raw in (output or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        if any(noise in line.lower() for noise in GENERATOR_NOISE):
            continue
        # Drop the systemd log prefix: "quadlet-generator[123]: ".
        line = re.sub(r"^[A-Za-z0-9_.-]+\[\d+\]:\s*", "", line)
        match = re.match(r'converting "([^"]+)":\s*(.*)$', line)
        if match:
            problems[match.group(1)] = match.group(2).strip() or "rejected"
            continue
        if line.startswith("---") and line.endswith("---"):
            continue  # the generated unit that follows a success
        if any(word in line.lower() for word in
               ("error", "invalid", "unsupported", "failed", "cannot", "not found", "unknown")):
            scraps.append(line)
    if scraps and "" not in problems:
        problems[""] = scraps[-1]
    return problems


def find_quadlet_bin(config: Config) -> str | None:
    if config.quadlet_bin:
        return config.quadlet_bin if Path(config.quadlet_bin).exists() else shutil.which(config.quadlet_bin)
    for candidate in (
        "/usr/libexec/podman/quadlet",
        "/usr/lib/podman/quadlet",
        "/usr/lib64/podman/quadlet",
    ):
        if Path(candidate).exists():
            return candidate
    return shutil.which("quadlet")


def validate_with_generator(config: Config, text: str, filename: str) -> dict | None:
    """Run the real quadlet generator against a temp dir.

    Returns {"ok": bool, "output": str} or None when the generator cannot be
    used in isolation (missing binary, or it ignored our directory).
    """
    binary = find_quadlet_bin(config)
    if not binary:
        return None

    with tempfile.TemporaryDirectory(prefix="tetrad-") as tmp:
        path = Path(tmp) / filename
        path.write_text(text, encoding="utf-8")
        if config.run_as:
            # The generator runs as the account, so it must be able to read the
            # temporary directory and the candidate file.
            os.chmod(tmp, 0o755)
            os.chmod(path, 0o644)
        # A pod member or a quadlet volume is validated next to the files it
        # names, otherwise the generator rejects it over a missing dependency.
        for extra in _referenced_units(config, text):
            if extra.name == filename:
                continue
            shutil.copy2(extra, Path(tmp) / extra.name)
            if config.run_as:
                os.chmod(Path(tmp) / extra.name, 0o644)
        env = config.run_env()
        env["QUADLET_UNIT_DIRS"] = tmp
        argv = [*config.run_as, binary, "-dryrun"]
        if config.scope == "user":
            argv.append("-user")
        try:
            proc = subprocess.run(
                argv, capture_output=True, text=True, timeout=20, env=env, cwd=tmp
            )
        except (OSError, subprocess.SubprocessError) as exc:
            return None
        output = (proc.stdout or "") + (proc.stderr or "")
        # The temp directory is noise in a message shown next to the editor.
        output = output.replace(tmp + os.sep, "").replace(tmp + "/", "")
        if proc.returncode == 0 and not output.strip():
            # Generator did not see our file; unusable in this environment.
            return None
        return {"ok": proc.returncode == 0, "output": output.strip()}
