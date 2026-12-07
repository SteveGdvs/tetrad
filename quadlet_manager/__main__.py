from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from . import __version__
from .config import Config, default_quadlet_dirs, default_state_dir
from .manager import Manager
from .quadlets import find_quadlet_bin
from .service import Service


def _allow_origins(args: argparse.Namespace) -> list[str]:
    """Origins accepted besides the request's own Host.

    A proxy that rewrites ``Host`` (to the loopback address it forwards to)
    leaves the browser's ``Origin`` pointing at the public name. Those two can
    never match, so the public name has to be named once, either with
    ``--allow-origin`` or ``QUADLET_MANAGER_ALLOW_ORIGIN`` (comma separated).
    """
    values = list(getattr(args, "allow_origin", None) or [])
    env = os.environ.get("QUADLET_MANAGER_ALLOW_ORIGIN", "")
    values.extend(part.strip() for part in env.split(",") if part.strip())
    return values


def build_config(args: argparse.Namespace) -> Config:
    scope = args.scope
    if scope == "auto":
        scope = "system" if getattr(os, "getuid", lambda: 1)() == 0 else "user"
    dirs = [Path(p) for p in (args.quadlet_dir or [])] or default_quadlet_dirs(scope)
    state_env = os.environ.get("QUADLET_MANAGER_STATE_DIR")
    if args.state_dir:
        state = Path(args.state_dir)
    elif state_env:
        state = Path(state_env)
    else:
        state = default_state_dir(scope)
    users: list[str] = []
    for chunk in getattr(args, "users", None) or []:
        users.extend(part.strip() for part in chunk.split(",") if part.strip())
    return Config(
        scope=scope,
        quadlet_dirs=dirs,
        state_dir=state,
        host=getattr(args, "host", "127.0.0.1"),
        port=getattr(args, "port", 8765),
        token=getattr(args, "token", "") or os.environ.get("QUADLET_MANAGER_TOKEN", ""),
        allow_origins=_allow_origins(args),
        podman=args.podman.split(),
        systemctl=args.systemctl.split(),
        journalctl=args.journalctl.split(),
        quadlet_bin=args.quadlet_bin or "",
        insecure_registries=set(args.insecure_registry or []),
        check_ttl=args.check_ttl,
        write_enabled=not args.read_only,
        multi_user=bool(users or getattr(args, "all_users", False)),
        all_users=bool(getattr(args, "all_users", False)),
        users=users,
        user_runner=(args.user_runner or "runuser -u").split(),
    )


def add_common(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--system", dest="scope", action="store_const", const="system",
                        help="manage system quadlets (default when running as root)")
    parser.add_argument("--user", dest="scope", action="store_const", const="user",
                        help="manage rootless user quadlets")
    parser.set_defaults(scope="auto")
    parser.add_argument("--quadlet-dir", action="append", metavar="DIR",
                        help="extra/replacement quadlet directory (repeatable)")
    parser.add_argument("--state-dir", metavar="DIR", help="where backups and the update cache live")
    parser.add_argument("--podman", default="podman", metavar="CMD",
                        help="podman command prefix (default: podman)")
    parser.add_argument("--systemctl", default="systemctl", metavar="CMD",
                        help="systemctl command prefix (default: systemctl)")
    parser.add_argument("--journalctl", default="journalctl", metavar="CMD",
                        help="journalctl command prefix (default: journalctl)")
    parser.add_argument("--quadlet-bin", default="", metavar="PATH",
                        help="path to the quadlet generator (auto-detected)")
    parser.add_argument("--insecure-registry", action="append", metavar="HOST",
                        help="skip TLS verification for this registry (repeatable)")
    parser.add_argument("--check-ttl", type=int, default=1800, metavar="SECONDS",
                        help="how long update results stay fresh (default: 1800)")
    parser.add_argument("--read-only", action="store_true", help="never write unit files")
    parser.add_argument("--all-users", action="store_true",
                        help="also manage every human account's rootless units (needs root)")
    parser.add_argument("--users", action="append", metavar="NAME",
                        help="include this account, repeatable or comma separated; "
                             "use NAME=/home/path for an account missing from passwd")
    parser.add_argument("--user-runner", default="runuser -u", metavar="CMD",
                        help="prefix used to run commands as a user (default: runuser -u)")


def cmd_serve(args: argparse.Namespace) -> int:
    config = build_config(args)
    loopback = config.host in ("127.0.0.1", "::1", "localhost")
    if not loopback and not config.token:
        print("Refusing to listen on a non-loopback address without --token.", file=sys.stderr)
        print("Set --token or QUADLET_MANAGER_TOKEN, or bind to 127.0.0.1 and use an SSH tunnel.",
              file=sys.stderr)
        return 2
    from .server import App

    try:
        App(config).serve()
    except RuntimeError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 0


