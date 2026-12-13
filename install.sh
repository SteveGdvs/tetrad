#!/usr/bin/env bash
# Install, update or remove Tetrad on a Debian/Ubuntu host.
#
#   sudo ./install.sh                 # system units, 127.0.0.1:8765
#   sudo ./install.sh --all-users     # system units plus every account's units
#   ./install.sh --user               # rootless units of the current user
#   sudo ./install.sh --update        # replace the program, keep settings
#   sudo ./install.sh --uninstall     # stop and remove, keep backups
#
# The system service runs as root because it edits /etc/containers/systemd and
# calls systemctl for system units. A --user install writes a systemd user unit
# instead, so each account on the host can run its own instance.
#
# The service is started with `python3 -m tetrad`; there is no installed
# command. Settings live in the unit's Environment= lines and in the env file.
set -euo pipefail

MODE=system
PREFIX=""
UNIT=""
STATE=""
LEGACY_BIN=""
ENVFILE=""
MANIFEST=""
MANIFEST_MODE=""
PORT=8765
TOKEN=""
BIND=127.0.0.1
ALLOW_ORIGINS=""
PURGE=0
UNINSTALL=0
UPDATE=0
ALL_USERS=0
PREFIX_SET=0
STATE_SET=0
PORT_SET=0
BIND_SET=0
TOKEN_SET=0
ALLOW_SET=0
ALL_USERS_SET=0

usage() {
  sed -n '2,/^set -euo/p' "$0" | sed '$d' | sed 's/^# \{0,1\}//'
  cat <<'EOF'

Options:
  --system           manage system units in /etc/containers/systemd (default)
  --all-users        also manage every account's rootless units (system mode)
  --no-all-users     turn that off again on --update
  --user             manage the current user's rootless units
  --port PORT        port to listen on (default 8765)
  --bind ADDRESS     address to bind (default 127.0.0.1; needs a token if public)
  --token TOKEN      require this token to sign in
  --allow-origin URL accept writes from this origin too (use it when a proxy
                     rewrites Host; repeatable, or set
                     TETRAD_ALLOW_ORIGIN in the env file)
  --clear-token      remove a token configured earlier
  --prefix DIR       program directory (default /opt/tetrad, or
                     ~/.local/share/tetrad for --user)
  --state-dir DIR    backups and update cache (default /var/lib/tetrad,
                     or ~/.local/state/tetrad for --user)
  --update           install the tree you are running this from over the
                     existing installation, keeping its paths and settings
  --uninstall        stop and remove the service and program files
  --purge            with --uninstall, also delete backups and the update cache
EOF
}

while [ $# -gt 0 ]; do
  case "$1" in
    --system) MODE=system; shift ;;
    --all-users) ALL_USERS=1; ALL_USERS_SET=1; shift ;;
    --no-all-users) ALL_USERS=0; ALL_USERS_SET=1; shift ;;
    --user) MODE=user; shift ;;
    --port) PORT="$2"; PORT_SET=1; shift 2 ;;
    --bind) BIND="$2"; BIND_SET=1; shift 2 ;;
    --token) TOKEN="$2"; TOKEN_SET=1; shift 2 ;;
    --allow-origin) ALLOW_ORIGINS="${ALLOW_ORIGINS:+$ALLOW_ORIGINS }$2"; ALLOW_SET=1; shift 2 ;;
    --clear-token) TOKEN=""; TOKEN_SET=1; shift ;;
    --prefix) PREFIX="$2"; PREFIX_SET=1; shift 2 ;;
    --state-dir) STATE="$2"; STATE_SET=1; shift 2 ;;
    --update) UPDATE=1; shift ;;
    --uninstall) UNINSTALL=1; shift ;;
    --purge) PURGE=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "unknown option: $1" >&2; usage; exit 2 ;;
  esac
done

if [ "$PURGE" -eq 1 ] && [ "$UNINSTALL" -eq 0 ]; then
  echo "--purge only applies together with --uninstall" >&2
  exit 2
fi

if [ "$MODE" = "user" ] && [ "$ALL_USERS" -eq 1 ]; then
  echo "--all-users is a system-mode option; it needs root to read other homes" >&2
  exit 1
