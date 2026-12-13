# Tetrad

A small web interface for the podman quadlet units on one host. It lists
every quadlet file, shows whether the container behind it is running, and tells
you which images have a newer digest in the registry. Unit files can be edited
from the same page, and new ones — a single unit, or a whole pod with its
containers and volumes — can be created there; saving validates the file,
reloads systemd, and restarts the unit if you ask it to.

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
- Flags images that are pinned by digest, built locally (`localhost/...`), or
  not pulled yet, instead of pretending they are up to date.
- Edits unit files with validation, a backup of the previous version, and an
  automatic rollback if systemd refuses the generated unit.
- Shows the generated unit from `/run/systemd/generator`, so you can see what
  quadlet actually produced.
- Shows the journal's last lines for a unit, on demand rather than as a stream.
- Creates a unit from a template, or a pod with its containers and its volumes,
  and shows you every generated file in the editor before any of them is
  written. A pod goes into a folder of its own, and a half-written one is
  removed again.
- Puts an update chip on the container's row (`minor → 0.11.0`) and says on its
  page which `Image=` line would move it there.
- Never changes a unit because of a registry check: it reports the update, and
  applying it is an edit of the file.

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
`--system`, `--all-users`, `--no-all-users`, `--user`, `--port`, `--bind`,
`--token`, `--clear-token`, `--allow-origin`, `--prefix`, `--state-dir`,
`--update`, `--uninstall`, `--purge`.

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
The long timeouts cover registry checks, which can outlast the 60-second
default.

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

The units list shows every file, grouped by account. A pod is a group: its
containers follow `Pod=`, and the volumes and networks it uses are nested
beneath it. A container outside every pod also becomes a group when it is the
only user of a volume or network, so a standalone container and its storage are
listed together. Anything shared by several pods or containers stays in its own
kind section. A green dot means the unit is active, red means failed. An update
shows as a chip on the right of the row — `minor → 1.31`, `major → 19`,
`republished` — and a pod row counts its members instead (`2 updates`). The
account selector above the list filters it to one account.

### Creating a unit

**New unit** takes an account, a name, a kind and a template. The template's
text lands in the same editor the Edit tab uses, so you can change it before
anything exists on disk, and **Create unit** validates it the way a save does:
the local checks plus the real quadlet generator against a temporary copy. A
file that fails is not written, and the reason appears under the button.

The file is written to the first writable quadlet directory for that account
that survives a reboot, and an existing file is refused rather than overwritten
— the editor is the way to change one that is already there. A runtime directory is never used for a new
unit: `/run/containers/systemd` and an account's own runtime directory empty on
reboot, so a unit written there would work until the next restart and then be
gone.

Every kind the form offers has a starting body of its own — a container from one
of four recipes, and one each for pods, networks, volumes, `.kube` files, image
and build definitions, and socket units — and picking a kind switches the
template to match. A value left empty is yours to fill in: `Image=` in an image
unit, `File=` in a build, `ListenStream=` in a socket.

### Creating a pod

**New pod** writes a pod, its containers and any volumes in one step. The form
takes a pod name, a folder (the pod name unless you type another), the
`PublishPort=` lines, a list of volumes and one row per container — a name, the
image it runs, and what it mounts. A volume in that list becomes
`<name>.volume` in the folder:

```ini
[Unit]
Description=Volume for photos-data

[Volume]
VolumeName=photos-data
```

A container's mount lines are written straight into `Volume=`, so
`photos-data.volume:/data:Z` uses that unit and is added to the container's
`Requires=`, while `/opt/photos:/config:Z` is a host path and stays as typed. A
mount that names a `.volume` file which is neither in the list nor already on the
host is refused before anything is generated.

**Nothing is written until you have seen it.** The form's button is *Review the
files*: it generates the set and opens it in the same tabbed editor the group
edits use, one file at a time, with each file marked `generated` or `edited`.
Change what you like, then press *Write N files*; *Back to the form* keeps your
typing. The text you see is the text written — the names still come from the
generated set, so an edited file cannot land outside the folder.