def cmd_list(args: argparse.Namespace) -> int:
    manager = Manager(build_config(args))
    state = manager.state_payload()
    if args.json:
        print(json.dumps(state, indent=2, default=str))
        return 0
    print(f"scope: {state['scope']}   podman: {state['version'] or 'not found'}   "
          f"accounts: {len(state['contexts'])}")
    print()
    print(f"{'ACCOUNT':12} {'FILE':30} {'KIND':10} {'STATE':10} {'UPD':22} IMAGE")
    for unit in state["units"]:
        update = unit.get("update") or {}
        filename = unit["id"].split(":", 1)[-1]
        label = update.get("state") or "-"
        if label == "update-available":
            label = f"update:{update.get('level') or 'republished'}"
        print(f"{unit['context_label'][:12]:12} {filename[:30]:30} "
              f"{unit['kind']:10} {(unit['status'].get('active') or '-'):10} "
              f"{label[:22]:22} {unit['image']}")
    summary = state["summary"]
    print()
    print(f"{summary['total']} units, {summary['running']} active, "
          f"{summary['updates']} update(s) available")
    return 0


def cmd_check(args: argparse.Namespace) -> int:
    manager = Manager(build_config(args))
    manager.check_now()
    rows = []
    for ctx in manager.contexts:
        service = manager.services[ctx.id]
        for filename, entry in sorted(service.updates.items()):
            tags = entry.get("updates") or {}
            rows.append({
                "account": ctx.label,
                "unit": filename,
                "state": entry.get("state", ""),
                "level": entry.get("level", ""),
                "patch": tags.get("patch", ""),
                "minor": tags.get("minor", ""),
                "major": tags.get("major", ""),
                "newest": tags.get("newest", ""),
                "prerelease": tags.get("prerelease", ""),
                "digest_moved": bool(entry.get("digest_moved")),
                "local": (entry.get("local_digest") or (entry.get("local") or [""])[0]).split(":")[-1][:12],
                "remote": (entry.get("remote") or "").split(":")[-1][:12],
                "image": entry.get("image", ""),
                "error": entry.get("error", ""),
            })
    if args.json:
        print(json.dumps(rows, indent=2))
    else:
        widths = (12, 24, 16, 13, 13)
        print(f"{'ACCOUNT':{widths[0]}} {'UNIT':{widths[1]}} {'STATE':{widths[2]}} "
              f"{'LOCAL':{widths[3]}} {'REMOTE':{widths[4]}} AVAILABLE")
        for row in rows:
            parts = [f"{level} {row[level]}" for level in ("patch", "minor", "major") if row[level]]
            if row["digest_moved"]:
                parts.append("republished")
            targets = ", ".join(parts)
            print(f"{row['account'][:widths[0]]:{widths[0]}} {row['unit'][:widths[1]]:{widths[1]}} "
                  f"{row['state'][:widths[2]]:{widths[2]}} {row['local']:{widths[3]}} "
                  f"{row['remote']:{widths[4]}} {targets or row['image']}")
            if row["error"] and row["state"] not in ("up-to-date", "not-pulled"):
                print(f"{'':{widths[0] + widths[1] + 1}} {row['error']}")
            if row["prerelease"]:
                print(f"{'':{widths[0] + widths[1] + 1}} prerelease {row['prerelease']} not offered")
    updates = [r for r in rows if r["state"] == "update-available"]
    by_level = {level: sum(1 for r in updates if r["level"] == level) for level in ("patch", "minor", "major", "digest")}
    print()
    print(f"{len(updates)} update(s) available"
          + (f" ({by_level['patch']} patch, {by_level['minor']} minor, "
             f"{by_level['major']} major, {by_level['digest']} republished)" if updates else "")
          + f", {sum(1 for r in rows if r['state'] == 'up-to-date')} up to date, "
          f"{sum(1 for r in rows if r['state'] in ('error', 'unknown'))} unknown")
    if updates and args.fail_on_updates:
        return 1
    return 0


def cmd_update(args: argparse.Namespace) -> int:
    manager = Manager(build_config(args))
    if args.all:
        manager.check_now()
        targets = manager.outdated()
        if not targets:
            print("Every image is up to date.")
            return 0
        # One restart per pod instead of one per container.
        grouped = []
        seen = set()
        for ctx_id, filename in targets:
            service = manager.services[ctx_id]
            ident = service.pod_for(filename) or filename
            key = (ctx_id, ident)
            if key not in seen:
                seen.add(key)
                grouped.append(key)
        targets = grouped
    else:
        targets = []
        for ident in args.name:
            service, uf = manager.resolve(ident)
            targets.append((service.config.context_id, uf.path.name))
    if not targets:
        print("Nothing to update.", file=sys.stderr)
        return 2
    failed = 0
    for ctx_id, filename in targets:
        result = manager.services[ctx_id].apply_update(filename, tag=args.tag)
        label = manager.qualify(ctx_id, filename)
        if result.get("ok"):
            extra = ""
            if result.get("members"):
                count = len(result["members"])
                extra = f" ({count} container{'s' if count != 1 else ''})"
            if result.get("unit_file"):
                extra += f", now {result['unit_file']['to']}"
            if result.get("files"):
                extra += f", {len(result['files'])} unit files rewritten"
            print(f"{label}: updated{extra}")
        else:
            failed += 1
            detail = result.get("output") or result.get("restart") or ""
            errors = result.get("errors") or []
            if errors:
                detail = "; ".join(f"{e.get('id')}: {e.get('error')}" for e in errors)
            print(f"{label}: failed at {result.get('stage')}: {detail}", file=sys.stderr)
    return 1 if failed else 0


