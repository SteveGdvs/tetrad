from __future__ import annotations

import functools
import json
import logging
import os
import re
import shutil
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import quadlets
from .config import Config, UNIT_SUFFIX
from .registry import (
    RegistryClient,
    RegistryError,
    TagUpdates,
    auth_file_candidates,
    classify_tags,
    load_auth_file,
    parse_image_ref,
    version_key,
    with_tag,
)
from .system import Podman, Runner, Systemd, image_info

log = logging.getLogger("tetrad")

NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
CACHE_VERSION = 1


def now_iso() -> str:
    from datetime import datetime
    return datetime.now().astimezone().isoformat(timespec="seconds")


def serialized(method):
    """Run file-changing operations one at a time so daemon-reload calls do not
    interleave when two browser tabs are open."""
    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        with self.write_lock:
            return method(self, *args, **kwargs)
    return wrapper


def short_digest(digest: str | None) -> str:
    if not digest:
        return ""
    value = digest.split(":", 1)[-1]
    return value[:12]


class ServiceError(Exception):
    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


class Service:
    def __init__(self, config: Config) -> None:
        self.config = config
        env = config.run_env()
        self.podman = Podman(Runner(config.podman, env))
        self.systemd = Systemd(Runner(config.systemctl_argv(), env))
        self.journald = Runner(config.journalctl_argv(), env)
        auth: dict[str, tuple[str, str]] = {}
        for path in auth_file_candidates(config):
            auth.update(load_auth_file(path))
        self.registry = RegistryClient(auth=auth, insecure=config.insecure_registries)

        self.lock = threading.RLock()
        self.write_lock = threading.RLock()
        self.updates: dict[str, dict] = {}
        self.update_checked_at: str = ""
        self.check_status: dict = {"running": False, "done": 0, "total": 0, "started": "", "finished": ""}
        self._check_thread: threading.Thread | None = None
        self._ps_cache: tuple[float, dict] = (0.0, {})
        self._load_cache()

    # -- discovery ----------------------------------------------------------

    def units(self) -> list[quadlets.UnitFile]:
        return quadlets.discover(self.config)

    def find(self, ident: str) -> quadlets.UnitFile:
        if not NAME_RE.match(ident):
            raise ServiceError("invalid unit name", 400)
        units = self.units()
        for uf in units:
            if uf.path.name == ident:
                return uf
        matches = [uf for uf in units if uf.name == ident]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            raise ServiceError(f"{ident} matches several files; use the full filename", 409)
        raise ServiceError(f"unit {ident} not found", 404)

    def _containers(self) -> dict[str, dict]:
        stamp, cached = self._ps_cache
        if time.time() - stamp < 3:
            return cached
        data = self.podman.ps()
        self._ps_cache = (time.time(), data)
        return data

    def _container_for(self, uf: quadlets.UnitFile, containers: dict[str, dict]) -> dict | None:
        expected = f"{uf.unit}"
        for item in containers.values():
            labels = item.get("Labels") or {}
            if isinstance(labels, dict) and labels.get("PODMAN_SYSTEMD_UNIT") == expected:
                return item
        return containers.get(uf.name)

    # -- update cache -------------------------------------------------------

    def _load_cache(self) -> None:
        path = self.config.cache_file
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        if data.get("version") != CACHE_VERSION:
            return
        self.updates = data.get("units") or {}
        self.update_checked_at = data.get("checked_at") or ""

    def _save_cache(self) -> None:
        payload = {
            "version": CACHE_VERSION,
            "checked_at": self.update_checked_at,
            "units": self.updates,
        }
        try:
            self.config.state_dir.mkdir(parents=True, exist_ok=True)
            tmp = self.config.cache_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload, indent=1), encoding="utf-8")
            os.replace(tmp, self.config.cache_file)
        except OSError as exc:
            log.warning("cannot write update cache: %s", exc)

    @property
    def cache_age(self) -> int | None:
        if not self.update_checked_at:
            return None
        try:
            stamp = time.mktime(time.strptime(self.update_checked_at, "%Y-%m-%dT%H:%M:%S%z"))
        except ValueError:
            return None
        return max(0, int(time.time() - stamp))

    def check_updates_async(self, force: bool = True) -> dict:
        with self.lock:
            if self.check_status.get("running"):
                return dict(self.check_status)
            if not force and self.cache_age is not None and self.cache_age < self.config.check_ttl:
                return {"running": False, "skipped": True, "done": 0, "total": 0}
            units = [u for u in self.units() if u.kind == "container" and not u.shadowed_by]
            self.check_status = {
                "running": True, "done": 0, "total": len(units), "started": now_iso(), "finished": "",
            }
            thread = threading.Thread(target=self._run_check, args=(units,), daemon=True)
            self._check_thread = thread
            thread.start()
            return dict(self.check_status)

    def check_now(self) -> dict:
        units = [u for u in self.units() if u.kind == "container"]
        with self.lock:
            self.check_status = {
                "running": True, "done": 0, "total": len(units),
                "started": now_iso(), "finished": "",
            }
        self._run_check(units)
        return self.updates

    def _run_check(self, units: list[quadlets.UnitFile]) -> None:
        results: dict[str, dict] = {}
        done = 0

        def work(uf: quadlets.UnitFile) -> tuple[str, dict]:
            try:
                return uf.path.name, self._check_one(uf)
            except Exception as exc:  # one bad unit must not blank the table
                log.exception("update check failed for %s", uf.path.name)
                return uf.path.name, {
                    "state": "error",
                    "image": uf.value("Image", "Container") or "",
                    "error": f"{type(exc).__name__}: {exc}",
                    "checked_at": now_iso(),
                }

        try:
            with ThreadPoolExecutor(max_workers=6) as pool:
                for name, result in pool.map(work, units):
                    results[name] = result
                    done += 1
                    with self.lock:
                        self.check_status["done"] = done
        except Exception as exc:  # pragma: no cover - defensive
            log.exception("update check failed")
            with self.lock:
                self.check_status["running"] = False
                self.check_status["error"] = str(exc)
            return

        with self.lock:
            self.updates = results
            self.update_checked_at = now_iso()
            self.check_status.update({"running": False, "done": done, "finished": now_iso()})
            self._save_cache()

    def _check_one(self, uf: quadlets.UnitFile) -> dict:
        image = uf.value("Image", "Container") or ""
        base = {
            "state": "unknown",
            "image": image,
            "local": [],
            "remote": "",
            "platform": "",
            "tag": "",
            "level": "",
            "digest_moved": False,
            "updates": {
                "patch": "", "minor": "", "major": "",
                "newest": "", "prerelease": "", "level": "", "recommended": "",
            },
            "newer_tag": "",
            "latest_tag": "",
            "checked_at": now_iso(),
            "error": "",
        }
        if not image:
            base["state"] = "no-image"
            base["error"] = "no Image= set"
            return base
        if image.startswith("sha256:") or re.fullmatch(r"[0-9a-f]{12,64}", image):
            base["state"] = "local-image"
            base["error"] = "image referenced by ID"
            return base

        try:
            ref = parse_image_ref(image)
        except ValueError as exc:
            base["state"] = "error"
            base["error"] = str(exc)
            return base

        if ref.registry == "localhost" or ref.registry.startswith("localhost:"):
            base["state"] = "local-image"
            base["error"] = "locally built image"
            return base
        if ref.pinned:
            base["state"] = "pinned"
            base["error"] = "image is pinned by digest"
            return base

        local = image_info(self.podman, image)
        if not local.found and str(ref) != image:
            local = image_info(self.podman, str(ref))
        base["local"] = sorted(local.digests)
        base["local_digest"] = local.digest
        base["arch"] = local.arch
        base["os"] = local.os
        base["created"] = local.created
        base["size"] = local.size
        if not local.found:
            base["state"] = "not-pulled"
            base["error"] = "image not present locally"
            return base

        try:
            manifest = self.registry.manifest(ref)
        except RegistryError as exc:
            base["state"] = "error"
            base["error"] = str(exc)
            return base
        except Exception as exc:  # a broken socket must not stop the whole check
            base["state"] = "error"
            base["error"] = f"{type(exc).__name__}: {exc}"
            return base

        base["remote"] = manifest.digest
        moved = manifest.digest not in local.digests
        unresolved = False
        if moved:
            platform_digest = manifest.platform_digest(
                local.arch or "amd64", local.os or "linux", local.variant
            )
            if platform_digest:
                base["platform"] = platform_digest
                moved = platform_digest not in local.digests
            elif manifest.is_index:
                unresolved = True
                base["error"] = f"no {local.os}/{local.arch} image in remote index"
        base["digest_moved"] = moved

        # Tags are the primary signal. A registry usually publishes a new
        # version under a new tag and leaves the old one in place, so a
        # matching digest for the current tag proves very little: 2026.8.4
        # stays valid while 2026.8.7 appears beside it. Sort the candidates
        # into patch, minor and major so the tab can say how big the jump is.
        found = self._tag_updates(ref)
        base["tag"] = ref.tag or ""
        base["updates"] = found.as_dict()
        base["newer_tag"] = found.recommended  # kept for older clients
        base["latest_tag"] = found.newest
        if found.any:
            base["level"] = found.level
            base["state"] = "update-available"
        elif moved:
            base["level"] = "digest"
            base["state"] = "update-available"
        elif unresolved:
            base["state"] = "unknown"
        else:
            base["state"] = "up-to-date"
        return base

    def _tag_updates(self, ref) -> TagUpdates:
        """Classify the registry's tags for a version-like reference.

        An empty result means "nothing to say": the tag is not a version, the
        registry could not be asked, or no newer tag exists. A failure here is
        logged but never turns a good digest comparison into an error.
        """
        blank = TagUpdates(current=ref.tag or "")
        if not version_key(ref.tag or ""):
            return blank
        try:
            tags = self.registry.tags(ref)
        except RegistryError as exc:
            log.info("tag list for %s unavailable: %s", ref, exc)
            return blank
        except Exception as exc:  # a broken socket must not blank the digest result
            log.info("tag list for %s failed: %s", ref, exc)
            return blank
        return classify_tags(ref.tag or "", tags)

    # -- payloads -----------------------------------------------------------

    def items(self) -> list[dict]:
        units = self.units()
        unit_names = [u.unit for u in units if not u.shadowed_by]
        statuses = (
            self.systemd.show(unit_names)
            if unit_names and self.config.manager_running
            else {}
        )
        containers = self._containers()
        active = [uf for uf in units if not uf.shadowed_by]
        pod_owner = _pod_ownership(active)
        group_owner = _group_ownership(active)

        items = []
        for uf in active:
            status = statuses.get(uf.unit, {})
            container = self._container_for(uf, containers)
            update = self.updates.get(uf.path.name)
            image = uf.value("Image", "Container") or ""
            subtitle = image
            if not subtitle:
                key = {
                    "network": "NetworkName", "volume": "VolumeName", "pod": "PodName",
                    "kube": "Yaml", "build": "ImageTag", "image": "ImageTag",
                    "socket": "ListenStream",
                }.get(uf.kind)
                if key:
                    subtitle = uf.value(key) or ""
                subtitle = subtitle or uf.path.name
            item = {
                "id": uf.path.name,
                "name": uf.name,
                "kind": uf.kind,
                "file": str(uf.path),
                "unit": uf.unit,
                "pod": pod_owner.get(uf.path.name),
                "group": group_owner.get(uf.path.name),
                "writable": self.config.writable(uf.path),
                "description": uf.value("Description", "Unit") or "",
                "image": image,
                "subtitle": subtitle,
                "image_pinned": "@sha256:" in image,
                "auto_update": (uf.value("AutoUpdate", "Container") or "").lower() == "registry",
                "container_name": uf.value("ContainerName", "Container") or f"systemd-{uf.name}",
                "dropins": [p.name for p in uf.dropins],
                "conflict": uf.conflict,
                "file_error": uf.error,
                "status": {
                    "load": status.get("LoadState", ""),
                    "active": status.get("ActiveState", ""),
                    "sub": status.get("SubState", ""),
                    "result": status.get("Result", ""),
                    "restarts": status.get("NRestarts", ""),
                    "since": status.get("ActiveEnterTimestamp", ""),
                },
                "container": None,
                "update": update,
            }
            if container:
                item["container"] = {
                    "id": (container.get("Id") or "")[:12],
                    "status": container.get("Status", ""),
                    "state": container.get("State", ""),
                    "ports": _ports_text(container.get("Ports")),
                }
            items.append(item)
        return items

    @staticmethod
    def summarise(items: list[dict]) -> dict:
        summary = {
            "total": 0, "running": 0, "failed": 0, "updates": 0, "unknown": 0,
            "patch": 0, "minor": 0, "major": 0, "republished": 0,
        }
        for item in items:
            status = item.get("status") or {}
            update = item.get("update") or {}
            summary["total"] += 1
            if status.get("active") == "active":
                summary["running"] += 1
            if status.get("active") == "failed" or status.get("result") == "failed":
                summary["failed"] += 1
            if update.get("state") == "update-available":
                summary["updates"] += 1
                level = update.get("level") or "republished"
                summary[level] = summary.get(level, 0) + 1
            elif update.get("state") in ("unknown", "error"):
                summary["unknown"] += 1
        return summary

    def state_payload(self) -> dict:
        items = self.items()
        return {
            "scope": self.config.scope,
            "version": self.podman.version(),
            "checked_at": self.update_checked_at,
            "cache_age": self.cache_age,
            "check": dict(self.check_status),
            "summary": self.summarise(items),
            "units": items,
            "timer": self.systemd.timer(),
            "dirs": [str(p) for p in self.config.quadlet_dirs],
            "writable_dirs": [str(p) for p in self.config.writable_quadlet_dirs()],
        }

    def unit_detail(self, name: str) -> dict:
        uf = self.find(name)
        units = [u for u in self.units() if not u.shadowed_by]
        owner = _group_ownership(units)
        members = [u.id for u in units if owner.get(u.id) == uf.id]
        status = (
            self.systemd.show([uf.unit]).get(uf.unit, {})
            if self.config.manager_running
            else {}
        )
        local = None
        image = uf.value("Image", "Container")
        if image:
            info = image_info(self.podman, image)
            local = {
                "ref": image,
                "digest": info.digest,
                "digests": sorted(info.digests),
                "arch": info.arch,
                "os": info.os,
                "variant": info.variant,
                "created": info.created,
                "size": info.size_text,
                "found": info.found,
            }
        return {
            "id": uf.path.name,
            "name": uf.name,
            "kind": uf.kind,
            "file": str(uf.path),
            "unit": uf.unit,
            "text": uf.text,
            "group": owner.get(uf.id),
            "group_members": members,
            "image": image or "",
            "auto_update": (uf.value("AutoUpdate", "Container") or "").lower() == "registry",
            "container_name": uf.value("ContainerName", "Container") or f"systemd-{uf.name}",
            "writable": self.config.writable(uf.path),
            "dropins": [{"name": p.name, "text": _read(p)} for p in uf.dropins],
            "generated": self.generated_unit(uf.unit),
            "status": status,
            "image_info": local,
            "update": self.updates.get(uf.path.name),
            "backups": quadlets.backups_for(self.config, uf.filename),
            "sections": _sections(uf),
        }

    def generated_unit(self, unit: str) -> dict:
        if self.config.runtime_dir is not None:
            path = Path(self.config.runtime_dir) / "systemd/generator" / unit
        elif self.config.scope == "system":
            path = Path("/run/systemd/generator") / unit
        else:
            runtime = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{getattr(os, 'getuid', lambda: 0)()}"
            path = Path(runtime) / "systemd/generator" / unit
        if path.is_file():
            return {"path": str(path), "text": _read(path)}
        return {"path": str(path), "text": "", "missing": True}

    # -- edits --------------------------------------------------------------

    def validate(self, name: str, content: str) -> dict:
        kind = name.rsplit(".", 1)[-1] if "." in name else "container"
        issues = quadlets.lint(content, kind)
        generator = quadlets.validate_with_generator(self.config, content, name)
        errors = [m for sev, m in issues if sev == "error"]
        warnings = [m for sev, m in issues if sev == "warning"]

        generator_failed = bool(generator and not generator["ok"])
        problems = (quadlets.generator_errors((generator or {}).get("output", ""))
                    if generator_failed else {})
        # Only a complaint that names this file blocks the save. The generator
        # also prints "Loading source unit file ..." for every file it reads,
        # even when everything converts, so that line proves nothing.
        if name in problems:
            errors.append(f"quadlet generator rejected the file: {problems[name]}")
        elif generator_failed:
            reason = problems.get("") or ""
            warnings.append(
                "the quadlet generator could not validate this file in isolation"
                + (f": {reason}" if reason else "")
            )
        return {"ok": not errors, "errors": errors, "warnings": warnings, "generator": generator}

    @serialized
    def save_unit(self, name: str, content: str, restart: bool = False) -> dict:
        uf = self.find(name)
        if not self.config.writable(uf.path):
            raise ServiceError(f"{uf.path} is not writable", 403)
        result = self.validate(uf.filename, content)
        if not result["ok"]:
            return {"ok": False, "validation": result}

        before = self.systemd.show([uf.unit]).get(uf.unit, {})
        backup = quadlets.backup(self.config, uf.path)
        _atomic_write(uf.path, content, self.config.uid, self.config.gid)
        reload_result = self.systemd.daemon_reload()
        after = self.systemd.show([uf.unit]).get(uf.unit, {})

        broken = after.get("LoadState") in ("not-found", "bad-setting", "error", "masked")
        if broken and before.get("LoadState") not in ("not-found", "bad-setting", "error", "masked"):
            if backup:
                shutil.copy2(backup, uf.path)
                self.systemd.daemon_reload()
            return {
                "ok": False,
                "rolled_back": True,
                "validation": result,
                "reload": {"ok": reload_result.ok, "output": reload_result.message},
                "error": f"systemd rejected the unit after saving ({after.get('LoadState')}); previous file restored",
            }

        action = None
        if restart:
            res = self.systemd.action(uf.unit, "restart")
            action = {"ok": res.ok, "output": res.message}
            after = self.systemd.show([uf.unit]).get(uf.unit, {})

        return {
            "ok": True,
            "validation": result,
            "backup": str(backup) if backup else "",
            "reload": {"ok": reload_result.ok, "output": reload_result.message},
            "action": action,
            "status": after,
        }

    def _group_members(self, head: quadlets.UnitFile) -> list[quadlets.UnitFile]:
        """Units listed under a group head, in display order."""
        units = [uf for uf in self.units() if not uf.shadowed_by]
        owner = _group_ownership(units)
        members = [uf for uf in units if owner.get(uf.id) == head.id]
        rank = {"container": 0, "kube": 0, "volume": 1, "network": 2}
        members.sort(key=lambda u: (rank.get(u.kind, 3), u.name))
        return members

    def group_files(self, name: str) -> dict:
        """Return a group head and its member files for batch editing.

        A pod group is the pod file plus the containers, volumes and networks
        grouped under it. A standalone container group is the container plus
        the storage only it uses. A unit that heads no group is not editable
        this way, so the caller gets an error rather than a one-file batch.
        """
        head = self.find(name)
        members = self._group_members(head)
        if head.kind != "pod" and not members:
            raise ServiceError("not a group unit", 400)
        watch = [head.unit, *[u.unit for u in members]]
        statuses = (
            self.systemd.show(watch)
            if self.config.manager_running and watch
            else {}
        )

        def entry(uf: quadlets.UnitFile) -> dict:
            status = statuses.get(uf.unit, {})
            return {
                "id": uf.id,
                "name": uf.name,
                "kind": uf.kind,
                "file": str(uf.path),
                "unit": uf.unit,
                "text": uf.text,
                "writable": self.config.writable(uf.path),
                "status": {
                    "load": status.get("LoadState", ""),
                    "active": status.get("ActiveState", ""),
                    "sub": status.get("SubState", ""),
                },
                "update": self.updates.get(uf.id),
                "head": uf.id == head.id,
            }

        return {
            "id": head.id,
            "name": head.name,
            "kind": head.kind,
            "unit": head.unit,
            "files": [entry(head)] + [entry(uf) for uf in members],
        }

    # The endpoint used to be pod-only; keep the name working for callers that
    # still use it.
    pod_files = group_files

    @serialized
    def save_group(self, name: str, files: dict[str, str], restart: bool = True) -> dict:
        """Validate and write several group files, then restart the head once.

        Every file is validated before anything is written. If systemd rejects
        any generated unit afterwards, all files are restored together, so the
        group never ends up with half of an edit.
        """
        head = self.find(name)
        if not files:
            raise ServiceError("no files to save")
        members = {uf.id: uf for uf in self._group_members(head)}
        if head.kind != "pod" and not members:
            raise ServiceError("not a group unit", 400)
        editable = {head.id: head, **members}
        unknown = sorted(set(files) - set(editable))
        if unknown:
            raise ServiceError(f"not part of the {head.filename} group: {', '.join(unknown)}")
        # A client may send every file in the group; only the ones that differ
        # are written, so an untouched file gets no backup and no reload.
        changed = {fid: text for fid, text in files.items() if text != editable[fid].text}
        if not changed:
            return {
                "ok": True, "stage": "unchanged", "files": [], "validation": {},
                "reload": {"ok": True, "output": ""}, "action": None,
                "note": "no file changed",
            }
        files = changed
        for fid in files:
            if not self.config.writable(editable[fid].path):
                raise ServiceError(f"{editable[fid].path} is not writable", 403)

        validation = {
            fid: self.validate(editable[fid].filename, content)
            for fid, content in files.items()
        }
        if any(not result["ok"] for result in validation.values()):
            return {"ok": False, "stage": "validate", "validation": validation}

        watch = list(dict.fromkeys([head.unit, *[editable[fid].unit for fid in files]]))
        before = self.systemd.show(watch) if self.config.manager_running else {}
        backups = {}
        for fid, content in files.items():
            uf = editable[fid]
            backups[fid] = str(quadlets.backup(self.config, uf.path) or "")
            _atomic_write(uf.path, content, self.config.uid, self.config.gid)

        reload_result = self.systemd.daemon_reload()
        after = self.systemd.show(watch) if self.config.manager_running else {}
        bad_states = ("not-found", "bad-setting", "error", "masked")
        broken = [
            editable[fid].unit for fid in files
            if after.get(editable[fid].unit, {}).get("LoadState") in bad_states
            and before.get(editable[fid].unit, {}).get("LoadState") not in bad_states
        ]
        if broken:
            for fid, backup in backups.items():
                if backup:
                    shutil.copy2(backup, editable[fid].path)
            self.systemd.daemon_reload()
            return {
                "ok": False,
                "stage": "reload",
                "rolled_back": True,
                "broken": broken,
                "validation": validation,
                "reload": {"ok": reload_result.ok, "output": reload_result.message},
                "error": "systemd rejected the edit; every changed file was restored",
            }

        action = None
        note = ""
        if restart:
            if before.get(head.unit, {}).get("ActiveState") == "active":
                res = self.systemd.action(head.unit, "restart")
                action = {"ok": res.ok, "output": res.message}
            else:
                note = "the group was not running; changes apply on next start"

        with self.lock:
            for fid in files:
                if editable[fid].kind == "container":
                    self.updates.pop(fid, None)
            self._save_cache()

        return {
            "ok": True,
            "stage": "saved",
            "files": sorted(files),
            "backups": backups,
            "validation": validation,
            "reload": {"ok": reload_result.ok, "output": reload_result.message},
            "action": action,
            "note": note,
        }

    save_pod = save_group

    @serialized
    def create_unit(self, name: str, kind: str, content: str) -> dict:
        if not NAME_RE.match(name):
            raise ServiceError("invalid unit name")
        if kind not in UNIT_SUFFIX:
            raise ServiceError(f"unknown quadlet kind {kind}")
        target_dirs = self.config.writable_quadlet_dirs()
        if not target_dirs:
            raise ServiceError("no writable quadlet directory", 403)
        path = target_dirs[0] / f"{name}.{kind}"
        if path.exists():
            raise ServiceError(f"{path} already exists", 409)
        content = content or quadlets.template(kind, name)
        result = self.validate(path.name, content)
        if not result["ok"]:
            return {"ok": False, "validation": result}
        created_parent = not path.parent.exists()
        path.parent.mkdir(parents=True, exist_ok=True)
        if created_parent:
            _chown(path.parent, self.config.uid, self.config.gid)
        _atomic_write(path, content, self.config.uid, self.config.gid)
        reload_result = self.systemd.daemon_reload()
        return {
            "ok": True,
            "file": str(path),
            "validation": result,
            "reload": {"ok": reload_result.ok, "output": reload_result.message},
        }

    @serialized
    def delete_unit(self, name: str, stop: bool = True) -> dict:
        uf = self.find(name)
        if not self.config.writable(uf.path):
            raise ServiceError(f"{uf.path} is not writable", 403)
        backup = quadlets.backup(self.config, uf.path)
        stopped = None
        if stop:
            res = self.systemd.action(uf.unit, "stop")
            stopped = {"ok": res.ok, "output": res.message}
        uf.path.unlink()
        reload_result = self.systemd.daemon_reload()
        return {
            "ok": True,
            "backup": str(backup) if backup else "",
            "stopped": stopped,
            "reload": {"ok": reload_result.ok, "output": reload_result.message},
        }

    @serialized
    def set_auto_update(self, name: str, enabled: bool) -> dict:
        uf = self.find(name)
        if uf.kind != "container":
            raise ServiceError("AutoUpdate only applies to .container units")
        if not self.config.writable(uf.path):
            raise ServiceError(f"{uf.path} is not writable", 403)
        content = quadlets.set_key(
            uf.text, "Container", "AutoUpdate", "registry" if enabled else None
        )
        if content == uf.text:
            return {"ok": True, "enabled": enabled, "unchanged": True}
        status = self.systemd.show([uf.unit]).get(uf.unit, {})
        result = self.save_unit(name, content, restart=status.get("ActiveState") == "active")
        result["enabled"] = enabled
        return result

    def unit_action(self, name: str, action: str) -> dict:
        if action not in ("start", "stop", "restart"):
            raise ServiceError("unsupported action")
        uf = self.find(name)
        res = self.systemd.action(uf.unit, action)
        status = self.systemd.show([uf.unit]).get(uf.unit, {})
        return {"ok": res.ok, "output": res.message, "status": status}

    def pod_for(self, name: str) -> str:
        """Return the pod id an update belongs to, or an empty string."""
        uf = self.find(name)
        units = [u for u in self.units() if not u.shadowed_by]
        return _pod_ownership(units).get(uf.id, "")

    def logs(self, name: str, lines: int = 200) -> dict:
        uf = self.find(name)
        lines = max(10, min(int(lines), 5000))
        res = self.journald.run(
            ["-u", uf.unit, "-n", str(lines), "--no-pager", "-o", "short-iso"],
            timeout=30,
        )
        return {"ok": res.ok, "output": res.out or res.err, "unit": uf.unit}

    @serialized
    def apply_update(self, name: str, tag: str | None = None) -> dict:
        uf = self.find(name)
        if uf.kind == "pod":
            return self.apply_pod_update(uf, tag=tag)
        if uf.kind != "container":
            raise ServiceError("only .container units have images to update")
        return self._update_container(uf, tag)

    def _update_container(self, uf: quadlets.UnitFile, tag: str | None = None) -> dict:
        """Pull the unit's image, and move the unit file to a newer tag.

        The order matters: the new image is pulled first, and only when that
        works is the unit file rewritten. A failed pull leaves the file alone,
        so a restart never points at an image that is not on the host.
        """
        image = uf.value("Image", "Container") or ""
        if not image:
            raise ServiceError("unit has no Image=")
        if "@sha256:" in image:
            raise ServiceError("image is pinned by digest; edit the unit instead")
        ref = parse_image_ref(image)
        if ref.registry == "localhost" or ref.registry.startswith("localhost:"):
            raise ServiceError("image is built locally; pull it outside the manager")

        target = (tag or "").strip() or self._newer_tag(uf, ref)
        pulled = with_tag(image, target) if target else image
        if target and target != ref.tag and not self.config.writable(uf.path):
            raise ServiceError(
                f"{uf.path.name} is not writable, so the tag cannot be changed", 403
            )

        pull = self.podman.pull(pulled)
        if not pull.ok:
            return {"ok": False, "stage": "pull", "image": pulled, "output": pull.message}

        file_change = None
        if pulled != image:
            file_change = self._rewrite_image_tag(uf, target)
            uf = self.find(uf.path.name)

        restart = self.systemd.action(uf.unit, "restart")
        entry = self._check_one(uf)
        with self.lock:
            self.updates[uf.path.name] = entry
            self._save_cache()
        return {
            "ok": restart.ok,
            "stage": "restart",
            "image": pulled,
            "unit_file": file_change,
            "pull": pull.out[-4000:],
            "restart": restart.message,
            "update": entry,
        }

    def _newer_tag(self, uf: quadlets.UnitFile, ref, safe: bool = True) -> str:
        """Return the tag to move to, or "" when the unit is current.

        Automatic moves stay on the current major version: crossing a major is
        a decision the user makes by naming the tag. ``safe`` therefore picks
        the patch or minor candidate and leaves a major-only unit alone.
        """
        key = "safe" if safe else "recommended"
        entry = self.updates.get(uf.path.name) or {}
        cached = ((entry.get("updates") or {}).get(key)) or ""
        if cached:
            return cached
        found = self._tag_updates(ref)
        return found.safe if safe else found.recommended

    def _rewrite_image_tag(self, uf: quadlets.UnitFile, tag: str) -> dict:
        """Rewrite Image= in the unit file to the new tag, after a backup."""
        image = uf.value("Image", "Container") or ""
        new_image = with_tag(image, tag)
        text = _replace_image_line(uf.text, new_image)
        if text is None:
            raise ServiceError(
                "Image= is set in a drop-in file; change the tag there", 409
            )
        backup = quadlets.backup(self.config, uf.path)
        _atomic_write(uf.path, text, self.config.uid, self.config.gid)
        self.systemd.daemon_reload()
        return {
            "file": uf.path.name,
            "from": image,
            "to": new_image,
            "backup": str(backup) if backup else "",
        }

    @serialized
    def apply_pod_update(self, pod: quadlets.UnitFile, tag: str | None = None) -> dict:
        """Pull every member image first, then restart the pod once.

        Pulling before the restart means the containers never see a half-updated
        pod: if any image cannot be pulled, nothing is restarted. Unit files are
        only rewritten after every pull has succeeded, so a failed pull leaves
        the pod exactly as it was. The single pod restart then cycles all
        containers that start with the pod.
        """
        units = [uf for uf in self.units() if not uf.shadowed_by]
        owner = _pod_ownership(units)
        members = [
            uf for uf in units
            if uf.kind == "container" and owner.get(uf.id) == pod.id
        ]
        if not members:
            return {
                "ok": False,
                "stage": "members",
                "pod": pod.id,
                "output": f"no containers use {pod.filename}",
            }

        problems = []
        plans: list[tuple[quadlets.UnitFile, str, str, str]] = []
        for uf in members:
            image = uf.value("Image", "Container") or ""
            if not image:
                problems.append({"id": uf.id, "error": "unit has no Image="})
                continue
            if "@sha256:" in image:
                problems.append({"id": uf.id, "error": "image is pinned by digest"})
                continue
            try:
                ref = parse_image_ref(image)
            except ValueError as exc:
                problems.append({"id": uf.id, "error": str(exc)})
                continue
            if ref.registry == "localhost" or ref.registry.startswith("localhost:"):
                problems.append({"id": uf.id, "error": "image is built locally"})
                continue
            target = (tag or "").strip() or self._newer_tag(uf, ref)
            pulled_ref = with_tag(image, target) if target else image
            if target and target != ref.tag and not self.config.writable(uf.path):
                problems.append({"id": uf.id, "error": f"{uf.path.name} is not writable"})
                continue
            plans.append((uf, image, target, pulled_ref))
        if problems:
            return {"ok": False, "stage": "check", "pod": pod.id, "errors": problems}

        pulled = []
        for uf, _image, _target, pulled_ref in plans:
            res = self.podman.pull(pulled_ref)
            if not res.ok:
                return {
                    "ok": False,
                    "stage": "pull",
                    "pod": pod.id,
                    "errors": [{"id": uf.id, "error": res.message}],
                    "pulled": pulled,
                }
            pulled.append({"id": uf.id, "image": pulled_ref, "output": res.out[-4000:]})

        files = []
        for uf, image, target, pulled_ref in plans:
            if pulled_ref == image:
                continue
            try:
                files.append(self._rewrite_image_tag(uf, target))
            except ServiceError as exc:
                return {
                    "ok": False,
                    "stage": "rewrite",
                    "pod": pod.id,
                    "errors": [{"id": uf.id, "error": str(exc)}],
                    "pulled": pulled,
                    "files": files,
                }

        restart = self.systemd.action(pod.unit, "restart")

        # StartWithPod=false containers are not cycled by the pod restart.
        side = []
        for uf in members:
            flag = (uf.value("StartWithPod", "Container") or "true").strip().lower()
            if flag in ("false", "no", "0"):
                res = self.systemd.action(uf.unit, "restart")
                side.append({"id": uf.id, "ok": res.ok, "output": res.message})

        with self.lock:
            for uf, _image, _target, _pulled in plans:
                self.updates[uf.path.name] = self._check_one(self.find(uf.path.name))
            self._save_cache()

        return {
            "ok": restart.ok and all(entry["ok"] for entry in side),
            "stage": "restart",
            "pod": pod.id,
            "members": [{"id": uf.id, "image": pulled_ref} for uf, _i, _t, pulled_ref in plans],
            "files": files,
            "pulled": pulled,
            "restart": restart.message,
            "side_restarts": side,
        }

    def auto_update_dry_run(self) -> dict:
        res = self.podman.auto_update_dry_run()
        return {"ok": res.ok, "output": res.out or res.err}

    def backups(self, name: str) -> dict:
        uf = self.find(name)
        return {"backups": quadlets.backups_for(self.config, uf.filename)}

    @serialized
    def restore_backup(self, name: str, stamp: str) -> dict:
        uf = self.find(name)
        if not NAME_RE.match(stamp.replace("-", "")):
            raise ServiceError("invalid backup id")
        path = self.config.backup_dir / stamp / uf.filename
        if not path.is_file():
            raise ServiceError("backup not found", 404)
        if not self.config.writable(uf.path):
            raise ServiceError("unit file is not writable", 403)
        quadlets.backup(self.config, uf.path)
        shutil.copy2(path, uf.path)
        reload_result = self.systemd.daemon_reload()
        return {"ok": reload_result.ok, "output": reload_result.message}