fi

if [ "$MODE" = "user" ]; then
  if [ "$(id -u)" -eq 0 ]; then
    echo "run --user as the account that owns the units, not as root" >&2
    exit 1
  fi
  PREFIX=${PREFIX:-${XDG_DATA_HOME:-$HOME/.local/share}/tetrad}
  STATE=${STATE:-${XDG_STATE_HOME:-$HOME/.local/state}/tetrad}
  UNIT=${UNIT:-${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user/tetrad.service}
  ENVFILE=${XDG_CONFIG_HOME:-$HOME/.config}/tetrad.env
  MANIFEST=${XDG_CONFIG_HOME:-$HOME/.config}/tetrad.install
  SYSTEMCTL=(systemctl --user)
  WANTED_BY=default.target
else
  if [ "$(id -u)" -ne 0 ]; then
    echo "run this with sudo, or use --user for rootless units" >&2
    exit 1
  fi
  PREFIX=${PREFIX:-/opt/tetrad}
  STATE=${STATE:-/var/lib/tetrad}
  UNIT=${UNIT:-/etc/systemd/system/tetrad.service}
  ENVFILE=/etc/tetrad.env
  MANIFEST=/etc/tetrad.install
  SYSTEMCTL=(systemctl)
  WANTED_BY=multi-user.target
fi

# Values recorded by the last install win over defaults, but explicit options
# on this command win over the manifest. An installation made before 0.4.0
# recorded the wrapper it wrote in BIN=; that path is read here so the wrapper
# can be removed, and it is never written again.
load_manifest() {
  [ -f "$MANIFEST" ] || return 0
  while IFS='=' read -r key value; do
    value=${value%$'\r'}
    # A manifest written by an earlier version kept the quoting it used in the
    # unit file, so PREFIX="/opt/tetrad" arrives with the quotes attached.
    # systemd takes those literally, so drop one matching pair here.
    case "$value" in
      \"*\") value=${value#\"}; value=${value%\"} ;;
    esac
    case "$key" in
      PREFIX) if [ "$PREFIX_SET" -eq 0 ]; then PREFIX="$value"; fi ;;
      STATE) if [ "$STATE_SET" -eq 0 ]; then STATE="$value"; fi ;;
      BIN) LEGACY_BIN="$value" ;;
      ENVFILE) if [ -n "$value" ]; then ENVFILE="$value"; fi ;;
      UNIT) if [ -n "$value" ]; then UNIT="$value"; fi ;;
      PORT) if [ "$PORT_SET" -eq 0 ]; then PORT="$value"; fi ;;
      BIND) if [ "$BIND_SET" -eq 0 ]; then BIND="$value"; fi ;;
      ALLOW_ORIGINS) if [ "$ALLOW_SET" -eq 0 ]; then ALLOW_ORIGINS="$value"; fi ;;
      ALL_USERS) if [ "$ALL_USERS_SET" -eq 0 ]; then ALL_USERS="$value"; fi ;;
      MODE) MANIFEST_MODE="$value" ;;
    esac
  done < "$MANIFEST"
}

remove_install() {
  # unit prefix legacy_bin envfile manifest state label
  local unit=$1 prefix=$2 legacy_bin=$3 envfile=$4 manifest=$5 state=$6 label=$7
  local name
  name=$(basename "$unit")
  "${SYSTEMCTL[@]}" disable --now "$name" 2>/dev/null || true
  rm -f "$unit"
  "${SYSTEMCTL[@]}" daemon-reload 2>/dev/null || true
  rm -rf "$prefix"
  rm -f "$envfile" "$manifest"
  if [ -n "$legacy_bin" ]; then
    rm -f "$legacy_bin"
  fi
  if [ "$PURGE" -eq 1 ]; then
    rm -rf "$state"
    echo "$label removed, including $state."
  else
    echo "$label removed. Backups are kept in $state/backups."
  fi
  if "${SYSTEMCTL[@]}" is-active --quiet "$name" 2>/dev/null; then
    echo "warning: $name is still running; stop it with '${SYSTEMCTL[*]} stop $name'." >&2
  fi
}

