"""One instance, several accounts.

The manager owns one Service per context (the system manager plus each user's
rootless manager) and routes requests to the right one. Unit ids are
`<context>:<file>` when more than one context is in play, and plain filenames
when only the system context is used.
"""
from __future__ import annotations

import logging

from .config import Config
from .contexts import Context, build_contexts
from .quadlets import UnitFile
from .service import Service, ServiceError

log = logging.getLogger("tetrad")


class Manager:
    def __init__(self, base: Config) -> None:
        self.base = base
        self.contexts: list[Context] = build_contexts(base)
        self.services: dict[str, Service] = {
            ctx.id: Service(ctx.config(base)) for ctx in self.contexts
        }

    # -- context plumbing ---------------------------------------------------

    @property
    def multi(self) -> bool:
        return len(self.contexts) > 1

    def qualify(self, ctx_id: str, filename: str) -> str:
        return f"{ctx_id}:{filename}" if self.multi else filename

    def service_for(self, ctx_id: str) -> Service:
        service = self.services.get(ctx_id)
        if service is None:
            raise ServiceError(f"unknown account {ctx_id!r}", 404)
        return service

    def resolve(self, ident: str) -> tuple[Service, UnitFile]:
        if ":" in ident:
            ctx_id, _, filename = ident.partition(":")
            service = self.service_for(ctx_id)
            return service, service.find(filename)

        matches: list[tuple[Service, UnitFile]] = []
        for service in self.services.values():
            try:
                matches.append((service, service.find(ident)))
            except ServiceError as exc:
                if exc.status != 404:
                    raise
        if len(matches) == 1:
            return matches[0]
        if not matches:
            raise ServiceError(f"unit {ident} not found", 404)
        contexts = ", ".join(service.config.context_label for service, _ in matches)
        raise ServiceError(
            f"{ident} exists in several accounts ({contexts}); use account:filename", 409
        )

    # -- state --------------------------------------------------------------

    def checked_at(self) -> str:
        stamps = [s.update_checked_at for s in self.services.values() if s.update_checked_at]
        return max(stamps) if stamps else ""

    def cache_age(self) -> int | None:
        ages = [s.cache_age for s in self.services.values()]
        if not ages or any(age is None for age in ages):
            return None
        return max(ages)  # type: ignore[type-var]

    def check_status(self) -> dict:
        status = {"running": False, "done": 0, "total": 0, "started": "", "finished": ""}
        for service in self.services.values():
            current = service.check_status
            status["done"] += current.get("done", 0)
            status["total"] += current.get("total", 0)
            status["running"] = status["running"] or bool(current.get("running"))
            if current.get("started") and not status["started"]:
                status["started"] = current["started"]
            if current.get("finished"):
                status["finished"] = max(status["finished"], current["finished"])
        return status

    def state_payload(self) -> dict:
        items: list[dict] = []
        contexts: list[dict] = []
        for ctx in self.contexts:
            service = self.services[ctx.id]
            error = ""
            try:
                ctx_items = service.items()
            except Exception as exc:  # pragma: no cover - defensive
                log.exception("cannot list units for %s", ctx.id)
                ctx_items = []
                error = str(exc)
            for item in ctx_items:
                item["id"] = self.qualify(ctx.id, item["id"])
                # "group" and "pod" name a unit id as well: in a multi-context
                # payload the head is "system:media.pod", so leaving the bare
                # "media.pod" here means no row ever matches its group.
                if item.get("group"):
                    item["group"] = self.qualify(ctx.id, item["group"])
                if item.get("pod"):
                    item["pod"] = self.qualify(ctx.id, item["pod"])
                item["context"] = ctx.id
                item["context_label"] = ctx.label
                item["owner"] = ctx.user or "root"
                item["manager_running"] = ctx.manager_running
            items.extend(ctx_items)
            described = ctx.describe(service.config)
            described["error"] = error
            contexts.append(described)

        return {
            "scope": "multi" if self.multi else self.base.scope,
            "multi": self.multi,
            "version": self.services["system"].podman.version(),
            "checked_at": self.checked_at(),
            "cache_age": self.cache_age(),
            "check": self.check_status(),
            "summary": Service.summarise(items),
            "units": items,
            "contexts": contexts,
            "dirs": [str(p) for p in self.base.quadlet_dirs],
            "writable_dirs": [str(p) for p in self.base.writable_quadlet_dirs()],
        }

    # -- update checks ------------------------------------------------------

    def check_updates_async(self, force: bool = True) -> dict:
        for service in self.services.values():
            service.check_updates_async(force=force)
        return self.check_status()

    # -- unit operations ----------------------------------------------------

    def validate(self, ctx_id: str, name: str, content: str) -> dict:
        return self.service_for(ctx_id).validate(name, content)

    def unit_detail(self, ident: str) -> dict:
        service, uf = self.resolve(ident)
        data = service.unit_detail(uf.path.name)
        ctx = next(c for c in self.contexts if c.id == service.config.context_id)
        data["id"] = self.qualify(ctx.id, data["id"])
        if data.get("group"):
            data["group"] = self.qualify(ctx.id, data["group"])
        # The same goes for the members: a pod's page looks them up in the units
        # list, where every id carries its context.
        if data.get("group_members"):
            data["group_members"] = [self.qualify(ctx.id, m) for m in data["group_members"]]
        data["context"] = ctx.id
        data["context_label"] = ctx.label
        data["owner"] = ctx.user or "root"
        data["context_running"] = ctx.manager_running
        return data

    def save_unit(self, ident: str, content: str, restart: bool = False) -> dict:
        service, uf = self.resolve(ident)
        result = service.save_unit(uf.path.name, content, restart)
        result["id"] = self.qualify(service.config.context_id, uf.path.name)
        return result

    def group_files(self, ident: str) -> dict:
        """Files of one group. File ids stay bare: a batch never spans accounts."""
        service, uf = self.resolve(ident)
        data = service.group_files(uf.path.name)
        data["id"] = self.qualify(service.config.context_id, data["id"])
        return data

    def save_group(self, ident: str, files: dict[str, str], restart: bool = True) -> dict:
        service, uf = self.resolve(ident)
        result = service.save_group(uf.path.name, files, restart)
        result["id"] = self.qualify(service.config.context_id, uf.path.name)
        return result

    pod_files = group_files
    save_pod = save_group

    def create_unit(self, ctx_id: str, name: str, kind: str, content: str) -> dict:
        service = self.service_for(ctx_id)
        result = service.create_unit(name, kind, content)
        result["id"] = self.qualify(ctx_id, f"{name}.{kind}")
        result["context"] = ctx_id
        return result

    def preview_pod(self, ctx_id: str, folder: str, name: str, publish: list[str],
                    members: list[dict], volumes: list[str]) -> dict:
        service = self.service_for(ctx_id)
        result = service.preview_pod(folder, name, publish, members, volumes)
        result["id"] = self.qualify(ctx_id, result["pod"])
        result["context"] = ctx_id
        return result

    def create_pod(self, ctx_id: str, folder: str, name: str, publish: list[str],
                   members: list[dict], volumes: list[str] | None = None,
                   files: dict[str, str] | None = None) -> dict:
        service = self.service_for(ctx_id)
        result = service.create_pod(folder, name, publish, members, volumes, files)
        result["id"] = self.qualify(ctx_id, result["pod"])
        result["context"] = ctx_id
        return result

    def delete_unit(self, ident: str, stop: bool = True) -> dict:
        service, uf = self.resolve(ident)
        return service.delete_unit(uf.path.name, stop=stop)

    def unit_action(self, ident: str, action: str) -> dict:
        service, uf = self.resolve(ident)
        return service.unit_action(uf.path.name, action)

    def logs(self, ident: str, lines: int = 200) -> dict:
        service, uf = self.resolve(ident)
        return service.logs(uf.path.name, lines)

    def backups(self, ident: str) -> dict:
        service, uf = self.resolve(ident)
        return service.backups(uf.path.name)

    def restore_backup(self, ident: str, stamp: str) -> dict:
        service, uf = self.resolve(ident)
        return service.restore_backup(uf.path.name, stamp)