The set is written whole or not at all. Every file is validated before the
folder stays; a folder that already exists, a member without an image, a name
listed twice or a file the quadlet generator rejects removes the folder again
and says why, so a half-written pod never reaches systemd. A warning is shown
for a declared volume no container mounts as `<name>.volume:/path`, because
`Volume=<name>:/path` asks podman for a volume of its own and leaves the unit
unused.

Files go into a folder of their own because a container finds its pod by the
file beside it: `Pod=mypod.pod` is looked up in the directory the container sits
in. A directory that empties on reboot is never used — `/run/containers/systemd`
and an account's own runtime directory are refused for **New unit** and **New
pod** alike, since a unit written there works until the machine restarts and
then is simply gone.

### Updating a container or a pod

The manager reports, it does not act. When the registry has a newer tag, the
row carries a chip, the container's page names the tag and prints the `Image=`
line that would move it there, and the pod's page lists which members are
affected. Changing the tag is an edit of the unit file:

- one container — open its **Edit** tab, change the tag in `Image=`, and press
  **Save**; the unit is restarted once the file writes cleanly;
- a pod — open **Edit all** and change the members together, so they are
  validated, backed up and restarted as one.

Nothing is pulled for you. `podman` fetches the new image on the restart that
follows (or straight away with `sudo podman pull <ref>` / `podman pull --user`),
and `podman auto-update` keeps working through `AutoUpdate=registry` for the
containers that set it.

### Editing a group's unit files

To change a pod's unit files together — an image tag, environment variables,
ports, volumes — open a group and use the **Edit all** tab. It appears on a pod
and on a standalone container that owns storage.

It loads the group head and every file in the group into one editor, with a
file list on the left. **Save all & restart**:

1. Validates every changed file and writes nothing unless all of them pass.
2. Backs up each changed file, writes them together, and runs one
   `daemon-reload`. Files whose text did not change are skipped.
3. Checks the generated units; if systemd rejects any of them, restores every
   changed file from its backup, so the group is never left with half an edit.
4. Restarts the head once (unless it was stopped, in which case the changes
   apply on the next start).

**Edit** changes one file, **Edit all** changes every file in a group and
applies them in one restart.

The detail page has four tabs, plus **Edit all** on a group head:

- **Overview** — image, digests, container state, ports, restart count, and the
  parsed contents of the file. The Auto-update card reports whether the unit
  carries `AutoUpdate=registry`; setting it is an edit of the file.
- **Edit** — a plain text editor with line numbers, sized to the file it holds
  so the whole unit is on screen. **Validate** runs the local
  checks and the real quadlet generator against a temporary copy. **Save**
  writes the file, runs `systemctl daemon-reload`, and restarts the unit if the
  checkbox is ticked. The previous version is kept under
  `/var/lib/tetrad/backups/`.
- **Generated unit** — the file quadlet wrote to `/run/systemd/generator`.
- **Logs** — the last 300 journal lines, with a refresh button.

### Update chips and the detail page

The registry's tags are sorted into three sizes of change:

- **patch** stays inside the current major.minor (`2026.8.4 → 2026.8.7`,
  `1.19.0 → 1.19.1`),
- **minor** moves the minor number (`0.10.4 → 0.11.0`, `17.11-alpine →
  17.12-alpine`),
- **major** crosses the first number (`17.11-alpine → 19.0-alpine`).

A row with an update carries one chip that names the step and the tag it would
move to: `patch → 1.27.5`, `minor → 0.11.0`, `major → 19`, or `republished`
when the tag stayed and its digest moved. A pod row only says `Update!`,
coloured by the biggest step among its members, with one `member: tag` line per
member in the tooltip and the full list on the pod's page — the row stays
readable in a narrow column. A standalone container that heads a group of
storage shows its own chip, because that head is the unit carrying the image.
Rows that are up to date, not pulled, pinned, built locally or in error carry no
chip; the detail page still states why.