if [ "$UNINSTALL" -eq 1 ]; then
  load_manifest
  if [ -f "$UNIT" ] || [ -d "$PREFIX" ] || [ -f "$MANIFEST" ] \
     || { [ -n "$LEGACY_BIN" ] && [ -f "$LEGACY_BIN" ]; }; then
    remove_install "$UNIT" "$PREFIX" "$LEGACY_BIN" "$ENVFILE" "$MANIFEST" "$STATE" "Tetrad"
  else
    echo "Nothing to remove: no install found at $UNIT or $MANIFEST." >&2
  fi
  exit 0
fi

if [ "$UPDATE" -eq 1 ] && [ ! -f "$MANIFEST" ]; then
  echo "No installation found at $MANIFEST." >&2
  echo "Run ./install.sh without --update to install first." >&2
  exit 1
fi

load_manifest

if [ -n "$MANIFEST_MODE" ] && [ "$MANIFEST_MODE" != "$MODE" ]; then
  echo "This host has a $MANIFEST_MODE installation; add --$MANIFEST_MODE." >&2
  exit 1
fi

# systemd does not unquote path settings, so a directory with a space cannot be
# written into the unit at all. Say so now instead of failing at daemon-reload.
for path in "$PREFIX" "$STATE" "$UNIT"; do
  case "$path" in
    *[[:space:]]*)
      echo "cannot use a path with whitespace: $path" >&2
      echo "systemd does not unquote WorkingDirectory=, so the unit would not load." >&2
      exit 1
      ;;
    *\"*)
      echo "cannot use a path containing a double quote: $path" >&2
      echo "systemd does not unquote WorkingDirectory=, so the quote would become part of the path." >&2
      exit 1
      ;;
  esac
done

if ! command -v python3 >/dev/null 2>&1; then
  echo "python3 is required (apt install python3)" >&2
  exit 1
fi

if ! python3 -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)'; then
  echo "python 3.11 or newer is required" >&2
  exit 1
fi

PYTHON_BIN=$(command -v python3)

HERE=$(cd "$(dirname "$0")" && pwd)
if [ ! -d "$HERE/tetrad" ]; then
  echo "run install.sh from the repository root" >&2
  exit 1
fi

if [ "$BIND" != "127.0.0.1" ] && [ "$BIND" != "::1" ] && [ "$BIND" != "localhost" ] \
   && [ -z "$TOKEN" ] && [ ! -f "$ENVFILE" ]; then
  echo "refusing to install on $BIND without --token" >&2
  exit 1
fi

# A copy made on Windows carries CRLF. Python reads that happily, so the program
# runs, but an anchored match does not: sed's end-of-line never matches a line
# ending in CR, which is how an update reported "unknown -> unknown" while
# everything else worked. The CR is dropped before the line is matched.
read_version() {
  [ -f "$1/tetrad/__init__.py" ] || return 0
  tr -d '\r' <"$1/tetrad/__init__.py" | sed -n 's/^__version__ = "\([^"]*\)".*/\1/p' | head -n1
}

# The staged tree is what systemd and the next update will read, so it is
# written without CR. A unit file with Windows line endings fails in ways that
# point at the wrong line, and a $ anchor in this script cannot see past it.
normalise_tree() {
  find "$1" -type f \( -name '*.py' -o -name '*.html' -o -name '*.md' -o -name '*.sh' \) \
    -exec sed -i 's/\r$//' {} +
}

OLD_VERSION=$(read_version "$PREFIX" || true)
NEW_VERSION=$(read_version "$HERE" || true)

# Stage the new program next to the old one, then swap. The old copy is kept
# until the service has started successfully.
NEW_DIR="$PREFIX/tetrad.new"
OLD_DIR="$PREFIX/tetrad.old"
install -d -m 0755 "$PREFIX"
rm -rf "$NEW_DIR" "$OLD_DIR"
cp -r "$HERE/tetrad" "$NEW_DIR"
if [ -f "$HERE/README.md" ]; then
  cp "$HERE/README.md" "$PREFIX/README.md"