# -- helpers ----------------------------------------------------------------


def _artifact_refs(uf: quadlets.UnitFile) -> set[str]:
    """Every name a volume or network unit can be referred to by.

    A container points at the unit name, the file name, or the explicit
    VolumeName=/NetworkName= value, so all three are collected.
    """
    refs = {uf.name, uf.path.name}
    named = uf.value("VolumeName" if uf.kind == "volume" else "NetworkName")
    if named:
        refs.add(named)
    return refs


def _artifact_users(units: list[quadlets.UnitFile]) -> dict[str, set[str]]:
    """Map a Volume=/Network= reference to the units that use it.

    Values are split on the first colon so mount options (:Z, :ro) and driver
    options do not hide the reference.
    """
    users: dict[str, set[str]] = {}
    for uf in units:
        if uf.kind == "container":
            section = "Container"
        elif uf.kind == "pod":
            section = "Pod"
        else:
            continue
        for key in ("Volume", "Network"):
            for value in uf.values(key, section):
                ref = value.split(":", 1)[0].strip()
                if ref:
                    users.setdefault(ref, set()).add(uf.id)
    return users


def _pod_ownership(units: list[quadlets.UnitFile]) -> dict[str, str]:
    """Map unit id to the pod unit it belongs to.

    Containers join a pod through Pod= (unit file, pod name or generated name).
    A volume or network is attached when exactly one pod uses it, either through
    the pod file itself or through one of its containers. One used by several
    pods stays at the top level so it is not attributed to a single pod.
    """
    pods = [u for u in units if u.kind == "pod"]
    if not pods:
        return {}

    by_ref: dict[str, str] = {}
    for pod in pods:
        refs = {pod.name, pod.path.name, f"systemd-{pod.name}"}
        named = pod.value("PodName", "Pod")
        if named:
            refs.add(named)
        for ref in refs:
            by_ref[ref] = pod.id

    member: dict[str, str] = {}
    for uf in units:
        if uf.kind != "container":
            continue
        ref = (uf.value("Pod", "Container") or "").strip()
        owner = by_ref.get(ref)
        if owner:
            member[uf.id] = owner

    uses = _artifact_users(units)
    pod_ids = {pod.id for pod in pods}
    for uf in units:
        if uf.kind not in ("volume", "network"):
            continue
        users: set[str] = set()
        for ref in _artifact_refs(uf):
            users |= uses.get(ref, set())
        owners: set[str] = set()
        for user in users:
            owner = member.get(user)
            if owner is None and user in pod_ids:
                owner = user
            if owner:
                owners.add(owner)
        if len(owners) == 1:
            member[uf.id] = owners.pop()

    return member