A container whose `Pod=` names a pod that is not in the same set of files is
still listed on its own, so nothing disappears from the list while its update
counts in the summary. The **Updates** button beside the filter box, and the
updates number in the summary bar, narrow the list to the units that need a
pull. The **Running** number does the same for state: it cycles every unit, the
ones that are up and the ones that are not, and it counts what the list is
showing, so the number and the rows always agree. What counts is a container or
a pod; a volume or a network is a storage definition, and one left inactive is
not a service that is down. The **Failed** number narrows the list to the units
that failed, the ones that gave up after a bad exit included, and the two state
filters step aside for each other: a failed unit is never running, so leaving
both on would empty the list. A unit that exits non-zero and gives up after its
restarts is counted as failed rather than merely inactive, because systemd
leaves it `inactive` once it has hit the restart limit, and a crash should not
read as a tidy stop.

A pod's own page lists its containers with the same chips, so a pod row is never
the end of the trail. The list is a column of names, so the divider beside it
can be dragged to fit the longest one, and double-clicking the divider puts it
back; the width is remembered.

The interface is dark by default and has a light theme for a bright room; the
button in the top bar switches and remembers the choice, and a first visit
follows the operating system. Both themes are drawn from the same colour tokens,
so they stay in step.

The chip is a label, not a button: clicking it selects the unit as usual. The
recommended step is the newest tag that stays on the current major version, and
the unit's page prints the `Image=` line that reaches it. A bigger jump is a
tag you type yourself, which is how a major move stays a decision rather than a
side effect. A digest-only change keeps the tag and needs no edit at all: the
next pull picks up the new digest.

Prereleases are reported but never offered, and variants are kept apart, so an
`-alpine` image is never moved to an `-omnibus` tag.

There is no bulk update, and no update button: the file is the interface.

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

Limit it to specific accounts, or add an account that is not in passwd, with
`TETRAD_USERS` — in `/etc/tetrad.env` followed by a restart, or for a one-off
run:

```sh
# /etc/tetrad.env, then: sudo systemctl restart tetrad
TETRAD_USERS=media,apps

# or one run from a checkout
sudo env TETRAD_SCOPE=system TETRAD_USERS=media=/srv/media python3 -m tetrad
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
minutes (`TETRAD_CHECK_TTL`). A check runs in the background on first start and
whenever you press **Check for updates**.

## Configuration

There is no command-line interface. `python3 -m tetrad` starts the server and
takes no arguments; anything else exits 2 with a one-line reminder. Every
setting is a `TETRAD_*` environment variable. On an installed host the
installer writes the generated values into the unit's `Environment=` lines and
keeps the token, plus anything you want to override, in `/etc/tetrad.env`.

| Variable | Meaning | Default |
| --- | --- | --- |
| `TETRAD_SCOPE` | `system`, `user` or `auto` | `auto` (root = system, otherwise user) |
| `TETRAD_QUADLET_DIRS` | search path, split on the system path separator (`:`) | per scope |
| `TETRAD_STATE_DIR` | backups and update cache | `/var/lib/tetrad` or `~/.local/state/tetrad` |
| `TETRAD_LISTEN` | `host:port`, an IPv6 address in brackets | `127.0.0.1:8765` |
| `TETRAD_TOKEN` | access token | empty |
| `TETRAD_ALLOW_ORIGIN` | extra origins, comma separated | empty |
| `TETRAD_PODMAN` | podman command prefix | `podman` |
| `TETRAD_SYSTEMCTL` | systemctl command prefix | `systemctl` |
| `TETRAD_JOURNALCTL` | journalctl command prefix | `journalctl` |
| `TETRAD_QUADLET_BIN` | path to the quadlet generator | auto-detected |
| `TETRAD_INSECURE_REGISTRY` | registries, comma separated | empty |
| `TETRAD_CHECK_TTL` | seconds an update check stays fresh | `1800` |
| `TETRAD_READ_ONLY` | `1` disables every write | `0` |
| `TETRAD_ALL_USERS` | `1` adds every account | `0` |
| `TETRAD_USERS` | `name` or `name=/home/path`, comma separated | empty |
| `TETRAD_USER_RUNNER` | prefix for running a command as a user | `runuser -u` |
| `TETRAD_BACKUP_KEEP` | backup sets retained | `100` |

`TETRAD_LISTEN` accepts `127.0.0.1:8765`, `:8765`, `8765` (loopback) and
`[::1]:8765`. An IPv6 address without brackets is refused rather than guessed
at. A command prefix is split the way a shell would split it, so
`TETRAD_PODMAN='"/opt/podman bin/podman"'` works. A malformed value stops the
server with `error: …` and exit code 2 instead of a traceback, so the journal
or `systemctl status tetrad` names the variable that is wrong.

systemd's `EnvironmentFile=` values override `Environment=` values in the unit,
so the installer writes its generated settings into the unit and leaves the
token in `/etc/tetrad.env`. That also means an env-file `TETRAD_ALLOW_ORIGIN`
wins over `--allow-origin` on the installer command line: set a setting in one
place or the other, not both.

## Backups and rollback

Every save, delete and restore first copies the current file to
`/var/lib/tetrad/backups/<timestamp>/<file>`. The 100 newest sets are kept
(`TETRAD_BACKUP_KEEP`); the set just written always survives, whatever the
number. The Edit tab has a backup picker and a Restore button.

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
- Unit files are shown exactly as they are, `Environment=` values included.
  Secrets kept inline in a unit are therefore visible to anyone who reaches the
  page, so put them in an `EnvironmentFile=` that only root can read, or in a
  secret store, and keep the interface on loopback or a VPN.

## Troubleshooting

**"quadlet generator not found"** — the validation falls back to local checks.
Install the podman package that ships `/usr/libexec/podman/quadlet`, or set
`TETRAD_QUADLET_BIN`.

**Units show as `not-found`** — the file may be in a directory quadlet does not
scan, or the generated unit failed. Check `journalctl -u <name>.service` and
`systemctl status <name>.service`.

**"not authorised" / 401 from a registry** — the image is private and no
credentials were found. Run `podman login` as the same user that runs the
manager, or point `REGISTRY_AUTH_FILE` at an auth file.

**429 from Docker Hub** — anonymous tag queries are rate limited per IP. Point
the check at credentials with `podman login docker.io` or wait; the error is
shown per unit and does not stop the rest of the check.

**Edits are refused as "not writable"** — the file is in `/usr/share/containers/systemd`
(vendor units), `/run` (transient), or the process lacks permission. Vendor
units should be overridden by a file with the same name in `/etc/containers/systemd`.

**"the only writable quadlet directory is a runtime one"** — the account has
nothing under `~/.config/containers/systemd`, only the directory podman clears on
logout. Create that one and the new unit has somewhere to live.

**Rootless** — start the app as the account that owns the units with
`TETRAD_SCOPE=user`. It then uses `systemctl --user` and `journalctl --user`.

## Limitations

- Drop-in directories (`<name>.container.d/`) are detected and shown, but only
  the main file is edited.
- `.socket` files are listed, edited and created like the rest, but quadlet
  generates nothing from them: a socket unit is a systemd unit and belongs in
  `/etc/systemd/system`, so one that sits in a quadlet directory is inert.
- No support for remote podman sockets; it manages the host it runs on.
- The update check reads manifests, not image configs, so it will not tell you
  what changed inside an image — only that the digest moved.
- Updates are per unit. There is no "update all", and no command to script one:
  a scheduled or bulk update is something you would run yourself.
- Nothing reports the state of `podman-auto-update.timer` and there is no
  `podman auto-update --dry-run` panel. The Auto-update card reads
  `AutoUpdate=` from the file and cannot set it.
- A pod-wide update stays on the recommended tag; a member's major version is
  applied from that member's page.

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
whole interface on a machine without podman. The demo script takes `--listen`
and `--multi`; the product it starts takes no arguments and is configured
through `TETRAD_*` variables, which the script sets for it.

## License

MIT. See [LICENSE](LICENSE).
