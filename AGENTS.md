# Tetrad

A single-host manager for podman quadlet units: a web UI and CLI that list every
quadlet file, show the systemd and container state behind it, check registries
for newer tags and digests, and edit units with validation and a backup. Python
3.11+, standard library only — no pip install, no build step, no CI.

## Layout

| Path | Role |
| --- | --- |
| `tetrad/__main__.py` | CLI entry (`python3 -m tetrad`); subcommands serve, list, check, update, logs, validate, dirs |
| `tetrad/config.py` | `Config` dataclass, default quadlet dirs and state dir |
| `tetrad/quadlets.py` | Unit discovery and parsing, `NAME_RE`, generator detection |
| `tetrad/system.py` | podman, systemctl and journalctl wrappers |
| `tetrad/registry.py` | Image refs, tag classification, registry HTTP client |
| `tetrad/service.py` | Per-context operations: edit, validate, pull, rewrite `Image=`, restart |
| `tetrad/manager.py` | Multi-account orchestration and `<account>:<file>` ids |
| `tetrad/contexts.py` | Finds accounts and their rootless quadlet dirs |
| `tetrad/server.py` | HTTP server, routes, auth, origin check, static file |
| `tetrad/web/index.html` | The entire UI: markup, CSS and JavaScript in one file |
| `tests/` | Unit tests, e2e scripts, fake podman/systemctl/journalctl, sample quadlets |

## Run

```bash
# 96 unit tests; there is no linter and no CI
python3 -m unittest discover -s tests -p "test_*.py"
# The UI without podman: fake binaries, sample quadlets, temporary state
python3 tests/demo_server.py --listen 127.0.0.1:8819
python3 tests/e2e_api.py http://127.0.0.1:8819
python3 tests/demo_server.py --multi --listen 127.0.0.1:8820
python3 tests/e2e_multi.py http://127.0.0.1:8820
# Gates before committing
bash -n install.sh
python3 -m compileall -q tetrad tests
```

On the Debian host the same code runs as an installed service:

```bash
sudo ./install.sh --all-users     # /opt/tetrad, tetrad.service, /var/lib/tetrad
tetrad list --system
tetrad check --system --fail-on-updates
tetrad update <unit-or-pod> [--tag TAG]
tetrad validate /etc/containers/systemd/foo.container
tetrad dirs --system
```

## Conventions

- **Standard library only, argv lists, never `shell=True`.** No requirements
  file, no pip; `podman`, `systemctl`, `journalctl` and the registry are reached
  over argv and HTTP, with command prefixes split once from config.
- **Every unit write is backed up, validated and owned.** Backups go to the
  state dir; new text is validated through the quadlet generator in a temp dir;
  root edits keep the original owner; writes go through a temp file and replace.
- **Ids are `<account>:<file>` in multi mode**, validated by
  `NAME_RE = ^[A-Za-z0-9][A-Za-z0-9._-]*$`, and escaped with `esc()` before
  touching HTML.
- **Updates are tag-first.** `TagUpdates.level` is the largest step on offer;
  `recommended_level` is the step one click takes. A candidate must keep the
  current suffix (`-alpine` never mixes with `-omnibus`); shorter tags are
  aliases; prereleases are reported, never offered; digest movement is the
  "republished" fallback.
- **The UI is one file.** `tetrad/web/index.html` has no build step; keep markup,
  CSS and JavaScript together, and run `node --check` on the extracted script
  when you change it. The server reads it per request, so UI edits need no
  restart; Python edits do.
- **Tests encode the rules.** Add a unit test for every classification or
  validation rule; `tests/fakebin` is how system-level behavior is exercised
  off-host.
- **Commits** are imperative, one verified change each.

## Pitfalls

- **e2e needs the demo server, and its state file is git-ignored.**
  `e2e_api.py` and `e2e_multi.py` talk to a running `demo_server.py`; the fake
  systemctl writes `tests/fakebin/fake-state.json`, which never gets committed.
- **The development box is Windows, with no quadlet generator.** `dirs` prints
  `\var\lib\tetrad` and calls nonexistent directories writable; `validate` does
  static checks only and can pass a file the real generator later rejects (the
  authentik pod members needed their pod file in the temp dir). Judge paths on
  the Debian host; `install.sh` cannot run here.
- **Non-loopback binds need a token.** Behind a proxy that rewrites `Host`, also
  pass `--allow-origin URL` or `TETRAD_ALLOW_ORIGIN`, otherwise every write
  returns `cross-origin request refused`.
- **Vendored quadlet dirs are read-only.** `/usr/share/containers/systemd` and
  `/run/containers/systemd` are listed but never editable; only
  `/etc/containers/systemd` and the per-user dirs are.
- **Majors are never auto-crossed.** `update --all` and "Update all" apply patch
  and minor steps only (plus digest republishes); a pod update pulls every member
  first, rewrites every `Image=`, then restarts once. `--tag` applies to all
  members, so use it only on single-family pods.
- **Keep-alive needs the request body drained.** Routes that do not read the body
  must call the drain helper, or the next request on the connection desyncs with
  `Unsupported method '{}GET'`.
- **Run from the repo root as `python3 -m tetrad`.** `python3 tetrad/__main__.py`
  dies on `attempted relative import with no known parent package`.