def _group_ownership(units: list[quadlets.UnitFile]) -> dict[str, str]:
    """Map unit id to the group head it is listed under.

    Pods are the first kind of group and _pod_ownership already handles them.
    What is left is a container outside every pod that is the only user of a
    volume or network: that container becomes the head of its own group, so a
    standalone container and its storage are listed together. An artifact used
    by a pod, or by more than one standalone container, stays at the top level.
    """
    member = _pod_ownership(units)
    pod_ids = {u.id for u in units if u.kind == "pod"}
    uses = _artifact_users(units)
    for uf in units:
        if uf.kind not in ("volume", "network") or uf.id in member:
            continue
        users: set[str] = set()
        for ref in _artifact_refs(uf):
            users |= uses.get(ref, set())
        if users & pod_ids or any(user in member for user in users):
            continue
        if len(users) == 1:
            member[uf.id] = users.pop()
    return member


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return ""


def _atomic_write(path: Path, content: str, uid: int | None = None,
                  gid: int | None = None) -> None:
    mode = 0o644
    try:
        stat = path.stat()
        mode = stat.st_mode & 0o777
        if uid is None:
            uid, gid = stat.st_uid, stat.st_gid
    except OSError:
        pass
    tmp = path.with_name(path.name + ".tetrad-tmp")
    tmp.write_text(content, encoding="utf-8")
    os.chmod(tmp, mode)
    _chown(tmp, uid, gid)
    os.replace(tmp, path)