def cmd_logs(args: argparse.Namespace) -> int:
    manager = Manager(build_config(args))
    service, uf = manager.resolve(args.name)
    result = service.logs(uf.path.name, args.lines)
    print(result["output"])
    return 0 if result["ok"] else 1


def cmd_validate(args: argparse.Namespace) -> int:
    service = Service(build_config(args))
    path = Path(args.file)
    if not path.is_file():
        print(f"{path}: not found", file=sys.stderr)
        return 2
    result = service.validate(path.name, path.read_text(encoding="utf-8"))
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        for message in result["errors"]:
            print(f"error: {message}")
        for message in result["warnings"]:
            print(f"warning: {message}")
        if result.get("generator") and result["generator"].get("output"):
            print("--- generator ---")
            print(result["generator"]["output"])
        print("ok" if result["ok"] else "invalid")
    return 0 if result["ok"] else 1


def cmd_dirs(args: argparse.Namespace) -> int:
    manager = Manager(build_config(args))
    config = manager.base
    print(f"scope: {config.scope}   accounts: {len(manager.contexts)}")
    print(f"state: {config.state_dir}")
    print(f"quadlet generator: {find_quadlet_bin(config) or 'not found'}")
    for ctx in manager.contexts:
        service = manager.services[ctx.id]
        note = "" if ctx.manager_running else "   (user manager not running)"
        print(f"\n[{ctx.label}]{note}")
        print(f"  state: {ctx.state_dir}")
        for path in ctx.dirs:
            flags = []
            if path.is_dir():
                flags.append("exists")
            if service.config.writable(path / "x.container"):
                flags.append("writable")
            print(f"  {path}  {', '.join(flags)}")
    return 0


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass

    parser = argparse.ArgumentParser(
        prog="quadlet-manager",
        description="Manage podman quadlet units and see which container images have updates.",
    )
    parser.add_argument("--version", action="version", version=f"quadlet-manager {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    serve = sub.add_parser("serve", help="run the web interface")
    add_common(serve)
    serve.add_argument("--listen", default="127.0.0.1:8765", metavar="HOST:PORT",
                       help="address to bind (default: 127.0.0.1:8765)")
    serve.add_argument("--token", default="", metavar="TOKEN",
                       help="require this token for access (or set QUADLET_MANAGER_TOKEN)")
    serve.add_argument("--allow-origin", action="append", metavar="ORIGIN",
                       help="accept writes from this origin as well, for a proxy that "
                            "rewrites Host (repeatable; also QUADLET_MANAGER_ALLOW_ORIGIN)")
    serve.set_defaults(func=cmd_serve)

    listing = sub.add_parser("list", help="list quadlet units and their state")
    add_common(listing)
    listing.add_argument("--json", action="store_true")
    listing.set_defaults(func=cmd_list)

    check = sub.add_parser("check", help="check every image for updates (no web UI)")
    add_common(check)
    check.add_argument("--json", action="store_true")
    check.add_argument("--fail-on-updates", action="store_true",
                       help="exit 1 when an update is available (for timers and monitoring)")
    check.set_defaults(func=cmd_check)

    update = sub.add_parser("update", help="pull a new image and restart the unit")
    add_common(update)
    update.add_argument("name", nargs="*")
    update.add_argument("--all", action="store_true")
    update.add_argument("--tag", metavar="TAG",
                        help="move the unit to this tag (default: the newest tag found by check)")
    update.set_defaults(func=cmd_update)

    logs = sub.add_parser("logs", help="show journal output for a unit")
    add_common(logs)
    logs.add_argument("name")
    logs.add_argument("-n", "--lines", type=int, default=200)
    logs.set_defaults(func=cmd_logs)

    validate = sub.add_parser("validate", help="check a quadlet file without installing it")
    add_common(validate)
    validate.add_argument("file")
    validate.add_argument("--json", action="store_true")
    validate.set_defaults(func=cmd_validate)

    dirs = sub.add_parser("dirs", help="show the search path and generator in use")
    add_common(dirs)
    dirs.set_defaults(func=cmd_dirs)

    args = parser.parse_args(argv)
    if args.command == "serve":
        host, _, port = args.listen.rpartition(":")
        if not host:
            host, port = "127.0.0.1", args.listen
        try:
            args.host, args.port = host.strip("[]"), int(port)
        except ValueError:
            print(f"invalid --listen value: {args.listen}", file=sys.stderr)
            return 2
    try:
        return args.func(args)
    except RuntimeError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
