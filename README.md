# Tetrad

A small web interface and CLI for the podman quadlet units on one host. It lists
every quadlet file, shows whether the container behind it is running, and tells
you which images have a newer digest in the registry. Unit files can be edited
from the same page; saving validates the file, reloads systemd, and restarts the
unit if you ask it to.

It is a single Python package with no third-party dependencies. It talks to
`podman`, `systemctl`, `journalctl` and the registry HTTP API directly, so it
works on a stock Debian install with podman and python3.

## Status

This is a personal tool built in collaboration with AI coding assistants —
"vibe coded", as the phrase goes. Everything described below runs on a real
host and has been exercised there, but it has not had a formal code review, a
security audit, or long production use. Read it before you trust it with units
that matter.

It is provided as is, without warranty of any kind, express or implied,
including any warranty of merchantability or fitness for a particular purpose.
You are responsible for what it changes on your host. It makes a backup before
editing a unit, but keep your own backups as well.

## What it does

- Discovers `.container`, `.kube`, `.pod`, `.network`, `.volume`, `.build`,
  `.image` and `.socket` files in the normal quadlet directories.
- Shows the systemd state and the matching container for each unit.
- Compares the local image digest with the registry digest for the tag, so an
  update is detected even when the tag has not changed. Multi-arch images are
  resolved to the manifest for the local platform before comparing.
- Reads the registry's tag list as well, so a new version published under a new
  tag is found even when the old tag was left untouched (`2026.8.4` stays
  `2026.8.4` while `2026.8.7` appears beside it). Tags are sorted into patch,
  minor and major updates, and prereleases are reported without being offered.
- Rewrites `Image=` in the unit file when the update moves to a new tag, after
  backing the file up.
- Flags images that are pinned by digest, built locally (`localhost/...`), or
  not pulled yet, instead of pretending they are up to date.
- Edits unit files with validation, a backup of the previous version, and an
  automatic rollback if systemd refuses the generated unit.
- Shows the generated unit from `/run/systemd/generator`, so you can see what
  quadlet actually produced.
- Streams journal output for a unit.
- Optionally pulls a new image and restarts the unit, one at a time or all at
  once.

The CLI covers the same ground for scripting: `list`, `check`, `update`,
`logs`, `validate`, `dirs`.

## Requirements

- Debian 12 or newer (or any distribution with python 3.11+ and systemd)
- podman with quadlet support (podman 4.4+; the `podman` package on Debian 12
  backports and Debian 13 includes it)
- root, if you want to manage system units in `/etc/containers/systemd`, or to
  manage other accounts' rootless units in one instance

Rootless units work too: start the app as your user with `TETRAD_SCOPE=user`.
It then uses `systemctl --user` and looks in `~/.config/containers/systemd`.

## Install

Copy the directory to the server and run:

```sh
sudo ./install.sh
```

For a root install with default paths that manages the system units and every
account's rootless units, behind a reverse proxy:

```sh
TOKEN=$(openssl rand -hex 24)
echo "save this token: $TOKEN"
sudo ./install.sh --all-users --token "$TOKEN"
```

The service still listens on `127.0.0.1:8765`; the proxy talks to that. Do not
add `--bind 0.0.0.0` when the proxy runs on the same host.

That installs to `/opt/tetrad`, creates
`/etc/systemd/system/tetrad.service`, and starts it on
`127.0.0.1:8765`. Reach it through an SSH tunnel:

```sh
ssh -L 8765:127.0.0.1:8765 user@server
```

then open <http://127.0.0.1:8765>.

A token is required whenever the service is reachable by anyone but you. The
installer refuses a non-loopback `--bind` without one. The token is written to
`/etc/tetrad.env` (mode 600) and is not printed again, so save it:

```sh
TOKEN=$(openssl rand -hex 24)
sudo ./install.sh --bind 0.0.0.0 --token "$TOKEN"
```

Binding a public address is only needed when the proxy runs on another host.
With a proxy on the same host, leave the default loopback bind. Options:
`--system`, `--all-users`, `--user`, `--port`, `--bind`, `--token`,
`--allow-origin`, `--prefix`, `--state-dir`, `--uninstall`, `--purge`.

Nothing has to live under `/opt`:

```sh
sudo ./install.sh \
  --prefix /srv/tetrad \
  --state-dir /srv/tetrad-state
```