fi
find "$NEW_DIR" -name '__pycache__' -type d -prune -exec rm -rf {} +
if grep -rIq $'\r' "$NEW_DIR" 2>/dev/null; then
  echo "note: the copied files carry Windows line endings; converting them" >&2
fi
normalise_tree "$NEW_DIR"
if [ -f "$PREFIX/README.md" ]; then
  sed -i 's/\r$//' "$PREFIX/README.md"
fi
chmod -R a+rX "$NEW_DIR"
HAD_OLD=0
if [ -d "$PREFIX/tetrad" ]; then
  mv "$PREFIX/tetrad" "$OLD_DIR"
  HAD_OLD=1
fi
mv "$NEW_DIR" "$PREFIX/tetrad"

install -d -m 0700 "$STATE"
install -d -m 0755 "$(dirname "$UNIT")"

if [ "$TOKEN_SET" -eq 1 ]; then
  if [ -n "$TOKEN" ]; then
    install -m 0600 /dev/null "$ENVFILE"
    printf 'TETRAD_TOKEN=%s\n' "$TOKEN" >"$ENVFILE"
  else
    rm -f "$ENVFILE"
  fi
fi
# The line is written whether or not the file exists now: with the optional-file
# dash, a token added later is read, and one removed later does not break the
# unit. Emitting it only when the file happened to exist makes both cases depend
# on how the first install was run.
ENVLINE="EnvironmentFile=-$ENVFILE"

if [ -f "$UNIT" ]; then
  cp -f "$UNIT" "$UNIT.tetrad-old"
fi

# The unit is the setting surface: each generated value becomes an
# Environment= line, where systemd parses quotes itself so a state path with
# spaces still reads as one value. Path settings are the opposite: systemd does
# not unquote them, so WorkingDirectory="/opt/tetrad" is a dead unit (the quotes
# become part of the path). Paths therefore stay bare, which also means a
# prefix cannot contain spaces; the check above refuses one.
TETRAD_SCOPE_VALUE=$([ "$MODE" = "user" ] && echo user || echo system)
case "$BIND" in
  \[*\]) LISTEN="$BIND:$PORT" ;;
  *:*)   LISTEN="[$BIND]:$PORT" ;;
  *)     LISTEN="$BIND:$PORT" ;;
esac
ALLOW_CSV=$(printf '%s' "$ALLOW_ORIGINS" | tr ' ' ',')
if [ -n "$ALLOW_CSV" ]; then
  ALLOW_LINE="Environment=\"TETRAD_ALLOW_ORIGIN=$ALLOW_CSV\""
else
  ALLOW_LINE=""
fi

cat >"$UNIT" <<EOF
[Unit]
Description=Tetrad
Documentation="file://$PREFIX/README.md"
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=$PREFIX
Environment=PYTHONUNBUFFERED=1
Environment="TETRAD_SCOPE=$TETRAD_SCOPE_VALUE"
Environment="TETRAD_STATE_DIR=$STATE"
Environment="TETRAD_LISTEN=$LISTEN"
Environment="TETRAD_ALL_USERS=$ALL_USERS"
$ALLOW_LINE
$ENVLINE
ExecStart="$PYTHON_BIN" -m tetrad
Restart=on-failure
RestartSec=2
# The manager writes quadlet files and restarts units, so it cannot run with a
# read-only filesystem view.

[Install]
WantedBy=$WANTED_BY
EOF

rollback() {
  if [ "$HAD_OLD" -eq 1 ] && [ -d "$OLD_DIR" ]; then
    rm -rf "$PREFIX/tetrad"
    mv "$OLD_DIR" "$PREFIX/tetrad"
  fi
  if [ -f "$UNIT.tetrad-old" ]; then
    mv -f "$UNIT.tetrad-old" "$UNIT"
  elif [ "$HAD_OLD" -eq 0 ]; then
    # A first install that fails must not leave an enabled unit behind:
    # systemd would keep trying to start a service nobody has configured.
    # Disable first, while the [Install] section is still there to read.
    "${SYSTEMCTL[@]}" disable tetrad.service >/dev/null 2>&1 || true
    rm -f "$UNIT"
  fi
  "${SYSTEMCTL[@]}" daemon-reload 2>/dev/null || true
  "${SYSTEMCTL[@]}" restart tetrad.service 2>/dev/null || true
  if [ "$HAD_OLD" -eq 1 ]; then
    echo "previous version restored" >&2
  else
    echo "installation did not complete" >&2
    echo "the program files are at $PREFIX; nothing was enabled" >&2
  fi
}