def _chown(path: Path, uid: int | None, gid: int | None) -> None:
    """Keep files owned by the account they belong to when running as root."""
    if uid is None or not hasattr(os, "chown") or getattr(os, "geteuid", lambda: 1)() != 0:
        return
    try:
        os.chown(path, uid, gid if gid is not None else -1)
    except OSError as exc:
        log.warning("cannot change owner of %s: %s", path, exc)


def _replace_image_line(text: str, image: str) -> str | None:
    """Replace the value on the Image= line, keeping the key as written.

    Returns None when the file has no Image= line in [Container], which means
    the value comes from a drop-in file and cannot be changed here.
    """
    lines = text.splitlines()
    section = ""
    target = None
    for index, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            section = stripped[1:-1].strip()
            continue
        if section != "Container" or "=" not in line or stripped.startswith(("#", ";")):
            continue
        key = line.split("=", 1)[0]
        if key.strip().lower() == "image":
            target = index
    if target is None:
        return None
    line = lines[target]
    if line.rstrip().endswith("\\"):
        return None
    key = line.split("=", 1)[0]
    lines[target] = f"{key}={image}"
    return "\n".join(lines) + ("\n" if text.endswith("\n") else "")


def _ports_text(ports) -> str:
    if not ports:
        return ""
    if isinstance(ports, str):
        return ports
    out = []
    for item in ports:
        if not isinstance(item, dict):
            continue
        host = item.get("host_port") or item.get("HostPort")
        container = item.get("container_port") or item.get("ContainerPort")
        proto = item.get("protocol") or item.get("Protocol") or "tcp"
        host_ip = item.get("host_ip") or item.get("HostIp") or ""
        if host and container:
            prefix = f"{host_ip}:" if host_ip and host_ip not in ("0.0.0.0", "::") else ""
            out.append(f"{prefix}{host}->{container}/{proto}")
        elif container:
            out.append(f"{container}/{proto}")
    return ", ".join(out)


def _sections(uf: quadlets.UnitFile) -> list[dict]:
    order: list[str] = []
    grouped: dict[str, list[dict]] = {}
    for entry in uf.entries:
        name = entry.section or ""
        if name not in grouped:
            grouped[name] = []
            order.append(name)
        grouped[name].append({"key": entry.key, "value": entry.value, "line": entry.line})
    return [{"name": name, "entries": grouped[name]} for name in order]
