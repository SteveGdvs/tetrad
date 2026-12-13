# Tetrad

A single-host manager for podman quadlet units: a web UI that lists every
quadlet file, shows the systemd and container state behind it, checks registries
for newer tags and digests, and edits units with validation and a backup. Python
3.11+, standard library only — no pip install, no build step, no CI.

## Layout

| Path | Role |
| --- | --- |
| `tetrad/__main__.py` | web entry point (`python3 -m tetrad`); no subcommands |
| `tetrad/config.py` | `Config` dataclass, `Config.from_env()`, default quadlet dirs and state dir |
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
# 139 unit tests; there is no linter and no CI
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
systemctl status tetrad -n 50
systemctl cat tetrad              # the Environment= lines are the configuration
```

The program takes no arguments. From a checkout, or from `/opt/tetrad`:

```bash
sudo env TETRAD_SCOPE=system TETRAD_LISTEN=127.0.0.1:8765 python3 -m tetrad
```

## Conventions

- **Configuration is `TETRAD_*` environment variables.** There is no
  command-line interface: `python3 -m tetrad` takes no arguments and exits 2 on
  anything else. The installer writes generated settings into the unit's
  `Environment=` lines and keeps the token and manual overrides in
  `/etc/tetrad.env`, which wins where both set the same variable.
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
- **The list column is `--list-w`.** The filter tiles are the filters (updates,
  running, failed); a state filter must count only what it can show, or the
  number and the rows disagree, and the two state filters clear each other. Width and theme are user choices and live in
  `localStorage`.
- **Colours are tokens.** Every colour in the stylesheet is a `--token` declared
  twice, once in `:root` (dark) and once in `html[data-theme="light"]`. A new
  colour is a new pair of values, never a literal in a rule; a literal in a rule
  is what breaks one theme while the other still looks right.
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
- **The development box is Windows, with no quadlet generator.** The default
  state path prints as `\var\lib\tetrad` and nonexistent directories count as
  writable; `validate` does static checks only and can pass a file the real
  generator later rejects (the authentik pod members needed their pod file in
  the temp dir). Judge paths on the Debian host; `install.sh` cannot run here.
- **Non-loopback binds need a token.** Behind a proxy that rewrites `Host`, also
  pass `--allow-origin URL` or `TETRAD_ALLOW_ORIGIN`, otherwise every write
  returns `cross-origin request refused`.
- **Vendored quadlet dirs are read-only.** `/usr/share/containers/systemd` and
  `/run/containers/systemd` are listed but never editable; only
  `/etc/containers/systemd` and the per-user dirs are.
- **The manager never writes a unit file outside the editor.** Detection only:
  the chips, the tag and the `Image=` line on the detail page are read-only
  hints. There is no update route, no pull, no `Podman.pull`, and no
  auto-update route; a change to a file comes from **Save**, **Save all**,
  **New unit**, **New pod**, **Delete** or **Restore** on a backup. Adding a
  writer back means saying so in the README, because the promise is part of the
  interface.
- **A new pod is one folder or nothing.** The pod and its members have to share
  a directory (`Pod=` resolves to the file beside it), so creation writes into
  `<quadlet dir>/<folder>/`, refuses an existing folder, and removes the folder
  if any generated file fails validation. Creation and editing never target
  `/run` or an account's runtime directory: a unit there is gone after a reboot,
  so `Config.persistent_quadlet_dirs()` is what both paths ask for.
- **The preview and the write use the same generator.** `preview_pod` returns
  `{files}` without touching disk and `create_pod(..., files=...)` writes exactly
  that text, refusing any name outside the generated set or a set with a file
  missing. Do not let the UI generate files on its own: a second template in
  JavaScript would drift from `quadlets.pod_bundle`.
- **A user context needs `systemctl --user`.** `Config.systemctl_argv()` appends
  it, and `Service` must build `Systemd` from that rather than from the bare
  prefix. The fake binaries ignore arguments, so only a printed prefix or a real
  host shows the difference; a rootless unit answered by the system manager
  reads as `not-found` and every start/stop/daemon-reload silently does nothing.
- **Keep-alive needs the request body drained.** Routes that do not read the body
  must call the drain helper, or the next request on the connection desyncs with
  `Unsupported method '{}GET'`.
- **Run from the repo root as `python3 -m tetrad`.** `python3 tetrad/__main__.py`
  dies on `attempted relative import with no known parent package`.
