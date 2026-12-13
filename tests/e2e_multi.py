#!/usr/bin/env python3
"""End-to-end checks for the multi-account mode.

Start the server first:

    python tests/demo_server.py --multi --listen 127.0.0.1:8770
    python tests/e2e_multi.py http://127.0.0.1:8770
"""
from __future__ import annotations

import json
import sys
import time
import urllib.error
import urllib.request

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8770"
FAILED = 0


def call(method: str, path: str, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(BASE + path, data=data, method=method)
    if data:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=60) as res:
            return res.status, json.loads(res.read() or b"{}")
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read() or b"{}")


def check(name: str, condition: bool, detail: str = "") -> None:
    global FAILED
    if condition:
        print(f"  PASS  {name}")
    else:
        FAILED += 1
        print(f"  FAIL  {name}  {detail}")


def main() -> int:
    print("accounts")
    status, state = call("GET", "/api/state")
    check("state returns 200", status == 200, str(status))
    accounts = {c["id"]: c for c in state.get("contexts", [])}
    check("three accounts", set(accounts) == {"system", "alice", "bob"}, str(list(accounts)))
    check("multi flag set", state.get("multi") is True)
    check("system account present", accounts.get("system", {}).get("scope") == "system")
    check("alice is a user account", accounts.get("alice", {}).get("scope") == "user")
    check("fifteen units", state["summary"]["total"] == 15, str(state["summary"]))

    ids = {u["id"] for u in state["units"]}
    check("system ids prefixed", "system:nginx.container" in ids)
    check("alice unit prefixed", "alice:alice-web.container" in ids)
    check("bob units prefixed", "bob:bob-db.container" in ids)

    print("detail")
    status, detail = call("GET", "/api/unit/alice%3Aalice-web.container")
    check("detail returns 200", status == 200, str(status))
    check("context reported", detail.get("context") == "alice", str(detail.get("context")))
    check("owner reported", detail.get("owner") == "alice", str(detail.get("owner")))
    check("unit is writable", detail.get("writable") is True)
    original = detail.get("text", "")
    check("file read from alice's home", "ContainerName=alice-web" in original)

    status, plain = call("GET", "/api/unit/alice-web.container")
    check("bare filename resolves", status == 200 and plain.get("context") == "alice", str(status))

    print("save and restore (alice)")
    edited = original.replace("Description=Alice web frontend", "Description=Alice web frontend (edited)")
    status, saved = call("PUT", "/api/unit/alice%3Aalice-web.container", {"content": edited, "restart": True})
    check("save returns ok", status == 200 and saved.get("ok") is True, json.dumps(saved)[:300])
    check("backup stored per account", "alice" in (saved.get("backup") or ""), str(saved.get("backup")))
    status, detail = call("GET", "/api/unit/alice%3Aalice-web.container")
    check("new content on disk", "edited" in detail.get("text", ""))
    if detail.get("backups"):
        stamp = detail["backups"][0]["stamp"]
        status, restored = call("POST", "/api/unit/alice%3Aalice-web.container/restore", {"stamp": stamp})
        check("restore returns ok", status == 200 and restored.get("ok") is True, json.dumps(restored)[:200])
        status, detail = call("GET", "/api/unit/alice%3Aalice-web.container")
        check("content restored", detail.get("text") == original)

    print("actions (alice)")
    status, stopped = call("POST", "/api/unit/alice%3Aalice-web.container/action", {"action": "stop"})
    check("stop accepted", status == 200 and stopped.get("ok") is True, json.dumps(stopped)[:200])
    check("state is inactive", stopped.get("status", {}).get("ActiveState") == "inactive",
          str(stopped.get("status", {}).get("ActiveState")))
    status, started = call("POST", "/api/unit/alice%3Aalice-web.container/action", {"action": "start"})
    check("start accepted", started.get("ok") is True)
    check("state is active", started.get("status", {}).get("ActiveState") == "active")

    print("logs (bob)")
    status, logs = call("GET", "/api/unit/bob%3Abob-db.container/logs?lines=20")
    check("logs returned", status == 200 and "bob-db.service" in logs.get("output", ""),
          logs.get("output", "")[:120])

    print("create and delete (bob)")
    content = ("[Unit]\nDescription=created in bob\n\n[Container]\nImage=alpine:3.20\n"
               "ContainerName=bob-created\n\n[Install]\nWantedBy=default.target\n")
    status, created = call("POST", "/api/units", {
        "context": "bob", "name": "bob-created", "kind": "container", "content": content,
    })
    check("create returns ok", status == 200 and created.get("ok") is True, json.dumps(created)[:300])
    check("composite id returned", created.get("id") == "bob:bob-created.container", str(created.get("id")))
    check("file written under bob", "users" in (created.get("file") or "") and "bob" in (created.get("file") or ""),
          str(created.get("file")))
    status, deleted = call("DELETE", "/api/unit/bob%3Abob-created.container?stop=1")
    check("delete returns ok", status == 200 and deleted.get("ok") is True, json.dumps(deleted)[:200])

    print("ambiguous bare name")
    payload = {"name": "shared", "kind": "container", "content": content.replace("bob-created", "shared")}
    call("POST", "/api/units", {**payload, "context": "alice"})
    call("POST", "/api/units", {**payload, "context": "bob"})
    status, ambiguous = call("GET", "/api/unit/shared.container")
    check("ambiguous name returns 409", status == 409, f"{status} {ambiguous}")
    call("DELETE", "/api/unit/alice%3Ashared.container?stop=0")
    call("DELETE", "/api/unit/bob%3Ashared.container?stop=0")

    print("auto-update is read, not switched (alice)")
    status, before = call("GET", "/api/unit/alice%3Aalice-web.container")
    original = before.get("text", "")
    check("the report matches the file",
          before.get("auto_update") is ("AutoUpdate=registry" in original),
          f"auto_update={before.get('auto_update')} in file={'AutoUpdate=registry' in original}")
    status, toggled = call("POST", "/api/unit/alice%3Aalice-web.container/auto-update",
                           {"enabled": not before.get("auto_update")})
    check("there is no auto-update route", status == 404, f"{status} {json.dumps(toggled)[:200]}")
    status, after = call("GET", "/api/unit/alice%3Aalice-web.container")
    check("the file is unchanged", after.get("text") == original)

    print("new pod in an account's directory (alice)")
    import time as _time
    stamp = str(int(_time.time()))[-6:]
    pod, app = f"alice-pod-{stamp}", f"alice-app-{stamp}"
    status, made = call("POST", "/api/pods", {
        "context": "alice", "name": pod, "folder": "", "publish": [],
        "members": [{"name": app, "image": "docker.io/library/nginx:1.27"}]})
    check("the pod is written for that account", status == 200 and made.get("ok") is True,
          json.dumps(made)[:300])
    check("the id names the account", made.get("id") == f"alice:{pod}.pod", str(made.get("id")))
    check("it lands in the account's own quadlet directory",
          "alice" in str(made.get("folder", "")), str(made.get("folder")))
    status, state = call("GET", "/api/state")
    ids = {unit["id"] for unit in state["units"]}
    check("both files are listed under alice", {f"alice:{pod}.pod", f"alice:{app}.container"} <= ids,
          sorted(ids))
    for name in (f"alice%3A{app}.container", f"alice%3A{pod}.pod"):
        call("DELETE", f"/api/unit/{name}")
    status, state = call("GET", "/api/state")
    check("the account is back to fifteen units", state["summary"]["total"] == 15,
          str(state["summary"]))

    print("update check across accounts")
    status, started = call("POST", "/api/check", {})
    check("check started", status == 200)
    for _ in range(90):
        status, state = call("GET", "/api/state")
        if not state.get("check", {}).get("running"):
            break
        time.sleep(0.5)
    updates = {u["id"]: (u.get("update") or {}).get("state") for u in state["units"]}
    check("alice image flagged", updates.get("alice:alice-web.container") == "update-available",
          str(updates.get("alice:alice-web.container")))
    # bob-api runs redis:7, a rolling major tag: the next tag in the same shape
    # is redis:8, so it is reported as a major update with no safe step.
    bob = next((u for u in state["units"] if u["id"] == "bob:bob-api.container"), {})
    check("bob redis reports the next major", (bob.get("update") or {}).get("level") == "major",
          json.dumps((bob.get("update") or {}).get("updates")))
    check("bob redis major is not applied automatically",
          not ((bob.get("update") or {}).get("updates") or {}).get("safe"),
          json.dumps((bob.get("update") or {}).get("updates")))
    check("system nginx still flagged", updates.get("system:nginx.container") == "update-available",
          str(updates.get("system:nginx.container")))

    print()
    print("all checks passed" if not FAILED else f"{FAILED} check(s) failed")
    return 1 if FAILED else 0


if __name__ == "__main__":
    raise SystemExit(main())