`--prefix` moves the program (one directory of Python and HTML) and
`--state-dir` moves backups and the update cache. The systemd unit itself stays
in `/etc/systemd/system`, which is where systemd looks for it.

The chosen paths are recorded in `/etc/tetrad.install` (or
`~/.config/tetrad.install`), so `sudo ./install.sh --uninstall` removes
a relocated install without repeating the options.

For a rootless account, run the installer as that account, without sudo:

```sh
./install.sh --user
```

That installs under `~/.local/share/tetrad`, writes
`~/.config/systemd/user/tetrad.service`, and starts it with
`systemctl --user` on `127.0.0.1:8765`. No command is installed: the unit runs
`python3 -m tetrad` from that directory. A user service stops when the account
logs out unless lingering is on:

```sh
sudo loginctl enable-linger "$USER"
```

You can also run it straight from a checkout without installing:

```sh
sudo env TETRAD_SCOPE=system TETRAD_LISTEN=127.0.0.1:8765 python3 -m tetrad
env TETRAD_SCOPE=user TETRAD_LISTEN=127.0.0.1:8765 python3 -m tetrad
```

Run that from the repository root (or from `/opt/tetrad`, or with `PYTHONPATH`
pointing at the package directory): `-m tetrad` looks for the package in the
current directory. The program takes no arguments, so the scope and the listen
address are environment variables like everything else.

## Behind a reverse proxy

Terminate TLS at the proxy and forward to `127.0.0.1:8765`. A write (POST,
PUT, DELETE) is accepted when the browser's `Origin` hostname matches the
request's `Host` hostname, so a dropped default port or an extra `:443` is
fine. If the proxy replaces `Host` with the loopback address it forwards to,
name the public address once, either with `--allow-origin` or in the env file:

```sh
sudo ./install.sh --update --allow-origin https://quadlets.example.com
# or start the server directly
TETRAD_ALLOW_ORIGIN=https://quadlets.example.com python3 -m tetrad
# or keep it in /etc/tetrad.env and restart the service
TETRAD_ALLOW_ORIGIN=https://quadlets.example.com
```

`X-Forwarded-Host` is honoured as well. The proxy must also send
`X-Forwarded-Proto`, which marks the session cookie `Secure` when the request
arrived over HTTPS.

