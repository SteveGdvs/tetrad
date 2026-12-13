#!/usr/bin/env python3
"""End-to-end API checks against a running Tetrad instance.

    python tests/e2e_api.py http://127.0.0.1:8765

Assumes the fake podman/systemctl environment from tests/demo_server.py.
"""
from __future__ import annotations

import json
import sys
import time
import urllib.error
import urllib.request

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8765"
FAILED = 0


def call(method: str, path: str, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(BASE + path, data=data, method=method)
    if data:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=30) as res:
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
    print("state")
    status, state = call("GET", "/api/state")
    check("GET /api/state returns 200", status == 200, str(status))
    check("twelve units discovered", state.get("summary", {}).get("total") == 12, str(state.get("summary")))
    check("podman version reported", "podman" in (state.get("version") or ""), state.get("version", ""))

    print("detail")
    status, detail = call("GET", "/api/unit/nginx.container")
    check("detail returns 200", status == 200, str(status))
    check("unit file is writable", detail.get("writable") is True, str(detail.get("writable")))
    original = detail.get("text", "")
    check("unit text parsed", "Image=docker.io/library/nginx:1.27" in original)

    print("validation")
    status, bad = call("POST", "/api/validate", {"name": "broken.container", "content": "[Container]\nAutoUpdate=registry\n"})
    check("missing Image= is rejected", bad.get("ok") is False, json.dumps(bad)[:200])
    status, good = call("POST", "/api/validate", {"name": "nginx.container", "content": original})
    check("original file validates", good.get("ok") is True, json.dumps(good)[:300])

    print("save and restore")
    edited = original.replace("Description=NGINX reverse proxy", "Description=NGINX reverse proxy (edited)")
    status, saved = call("PUT", "/api/unit/nginx.container", {"content": edited, "restart": True})
    check("save returns ok", status == 200 and saved.get("ok") is True, json.dumps(saved)[:300])
    check("backup was taken", bool(saved.get("backup")), str(saved.get("backup")))
    status, detail = call("GET", "/api/unit/nginx.container")
    check("new content is on disk", "edited" in detail.get("text", ""))
    check("backup listed", len(detail.get("backups") or []) >= 1)

    if detail.get("backups"):
        stamp = detail["backups"][0]["stamp"]
        status, restored = call("POST", "/api/unit/nginx.container/restore", {"stamp": stamp})
        check("restore returns ok", status == 200 and restored.get("ok") is True, json.dumps(restored)[:200])
        status, detail = call("GET", "/api/unit/nginx.container")
        check("content restored", detail.get("text") == original)

    print("auto-update is read, not switched")
    status, detail = call("GET", "/api/unit/grafana.container")
    # Reported from the file; there is no route that writes it.
    check("grafana reports auto_update off", detail.get("auto_update") is False)
    status, _toggled = call("POST", "/api/unit/grafana.container/auto-update", {"enabled": True})
    check("there is no auto-update route", status == 404, str(status))
    status, detail = call("GET", "/api/unit/grafana.container")
    check("AutoUpdate was not written", "AutoUpdate=" not in detail.get("text", ""))

    print("actions")
    status, stopped = call("POST", "/api/unit/nginx.container/action", {"action": "stop"})
    check("stop returns ok", status == 200 and stopped.get("ok") is True, json.dumps(stopped)[:200])
    check("unit is inactive", stopped.get("status", {}).get("ActiveState") == "inactive",
          str(stopped.get("status", {}).get("ActiveState")))
    status, started = call("POST", "/api/unit/nginx.container/action", {"action": "start"})
    check("start returns ok", started.get("ok") is True)
    check("unit is active", started.get("status", {}).get("ActiveState") == "active")

    print("logs")
    status, logs = call("GET", "/api/unit/nginx.container/logs?lines=50")
    check("logs returned", status == 200 and "Started nginx.service" in logs.get("output", ""),
          logs.get("output", "")[:120])

    print("create and delete")
    name = "e2e-test"
    status, created = call("POST", "/api/units", {
        "name": name, "kind": "container",
        "content": "[Unit]\nDescription=e2e\n\n[Container]\nImage=alpine:3.20\n\n[Install]\nWantedBy=default.target\n",
    })
    check("create returns ok", status == 200 and created.get("ok") is True, json.dumps(created)[:300])
    check("new file exists", (created.get("file") or "").endswith("e2e-test.container"), str(created.get("file")))
    status, state = call("GET", "/api/state")
    check("new unit is listed", any(u["id"] == "e2e-test.container" for u in state["units"]))
    status, deleted = call("DELETE", "/api/unit/e2e-test.container?stop=1")
    check("delete returns ok", status == 200 and deleted.get("ok") is True, json.dumps(deleted)[:200])
    status, state = call("GET", "/api/state")
    check("unit is gone", not any(u["id"] == "e2e-test.container" for u in state["units"]))

    print("update check")
    status, started = call("POST", "/api/check", {})
    check("check started", status == 200)
    for _ in range(60):
        status, state = call("GET", "/api/state")
        if not state.get("check", {}).get("running"):
            break
        time.sleep(0.5)
    updates = {u["id"]: (u.get("update") or {}).get("state") for u in state["units"]}
    check("nginx flagged", updates.get("nginx.container") == "update-available", str(updates.get("nginx.container")))
    # A rolling major tag keeps only its major number, so the only newer tag in
    # the same shape is a new major: 17 -> 19, 7 -> 8. All of this is reported;
    # nothing here applies it, because the manager never writes a unit file
    # outside the editor.
    postgres = next((u for u in state["units"] if u["id"] == "postgres.container"), {})
    check("postgres reports the next major", (postgres.get("update") or {}).get("level") == "major",
          json.dumps((postgres.get("update") or {}).get("updates")))
    check("postgres major is not applied automatically",
          not ((postgres.get("update") or {}).get("updates") or {}).get("safe"),
          json.dumps((postgres.get("update") or {}).get("updates")))
    redis = next((u for u in state["units"] if u["id"] == "redis.container"), {})
    check("redis reports the next major", (redis.get("update") or {}).get("level") == "major",
          json.dumps((redis.get("update") or {}).get("updates")))
    check("alpine not pulled", updates.get("alpine.container") == "not-pulled", str(updates.get("alpine.container")))
    check("local image skipped", updates.get("uptime-kuma.container") == "local-image", str(updates.get("uptime-kuma.container")))

    print("newer tag")
    grafana = next((u for u in state["units"] if u["id"] == "grafana.container"), None)
    entry = (grafana or {}).get("update") or {}
    newer = entry.get("newer_tag") or ""
    check("a newer tag in the same series is reported", bool(newer), json.dumps(entry)[:300])
    check("grafana is flagged for its newer tag", updates.get("grafana.container") == "update-available",
          str(updates.get("grafana.container")))
    print("the manager never rewrites a unit file")
    status, detail = call("GET", "/api/unit/grafana.container")
    check("the unit file keeps its tag", ":11.2.0" in (detail.get("text") or ""),
          (detail.get("text") or "")[:120])
    status, _moved = call("POST", "/api/unit/grafana.container/update",
                          {"tag": newer or "11.6.16"})
    check("there is no container update route", status == 404, str(status))
    status, _pod = call("POST", "/api/unit/media.pod/update", {})
    check("there is no pod update route", status == 404, str(status))
    status, detail = call("GET", "/api/unit/grafana.container")
    check("the file is still untouched", ":11.2.0" in (detail.get("text") or ""),
          (detail.get("text") or "")[:120])

    print("grouping")
    groups = {u["id"]: u.get("group") for u in state["units"]}
    check("volume grouped under its pod", groups.get("media.volume") == "media.pod", str(groups.get("media.volume")))
    check("network grouped under its pod", groups.get("media.network") == "media.pod", str(groups.get("media.network")))
    check("standalone volume grouped under its container",
          groups.get("postgres-data.volume") == "postgres.container", str(groups.get("postgres-data.volume")))
    check("pod members keep their pod", groups.get("jellyfin.container") == "media.pod",
          str(groups.get("jellyfin.container")))
    check("plain unit has no group", groups.get("alpine.container") is None, str(groups.get("alpine.container")))

    print("pod batch edit")
    status, batch = call("GET", "/api/group/media.pod")
    check("pod files listed", status == 200 and
          [f.get("id") for f in batch.get("files") or []] ==
          ["media.pod", "jellyfin.container", "media.volume", "media.network"],
          str([f.get("id") for f in batch.get("files") or []]))
    originals = {f["id"]: f["text"] for f in batch.get("files") or []}
    edited = dict(originals)
    edited["media.pod"] = originals["media.pod"].rstrip("\n") + "\n# edited as a group\n"
    edited["jellyfin.container"] = originals["jellyfin.container"].replace(
        "[Container]", "[Container]\nLabel=qm.batch=e2e", 1)
    status, saved = call("PUT", "/api/group/media.pod", {"files": edited, "restart": True})
    check("batch save returns ok", status == 200 and saved.get("ok") is True, json.dumps(saved)[:400])
    check("only the changed files were written",
          sorted(saved.get("files") or []) == ["jellyfin.container", "media.pod"],
          str(saved.get("files")))
    check("pod restarted once", "media-pod.service" in (saved.get("action") or {}).get("output", ""),
          str(saved.get("action")))
    status, detail = call("GET", "/api/unit/jellyfin.container")
    check("edited container is on disk", "qm.batch=e2e" in detail.get("text", ""))

    status, bad = call("PUT", "/api/group/media.pod", {
        "files": {"jellyfin.container": "[Container]\nAutoUpdate=registry\n"}, "restart": False,
    })
    check("invalid batch is rejected", status == 400 and bad.get("ok") is False and bad.get("stage") == "validate",
          json.dumps(bad)[:300])
    status, detail = call("GET", "/api/unit/jellyfin.container")
    check("rejected batch wrote nothing", "qm.batch=e2e" in detail.get("text", ""))

    print("standalone group edit")
    status, group = call("GET", "/api/group/postgres.container")
    check("standalone group listed", status == 200 and
          [f.get("id") for f in group.get("files") or []] == ["postgres.container", "postgres-data.volume"],
          str([f.get("id") for f in group.get("files") or []]))
    base = {f["id"]: f["text"] for f in group.get("files") or []}
    both = {
        "postgres.container": base["postgres.container"].replace("HealthRetries=5", "HealthRetries=6"),
        "postgres-data.volume": base["postgres-data.volume"].rstrip("\n") + "\n# edited with its container\n",
    }
    status, saved = call("PUT", "/api/group/postgres.container", {"files": both, "restart": True})
    check("standalone group save returns ok", status == 200 and saved.get("ok") is True, json.dumps(saved)[:400])
    check("standalone group restarted its container",
          "postgres.service" in (saved.get("action") or {}).get("output", ""), str(saved.get("action")))
    status, detail = call("GET", "/api/unit/postgres-data.volume")
    check("standalone volume was written", "edited with its container" in detail.get("text", ""))
    status, lone = call("GET", "/api/group/alpine.container")
    check("unit without a group is refused", status == 400 and lone.get("error") == "not a group unit",
          json.dumps(lone)[:200])

    print("new pod")
    # A name per run: the folder is never removed by the API, and a second run
    # against the same server must not collide with the first.
    import time as _time
    stamp = str(int(_time.time()))[-6:]
    pod = f"e2e-pod-{stamp}"
    web = f"e2e-web-{stamp}"
    db = f"e2e-db-{stamp}"
    data = f"e2e-data-{stamp}"
    body = {"context": "system", "name": pod, "folder": "", "publish": ["8080:80"],
            "volumes": [data],
            "members": [{"name": web, "image": "docker.io/library/nginx:1.27",
                         "volumes": [f"{data}.volume:/data:Z"]},
                        {"name": db, "image": "docker.io/library/postgres:19"}]}

    status, preview = call("POST", "/api/pods/preview", body)
    check("preview generates the files", status == 200 and preview.get("ok") is True,
          json.dumps(preview)[:300])
    check("four files, volume included",
          sorted((preview.get("files") or {}).keys()) ==
          sorted([f"{pod}.pod", f"{web}.container", f"{db}.container", f"{data}.volume"]),
          str(sorted((preview.get("files") or {}).keys())))
    status, state = call("GET", "/api/state")
    check("preview wrote nothing", state.get("summary", {}).get("total") == 12,
          json.dumps(state.get("summary")))

    edited = dict(preview.get("files") or {})
    edited[f"{web}.container"] = edited[f"{web}.container"].replace(
        "Image=docker.io/library/nginx:1.27",
        "Image=docker.io/library/nginx:1.27\nEnvironment=APP_ENV=production")
    status, made = call("POST", "/api/pods", {**body, "files": edited})
    check("the edited set is written", status == 200 and made.get("ok") is True,
          json.dumps(made)[:300])
    check("the edit is on disk",
          "APP_ENV=production" in call("GET", f"/api/unit/{web}.container")[1].get("text", ""))
    check("the volume unit is on disk",
          f"VolumeName={data}" in call("GET", f"/api/unit/{data}.volume")[1].get("text", ""))
    status, member = call("GET", f"/api/unit/{web}.container")
    check("a member names its pod and its volume",
          f"Pod={pod}.pod" in member.get("text", "")
          and f"Requires={data}.volume" in member.get("text", ""), member.get("text", "")[:200])
    check("no written file carries a CR",
          all("\r" not in call("GET", f"/api/unit/{name}")[1].get("text", "")
              for name in (f"{pod}.pod", f"{web}.container", f"{db}.container", f"{data}.volume")))

    status, again = call("POST", "/api/pods", body)
    check("an existing folder is refused", status == 409, f"{status} {json.dumps(again)[:200]}")
    status, bad = call("POST", "/api/pods", {
        "context": "system", "name": f"other-{stamp}", "folder": "", "publish": [],
        "members": [{"name": "no spaces", "image": "nginx"}]})
    check("a bad member name is refused", status == 400, f"{status} {json.dumps(bad)[:200]}")
    status, ghost = call("POST", "/api/pods/preview", {
        "context": "system", "name": f"ghost-{stamp}", "folder": "", "publish": [],
        "volumes": [],
        "members": [{"name": "app", "image": "nginx", "volumes": ["ghost.volume:/data"]}]})
    check("a mount of an unknown volume is refused", status == 400, f"{status} {json.dumps(ghost)[:200]}")

    # Leave the demo as it was found: the count in the first section is twelve.
    for name in (f"{web}.container", f"{db}.container", f"{data}.volume", f"{pod}.pod"):
        call("DELETE", f"/api/unit/{name}")
    status, state = call("GET", "/api/state")
    check("the created files are gone again", state.get("summary", {}).get("total") == 12,
          json.dumps(state.get("summary")))

    print("keep-alive")
    import http.client
    conn = http.client.HTTPConnection(BASE.split("//", 1)[1], timeout=15)
    conn.request("POST", "/api/check", body=b"{}", headers={"Content-Type": "application/json"})
    first = conn.getresponse()
    first.read()
    conn.request("GET", "/api/state")
    second = conn.getresponse()
    second.read()
    check("POST then GET on one connection", first.status == 200 and second.status == 200,
          f"{first.status} {second.status}")
    conn.close()

    print()
    print("all checks passed" if not FAILED else f"{FAILED} check(s) failed")
    return 1 if FAILED else 0


if __name__ == "__main__":
    raise SystemExit(main())