# systemd is the only honest judge of the unit it will read, so let it check the
# file before anything is activated. A quoted path setting is the failure this
# catches: it looks fine to a shell and kills the unit at load time.
if grep -qE '^(WorkingDirectory|ReadWritePaths|RuntimeDirectory|StateDirectory|User|Group|EnvironmentFile)=.*"' "$UNIT"; then
  echo "internal error: a quoted path setting in $UNIT" >&2
  rollback
  exit 1
fi
if command -v systemd-analyze >/dev/null 2>&1; then
  if ! ANALYZE=$(systemd-analyze verify "$UNIT" 2>&1); then
    printf '%s\n' "$ANALYZE" >&2
    echo "systemd refuses the generated unit; the previous state was kept" >&2
    rollback
    exit 1
  fi
fi

if [ "$UPDATE" -eq 1 ]; then
  echo "Updating ${OLD_VERSION:-unknown} -> ${NEW_VERSION:-unknown}"
fi

if ! "${SYSTEMCTL[@]}" daemon-reload; then
  rollback
  exit 1
fi
if ! "${SYSTEMCTL[@]}" enable tetrad.service; then
  rollback
  exit 1
fi
if ! "${SYSTEMCTL[@]}" restart tetrad.service; then
  # Show what systemd thinks is wrong instead of leaving a bare failure.
  { "${SYSTEMCTL[@]}" status tetrad.service --no-pager -l 2>&1 | head -n 12 >&2; } || true
  rollback
  exit 1
fi

sleep 2
if ! "${SYSTEMCTL[@]}" is-active --quiet tetrad.service; then
  echo "the new version did not stay running" >&2
  rollback
  exit 1
fi

rm -rf "$OLD_DIR"
rm -f "$UNIT.tetrad-old"

# The wrapper an older version installed called `tetrad serve`, which the new
# entry point refuses. It goes only now that the new service is up, so a
# rollback still has a working command.
if [ -n "$LEGACY_BIN" ] && [ -f "$LEGACY_BIN" ]; then
  rm -f "$LEGACY_BIN"
fi

install -d -m 0755 "$(dirname "$MANIFEST")"
cat >"$MANIFEST" <<EOF
MODE=$MODE
PREFIX=$PREFIX
STATE=$STATE
ENVFILE=$ENVFILE
UNIT=$UNIT
PORT=$PORT
BIND=$BIND
ALLOW_ORIGINS=$ALLOW_ORIGINS
ALL_USERS=$ALL_USERS
EOF
chmod 0600 "$MANIFEST"

echo
if [ "$UPDATE" -eq 1 ]; then
  echo "Tetrad updated to ${NEW_VERSION:-the new version} on http://$BIND:$PORT"
else
  echo "Tetrad is running on http://$BIND:$PORT"
fi
if [ "$ALL_USERS" -eq 1 ]; then
  echo "Managing system units and every account's rootless units."
fi
if [ "$BIND" = "127.0.0.1" ]; then
  echo "From your laptop:  ssh -L $PORT:127.0.0.1:$PORT $(whoami)@$(hostname)"
  echo "Then open:         http://127.0.0.1:$PORT"
fi
if [ "$MODE" = "user" ]; then
  LINGER=$(loginctl show-user "$(id -un)" -p Linger 2>/dev/null | cut -d= -f2 || true)
  if [ "$LINGER" != "yes" ]; then
    echo "note: this user service stops when you log out."
    echo "      run 'sudo loginctl enable-linger $(id -un)' to keep it running."
  fi
fi
echo "Settings:          $UNIT, plus overrides in $ENVFILE"
echo "Logs:              ${SYSTEMCTL[*]} status tetrad -n 50"