nginx (Debian's 1.22 syntax):

```nginx
server {
    listen 80;
    server_name quadlets.example.com;
    return 301 https://$host$request_uri;
}

server {
    listen 443 ssl http2;
    server_name quadlets.example.com;

    ssl_certificate     /etc/letsencrypt/live/quadlets.example.com/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/quadlets.example.com/privkey.pem;

    client_max_body_size 2m;

    location / {
        proxy_pass http://127.0.0.1:8765;
        proxy_http_version 1.1;
        proxy_set_header Host $http_host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_read_timeout 300s;
        proxy_send_timeout 300s;
    }
}
```

Use `$http_host`, not `$host`: `$host` drops a non-default port, while the
browser's `Origin` keeps it. Only the hostname is compared, so either form is
accepted now, but `$http_host` keeps the logs accurate.
The long timeouts cover image pulls and registry checks, which can outlast the
60-second default.

Caddy does the same without the header bookkeeping:

```caddyfile
quadlets.example.com {
    reverse_proxy 127.0.0.1:8765
}
```

Serve it on a dedicated hostname, not a subpath: the API and UI use absolute
paths such as `/api/state` and do not support a path prefix.

## Updating

Copy the newer checkout to the server and run its installer with `--update`:

```sh
cd /tmp/tetrad-new
sudo ./install.sh --update          # system install
./install.sh --update --user        # rootless install
```

It reads the install manifest, keeps the program and state paths, port, bind,
token and `--all-users` setting, swaps the code, rewrites the unit, and restarts.
An installation made before 0.4.0 had a `tetrad` command in `PATH`; the update
removes it once the new service is up, because the entry point no longer accepts
the `serve` argument that command passed.
If the new version does not stay running, the previous program and unit are put
back automatically and the command exits non-zero.

`--port`, `--bind`, `--token`, `--clear-token`, `--all-users` and
`--no-all-users` can be combined with `--update` to change those settings in the
same step.

The manifest is what makes this work. An install made before the manifest
existed has none; re-run the installer once with its original options, and later
updates can use `--update`.

## Using it

The **Units** tab lists every file, grouped by account. A pod is a group: its
containers follow `Pod=`, and the volumes and networks it uses are nested
beneath it. A container outside every pod also becomes a group when it is the
only user of a volume or network, so a standalone container and its storage are
listed together. Anything shared by several pods or containers stays in its own
kind section. A green dot means the unit is active, red means failed. An amber
dot on the right means the image has an update; on a group row it means the head
or one of its members does. The account selector above the list filters it to
one account.

### Updating a pod

Pods are updated as a group. On the pod's page, **Update pod** pulls every
container image in the pod first, then restarts the pod once. If any image
cannot be pulled — missing, pinned by digest, built locally, registry error —
nothing is restarted, so the running containers stay on their current images.
Containers with `StartWithPod=false` are restarted individually after the pod
comes back.

When the registry publishes a newer tag for an image, **Update pod** moves the
pod to it: the new image is pulled, `Image=` in every affected container file is
rewritten, and the files are backed up before they are touched. The files are
only changed after every pull has succeeded, so a failed pull leaves the pod
exactly as it was.

From the shell, the same operation:

```sh
tetrad update media.pod
tetrad update media.pod --tag 2026.8.7   # force a specific tag
```

`tetrad update --all` and the **Update all** button group outdated
containers by pod, so each pod is pulled and restarted once instead of once per
container.

`podman auto-update` and `AutoUpdate=registry` still work per container; they
have no pod-level switch, so scheduled automatic updates restart members
individually. Use the pod action when the containers must switch versions
together.

### Editing a group's unit files

**Update pod** now pulls images, moves the unit files to a newer tag when the
registry has one, and restarts the pod. To change anything other than the image
tag — environment variables, ports, volumes — open a group and use the **Edit
all** tab. It appears on a pod and on a standalone container that owns storage.

It loads the group head and every file in the group into one editor, with a
file list on the left. **Save all & restart**:

1. Validates every changed file and writes nothing unless all of them pass.
2. Backs up each changed file, writes them together, and runs one
   `daemon-reload`. Files whose text did not change are skipped.
3. Checks the generated units; if systemd rejects any of them, restores every
   changed file from its backup, so the group is never left with half an edit.
4. Restarts the head once (unless it was stopped, in which case the changes
   apply on the next start).

That is the difference between the two actions: **Update pod** keeps the files
and refreshes the running images, **Edit all** changes the definitions and
applies them in one restart.

The detail page has four tabs, plus **Edit all** on a group head:

- **Overview** — image, digests, container state, ports, restart count, and the
  parsed contents of the file. The Auto-update card has an Enable/Disable button
  that adds or removes `AutoUpdate=registry` and restarts the unit so the label
  takes effect.
- **Edit** — a plain text editor with line numbers. **Validate** runs the local
  checks and the real quadlet generator against a temporary copy. **Save**
  writes the file, runs `systemctl daemon-reload`, and restarts the unit if the
  checkbox is ticked. The previous version is kept under
  `/var/lib/tetrad/backups/`.
- **Generated unit** — the file quadlet wrote to `/run/systemd/generator`.
- **Logs** — the last 300 journal lines, with a refresh button.

The **Updates** tab is the reference for what is available. Every container unit
gets a row, and the registry's tags are sorted into three sizes of change:

- **patch** stays inside the current major.minor (`2026.8.4 → 2026.8.7`,
  `1.19.0 → 1.19.1`),
- **minor** moves the minor number (`0.10.4 → 0.11.0`, `17.11-alpine →
  17.12-alpine`),
- **major** crosses the first number (`17.11-alpine → 19.0-alpine`).

The row shows one chip per size that exists, so a unit with both `0.10.6` and
`0.11.0` published shows both. Containers that share a pod are grouped under
one header with an **Update pod** button: it pulls every member image first,
then rewrites the files and restarts the pod once. The status column names the
step a click would take. **Update** pulls that tag, rewrites `Image=` in the
unit file (after a backup) and restarts the unit. A single-unit update targets
the newest tag that stays on the current major version, so a major jump only
happens when you click its chip.

Prereleases are listed for information but never offered: a `3.41.4-rc2` beside
`3.41.3` shows as "prerelease 3.41.4-rc2 — not offered". Variants are kept
apart, so an `-alpine` image is never moved to an `-omnibus` tag. When the tag
itself has not moved but the registry digest has, the row says **republished**
and the button re-pulls the same tag.

**Update all** applies every patch and minor update, one unit at a time (pods
are pulled as a group and restarted once) and leaves major updates for you to
pick from the table. The tab also shows whether `podman-auto-update.timer` is
active and can run `podman auto-update --dry-run` to see what podman itself
would do.

## Managing every account

One root instance can manage the system units and each account's rootless units
at the same time:

```sh
sudo ./install.sh --all-users
```

It picks up human accounts (uid 1000 or above, a real home directory, and either
a quadlet directory or a running user manager), reads units from each account's
`~/.config/containers/systemd`, and runs that account's commands through
`runuser -u <name> --` with `HOME` and `XDG_RUNTIME_DIR` set. `systemctl --user`
talks to that account's own manager, and `podman` sees that account's images and
storage. Unit ids in the API become `<account>:<file>`.

The search is recursive, the way Quadlet itself works, so a layout such as
`/etc/containers/systemd/authentik/authentik.container` is found. The `users`
directory under a quadlet root is treated per account: the system scope ignores
it, and each user scope reads only its own uid directory plus shared files.

Limit it to specific accounts, or add an account that is not in passwd:

```sh
sudo ./install.sh --all-users --users media,apps
sudo python3 -m tetrad serve --system --users media=/srv/media
```

An account whose user manager is not running (no login session, no lingering)
is still listed and its files can be edited, but status and start/stop are
unavailable. Enable lingering for accounts that must stay controllable:

```sh
sudo loginctl enable-linger media
```

The update check runs once per account with that account's registry credentials
(`~/.config/containers/auth.json` or `$XDG_RUNTIME_DIR/containers/auth.json`).
Backups are kept under `/var/lib/tetrad/users/<name>/`, so the same
filename in two accounts never collides.

Because the service runs as root and can edit any listed account's units, the
loopback-binding and token advice above matters more here, not less.

Pod units (`.pod`) are listed, inspected and edited like any other file in the
same account. The `.container` files that join a pod supply the images the
update checker compares.

## How update detection works

For each `Image=` reference the manager:

1. Reads the local image's digest and its `RepoDigests` with
   `podman image inspect`.
2. Asks the registry for the digest behind the tag (`GET /v2/<repo>/manifests/<tag>`)
   using the same `Accept` headers podman uses.
3. If the digests match, the image is up to date. If they differ, it looks up
   the manifest for the local OS/architecture inside the multi-arch index and
   compares that digest too. This avoids false "update available" reports when
   podman stored the platform manifest digest rather than the index digest.
4. Asks the registry for the tags it publishes (`GET /v2/<repo>/tags/list`, following
   the pagination links). Tags are the primary signal, because a registry usually
   publishes a new version under a new tag and leaves the old one in place: the
   digest for `2026.8.4` can stay valid while `2026.8.7` appears beside it.
   Tags that do not start with a number (`latest`, `edge`) are ignored, and a
   candidate must keep the current suffix, so `-alpine` never mixes with
   `-omnibus`.
5. Sorts the version-like tags by how far they move the number:
   - same number of parts, a bigger first part is **major**, a bigger second
     part is **minor**, otherwise **patch** (`2026.8.4 → 2026.8.7`);
   - more parts that extend the current number is **patch** (`1.27 → 1.27.5`);
   - fewer parts are treated as aliases or build ids (`grafana` publishes a
     `9799770991` tag) and ignored, so they are never read as a jump;
   - a single-number rolling tag (`17`) only compares against other
     single-number tags, so `17 → 18` is a major while `17 → 17.2` is ignored.

   A prerelease only counts inside the line the image runs now: `3.41.4-rc2`
   belongs to `3.41.3`, while `12.0-rc1` says nothing about `10.10.3`. It is
   reported but never offered as an update.
6. Keeps the newest tag per size, and reports the newest plain version tag
   overall as well, so the row can show that a bigger jump exists without
   pushing you onto it. The digest comparison above remains the fallback for
   non-version tags and for a tag that was republished under the same name.

Credentials are read from the usual podman auth files (`$REGISTRY_AUTH_FILE`,
`$XDG_RUNTIME_DIR/containers/auth.json`, `~/.config/containers/auth.json`,
`/run/containers/<uid>/auth.json`, `/etc/containers/auth.json`), so private
registries work if `podman login` already works on that host. A registry that
refuses the tag list (for example a mirror that only serves manifests) is not an
error: the digest comparison still gives the result.

Results are cached in `/var/lib/tetrad/updates-cache.json` for 30
minutes (`--check-ttl`). A check runs in the background on first start and
whenever you press **Check for updates**.

## CLI

```sh
tetrad list                     # table of units and their state
tetrad check                    # update check, no server
tetrad check --fail-on-updates  # exit 1 if something is outdated
tetrad update nginx.container   # pull + restart one unit
tetrad update nginx.container --tag 1.27.5   # move to a specific tag
tetrad update alice:nginx.container   # the same name in alice's account
tetrad update --all             # check first, then update what is outdated
tetrad logs nginx.container -n 100
tetrad validate nginx.container # lint + generator, no write
tetrad dirs                     # accounts, search paths, permissions
```

`check` is quiet enough for a timer or a monitoring script. Example timer:

```ini
# /etc/systemd/system/quadlet-check.service
[Unit]
Description=Check quadlet images for updates

[Service]
Type=oneshot
ExecStart=/usr/local/bin/tetrad check --fail-on-updates
```

Point `OnFailure=` at a unit that sends you mail or a notification, or run
`tetrad check --json` and parse it.

## Backups and rollback

Every save, delete and restore first copies the current file to
`/var/lib/tetrad/backups/<timestamp>/<file>`. The 20 newest sets are
kept. The Edit tab has a backup picker and a Restore button.

After a save the manager reloads systemd and checks that the unit still loads.
If the unit was healthy before the edit and systemd now reports
`LoadState=not-found` or `bad-setting`, the previous file is put back
automatically and the error is returned instead of leaving a broken unit in
place.

## Security

The process can edit root-owned unit files and restart services, so treat it
like any other root tool:

- It binds to `127.0.0.1` by default. Prefer an SSH tunnel over exposing it.
- If you bind to a public address, a token is mandatory and enforced on the API
  as well as the UI.
- Requests that change state are checked against the `Origin` header to block
  cross-site form posts, and the session cookie is `HttpOnly` and `SameSite=Strict`.
- Unit names are validated against a strict pattern and resolved inside the
  configured quadlet directories; no path from a request is used directly.
- Commands are executed without a shell.

## Troubleshooting

**"quadlet generator not found"** — the validation falls back to local checks.
Install the podman package that ships `/usr/libexec/podman/quadlet`, or pass
`--quadlet-bin`.

**Units show as `not-found`** — the file may be in a directory quadlet does not
scan, or the generated unit failed. Check `journalctl -u <name>.service` and
`systemctl status <name>.service`.

**"not authorised" / 401 from a registry** — the image is private and no
credentials were found. Run `podman login` as the same user that runs the
manager, or point `REGISTRY_AUTH_FILE` at an auth file.

**429 from Docker Hub** — anonymous pulls are rate limited per IP. Log in with
`podman login docker.io` or wait; the error is shown per unit and does not stop
the rest of the check.

**Edits are refused as "not writable"** — the file is in `/usr/share/containers/systemd`
(vendor units), `/run` (transient), or the process lacks permission. Vendor
units should be overridden by a file with the same name in `/etc/containers/systemd`.

**Rootless** — run with `--user` as the account that owns the units. The app
then uses `systemctl --user` and `journalctl --user`.

## Limitations

- Drop-in directories (`<name>.container.d/`) are detected and shown, but only
  the main file is edited.
- No support for remote podman sockets; it manages the host it runs on.
- The update check reads manifests, not image configs, so it will not tell you
  what changed inside an image — only that the digest moved.

## Development

```sh
python3 -m unittest discover -s tests        # unit tests
python3 tests/demo_server.py                 # UI against fake podman, port 8765
python3 tests/e2e_api.py http://127.0.0.1:8765

# multi-account mode with two fake users
python3 tests/demo_server.py --multi --listen 127.0.0.1:8770
python3 tests/e2e_multi.py http://127.0.0.1:8770
```

`tests/fakebin/` contains stand-ins for podman, systemctl and journalctl that
answer the same commands the app uses. They make it possible to exercise the
whole interface on a machine without podman.

## License

MIT. See [LICENSE](LICENSE).
