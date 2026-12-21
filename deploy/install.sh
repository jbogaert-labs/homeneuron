#!/usr/bin/env bash
# Lokale AI installer. Run as root from an unpacked release bundle:
#   sudo ./deploy/install.sh            # new install or update to this bundle
#   sudo ./deploy/install.sh --terug    # roll back to the previous version (alias: --rollback)
#   sudo ./deploy/install.sh --port 8095 --managed-by clusterforge
#   sudo ./deploy/install.sh --set LAI_OIDC_ISSUER=https://... --set LAI_PUBLIC_URL=https://...
#   sudo ./deploy/install.sh --no-firewall          # leave ufw alone (e.g. when ClusterForge manages it)
#   sudo ./deploy/install.sh --with-ollama          # also install Ollama (official installer, needs internet)
#   sudo ./deploy/install.sh --allow-from 192.168.1.0/24,10.0.0.5  # ufw: who may reach the web port (default: private ranges)
#   sudo ./deploy/install.sh --admin-user jonas     # name of the first admin (new installs only; asked when interactive, else admin)
#   sudo ./deploy/install.sh --verwijder [--purge]  # remove (alias --uninstall); --purge also deletes data
#   sudo ./deploy/install.sh --lang nl              # messages in Dutch (alias --taal; default follows LAI_LANG/LANG)
# Lost MFA or password: sudo -u lokaleai /opt/lokale-ai/current/venv/bin/lokale-ai admin reset-mfa USER
# Works offline: all Python wheels ship in wheels/. Does not touch Ollama or other services.
set -euo pipefail

PREFIX=/opt/lokale-ai
DATA=/var/lib/lokale-ai
ENVF=/etc/lokale-ai.env
SVC_USER=lokaleai
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PORT=""
MANAGED=""
ACTION=install
FIREWALL=1
PURGE=0
ADMIN_USER=""
WITH_OLLAMA=0
ALLOW_FROM="10.0.0.0/8,172.16.0.0/12,192.168.0.0/16"
SETS=()
# Language of the messages: --lang/--taal, else LAI_LANG, else the locale (nl_* -> Dutch), else English.
LNG="${LAI_LANG:-${LC_ALL:-${LC_MESSAGES:-${LANG:-en}}}}"
t() { if [[ ${LNG,,} == nl* ]]; then printf '%s' "$2"; else printf '%s' "$1"; fi; }
for ((i = 1; i <= $#; i++)); do
  case "${!i}" in --lang|--taal) j=$((i + 1)); LNG="${!j:-en}" ;; esac
done

while [[ $# -gt 0 ]]; do
  case "$1" in
    --terug|--rollback) ACTION=rollback ;;
    --port) PORT="$2"; shift ;;
    --managed-by) MANAGED="$2"; shift ;;
    --set) SETS+=("$2"); shift ;;
    --no-firewall) FIREWALL=0 ;;
    --admin-user) ADMIN_USER="$2"; shift ;;
    --allow-from) ALLOW_FROM="$2"; shift ;;
    --with-ollama) WITH_OLLAMA=1 ;;
    --verwijder|--uninstall) ACTION=uninstall ;;
    --purge) PURGE=1 ;;
    --lang|--taal) shift ;;
    -h|--help)
      if [[ ${LNG,,} == nl* ]]; then
        cat <<'HELP'
Lokale AI installer. Voer uit als root vanuit een uitgepakte release-bundel:
  sudo ./deploy/install.sh            # nieuwe installatie of update naar deze bundel
  sudo ./deploy/install.sh --terug    # terug naar de vorige versie (alias: --rollback)
  sudo ./deploy/install.sh --port 8095 --managed-by clusterforge
  sudo ./deploy/install.sh --set LAI_OIDC_ISSUER=https://... --set LAI_PUBLIC_URL=https://...
  sudo ./deploy/install.sh --no-firewall          # ufw niet aanraken (bv. als ClusterForge het beheert)
  sudo ./deploy/install.sh --with-ollama          # ook Ollama installeren (officiële installer, internet nodig)
  sudo ./deploy/install.sh --allow-from 192.168.1.0/24,10.0.0.5  # ufw: wie de webpoort mag bereiken (standaard: privébereiken)
  sudo ./deploy/install.sh --admin-user jonas     # naam van de eerste beheerder (alleen nieuwe installaties; gevraagd als interactief, anders admin)
  sudo ./deploy/install.sh --verwijder [--purge]  # verwijderen (alias --uninstall); --purge wist ook de data
  sudo ./deploy/install.sh --lang en              # meldingen in het Engels (alias --taal; standaard volgt LAI_LANG/LANG)
MFA of wachtwoord kwijt: sudo -u lokaleai /opt/lokale-ai/current/venv/bin/lokale-ai admin reset-mfa GEBRUIKER
Werkt offline: alle Python-wheels zitten in wheels/. Raakt Ollama en andere diensten niet aan.
HELP
      else
        sed -n '2,14p' "$0" | sed 's/^# \{0,1\}//'
      fi
      exit 0 ;;
    *) echo "$(t "Unknown option" "Onbekende optie"): $1" >&2; exit 2 ;;
  esac
  shift
done

say() { printf '\033[1;34m[lokale-ai]\033[0m %s\n' "$*"; }
die() { printf '\033[1;31m[lokale-ai]\033[0m %s\n' "$*" >&2; exit 1; }
[[ $EUID -eq 0 ]] || die "$(t "Run as root." "Voer uit als root.")"

env_get() { grep -E "^$1=" "$ENVF" 2>/dev/null | tail -1 | cut -d= -f2-; }

health() {
  local port host
  port="$(env_get LAI_PORT)"
  host="$(env_get LAI_HOST)"
  # 0.0.0.0 / :: listen everywhere: test on this machine; a specific address is tested on that address.
  case "$host" in ""|0.0.0.0|::|"[::]") host=127.0.0.1 ;; *:*) host="[$host]" ;; esac
  for _ in $(seq 1 30); do
    if curl -fsS "http://${host}:${port:-8095}/healthz" >/dev/null 2>&1; then return 0; fi
    sleep 1
  done
  return 1
}

port_busy() {
  # Something other than Lokale AI already listens on the port.
  systemctl is-active --quiet lokale-ai.service 2>/dev/null && return 1
  if command -v ss >/dev/null; then grep -q . <<<"$(ss -Hltn "sport = :$1" 2>/dev/null)"; return $?; fi
  return 1
}

start_service() {
  systemctl daemon-reload
  systemctl enable lokale-ai.service lokale-ai-update.path lokale-ai-helper.service >/dev/null 2>&1 || true
  # The helper is optional for the web app: if it does not start, only service actions are unavailable.
  systemctl restart lokale-ai-helper.service || say "$(t "Warning: lokale-ai-helper did not start (service actions unavailable)." "Let op: lokale-ai-helper startte niet (acties op diensten niet beschikbaar).")"
  systemctl restart lokale-ai.service
  systemctl restart lokale-ai-update.path || true
  if ! health; then
    # Some containers (unprivileged LXC without nesting) refuse parts of the systemd sandbox. Relax only the
    # kind that was refused: mount namespaces (226/NAMESPACE) or seccomp. The rest stays on.
    local st
    st="$(systemctl status lokale-ai.service 2>/dev/null || true)"
    if grep -qE "226/NAMESPACE|/SECCOMP|/ADDRESS_FAMILIES" <<<"$st"; then
      say "$(t "Container refuses part of the sandbox; relaxing only that part (drop-in)." "Container weigert een deel van de sandbox; alleen dat deel wordt versoepeld (drop-in).")"
      mkdir -p /etc/systemd/system/lokale-ai.service.d
      {
        echo "[Service]"
        if grep -q "226/NAMESPACE" <<<"$st"; then
          printf '%s\n' ProtectSystem=no ProtectHome=no PrivateTmp=no ProtectKernelTunables=no ProtectKernelModules=no \
            ProtectControlGroups=no ProtectHostname=no ProtectKernelLogs=no
        fi
        if grep -qE "/SECCOMP|/ADDRESS_FAMILIES" <<<"$st"; then
          printf '%s\n' SystemCallFilter= RestrictAddressFamilies= RestrictNamespaces=no RestrictRealtime=no
        fi
      } > /etc/systemd/system/lokale-ai.service.d/10-container.conf
      systemctl daemon-reload
      systemctl restart lokale-ai.service
      health || return 1
    else
      return 1
    fi
  fi
}

if [[ $ACTION == uninstall ]]; then
  say "$(t "Removing Lokale AI (services installed from the catalog keep running; remove them in the app first)." "Lokale AI wordt verwijderd (diensten uit de catalogus blijven draaien; verwijder die eerst in de app).")"
  systemctl disable --now lokale-ai.service lokale-ai-helper.service lokale-ai-update.path 2>/dev/null || true
  rm -f /etc/systemd/system/lokale-ai.service /etc/systemd/system/lokale-ai-helper.service \
    /etc/systemd/system/lokale-ai-update.{path,service}
  rm -rf /etc/systemd/system/lokale-ai.service.d
  systemctl daemon-reload
  rm -rf "$PREFIX"
  if command -v ufw >/dev/null; then
    while grep -q "# lokale-ai" <<<"$(ufw status numbered 2>/dev/null)"; do
      n="$(ufw status numbered | grep "# lokale-ai" | head -1 | sed -E 's/^\[ *([0-9]+)\].*/\1/')"
      ufw --force delete "$n" >/dev/null || break
    done
  fi
  if [[ $PURGE == 1 ]]; then
    rm -rf "$DATA" "$ENVF" /root/lokale-ai-admin.txt /var/lib/lokale-ai-update /var/lib/lokale-ai-backups /etc/lokale-ai
    userdel "$SVC_USER" 2>/dev/null || true
    say "$(t "Removed, including data and settings." "Verwijderd, inclusief data en instellingen.")"
  else
    say "$(t "Removed. Data kept in $DATA and settings in $ENVF (use --purge to delete them)." "Verwijderd. Data bewaard in $DATA en instellingen in $ENVF (gebruik --purge om ze te wissen).")"
  fi
  exit 0
fi

# ------------------------------------------------------- database backups --
# Backups live in a root-only directory. The data dir is owned by the service user and is treated as untrusted:
# every read from or write into it runs as that user, so links planted there cannot make root touch other files.
BACKUPS=/var/lib/lokale-ai-backups
as_svc() { runuser -u "$SVC_USER" -- "$@"; }

backup_db() {
  id "$SVC_USER" >/dev/null 2>&1 || return 0
  as_svc test -f "$DATA/lokaleai.db" || return 0
  install -d -o root -g root -m 0700 "$BACKUPS"
  [[ "$(stat -c %U "$BACKUPS")" == root && ! -L "$BACKUPS" ]] || die "Unsafe backup directory $BACKUPS"
  local name tmp
  name="$(date +%Y%m%d-%H%M%S)"
  tmp="$(as_svc mktemp "$DATA/.backup.XXXXXX")"
  # sqlite's online backup (consistent while the app runs), as the service user, into its own temp file.
  if as_svc "$PY" - "$DATA/lokaleai.db" "$tmp" <<'PYEOF'
import sqlite3, sys
src = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True); dst = sqlite3.connect(sys.argv[2])
src.backup(dst); dst.close(); src.close()
PYEOF
  then :; else
    as_svc rm -f "$tmp"
    die "$(t "Database backup failed; nothing was changed." "Databaseback-up mislukt; er is niets gewijzigd.")"
  fi
  install -d -o root -g root -m 0700 "$BACKUPS/$name"
  as_svc cat "$tmp" > "$BACKUPS/$name/lokaleai.db"
  as_svc rm -f "$tmp"
  chmod 0600 "$BACKUPS/$name/lokaleai.db"
  say "$(t "Database backup" "Databaseback-up"): $BACKUPS/$name"
}

# Keep the newest 5. Names are made by backup_db (digits and a dash), anything else is left alone.
prune_backups() {
  [[ -d $BACKUPS ]] || return 0
  local -a all=()
  local d
  while IFS= read -r -d '' d; do
    [[ $(basename "$d") =~ ^[0-9]{8}-[0-9]{6}$ ]] && all+=("$d")
  done < <(find "$BACKUPS" -mindepth 1 -maxdepth 1 -type d -print0 | sort -z)
  local n=${#all[@]}
  ((n > 5)) || return 0
  for d in "${all[@]:0:n-5}"; do rm -rf -- "$d"; done
}

newest_backup() {
  [[ -d $BACKUPS ]] || return 0
  find "$BACKUPS" -mindepth 1 -maxdepth 1 -type d -regextype posix-extended -regex '.*/[0-9]{8}-[0-9]{6}' -print0 \
    | sort -z | tr '\0' '\n' | tail -1
}

# Put a backup back: root reads its own copy, the service user writes it into the data dir.
restore_db() {
  [[ -f $1/lokaleai.db ]] || return 0
  # A WAL file left by the newer version must not be replayed onto the older database.
  as_svc rm -f "$DATA/lokaleai.db-wal" "$DATA/lokaleai.db-shm"
  as_svc sh -c 'umask 077; cat > "$1.restore" && mv -f "$1.restore" "$1"' sh "$DATA/lokaleai.db" < "$1/lokaleai.db"
}

if [[ $ACTION == rollback ]]; then
  [[ -L $PREFIX/previous ]] || die "$(t "No previous version to roll back to." "Geen vorige versie om naar terug te gaan.")"
  prev="$(readlink -f "$PREFIX/previous")"
  cur="$(readlink -f "$PREFIX/current")"
  say "$(t "Rolling back" "Terug naar vorige versie:") $(basename "$cur") -> $(basename "$prev")"
  latest_backup="$(newest_backup)"
  systemctl stop lokale-ai.service || true
  if [[ -n $latest_backup ]]; then
    restore_db "$latest_backup"
    say "$(t "Database restored from" "Database teruggezet uit") $latest_backup"
  fi
  ln -sfn "$prev" "$PREFIX/current"
  ln -sfn "$cur" "$PREFIX/previous"
  start_service || die "$(t "Service did not come up after rollback. See: journalctl -u lokale-ai -n 50" "Dienst kwam niet op na het terugzetten. Zie: journalctl -u lokale-ai -n 50")"
  say "$(t "Rolled back." "Teruggezet.")"
  exit 0
fi

# ------------------------------------------------------------------ install --
# Missing base packages on a bare Debian/Ubuntu: install them with apt (needs a package mirror).
NEED=()
command -v python3 >/dev/null || NEED+=(python3)
python3 -c 'import venv, ensurepip' 2>/dev/null || NEED+=(python3-venv)
command -v curl >/dev/null || NEED+=(curl)
if ((${#NEED[@]})); then
  command -v apt-get >/dev/null || die "$(t "Missing: ${NEED[*]}. Install them and run this again." "Ontbreekt: ${NEED[*]}. Installeer ze en voer dit opnieuw uit.")"
  say "$(t "Installing missing packages" "Ontbrekende pakketten installeren"): ${NEED[*]}"
  DEBIAN_FRONTEND=noninteractive apt-get update -q >/dev/null \
    && DEBIAN_FRONTEND=noninteractive apt-get install -y -q "${NEED[@]}" >/dev/null \
    || die "$(t "apt-get install ${NEED[*]} failed. Install them by hand and run this again." "apt-get install ${NEED[*]} mislukt. Installeer ze met de hand en voer dit opnieuw uit.")"
fi
PY="$(command -v python3 || true)"
[[ -n $PY ]] || die "$(t "python3 not found." "python3 niet gevonden.")"
"$PY" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' || die "$(t "Python 3.11 or newer needed." "Python 3.11 of nieuwer nodig.")"
"$PY" -c 'import venv, ensurepip' 2>/dev/null || die "$(t "python3-venv missing (Debian/Ubuntu: apt install python3-venv)." "python3-venv ontbreekt (Debian/Ubuntu: apt install python3-venv).")"

VERSION="$("$PY" -c "import re,sys;print(re.search(r'__version__ = \"([^\"]+)\"', open(sys.argv[1]).read()).group(1))" "$HERE/lokaleai/__init__.py")"
REL="$PREFIX/releases/$VERSION-$(date +%Y%m%d%H%M%S)"
say "$(t "Installing Lokale AI $VERSION into $REL" "Lokale AI $VERSION installeren in $REL")"

id "$SVC_USER" >/dev/null 2>&1 || useradd --system --home-dir "$DATA" --shell /usr/sbin/nologin "$SVC_USER"
getent group systemd-journal >/dev/null && usermod -aG systemd-journal "$SVC_USER" || true
install -d -o "$SVC_USER" -g "$SVC_USER" -m 0750 "$DATA"
install -d -m 0755 "$PREFIX/releases"

# Back up the database before touching anything.
# The data dir belongs to the service user, so root never reads or writes through it: the service user makes
# the copy (it can only read what it may read anyway) and streams it into a directory that only root can write.
backup_db
prune_backups

mkdir -p "$REL"
"$PY" -m venv "$REL/venv"
if [[ -d $HERE/wheels ]]; then
  if ! "$REL/venv/bin/pip" install --quiet --no-index --find-links "$HERE/wheels" lokale-ai; then
    # E.g. a newer Python than the bundled wheels: fall back to PyPI when there is internet.
    PYV="$("$PY" -V 2>&1 | cut -d' ' -f2)"
    say "$(t "Bundled wheels do not fit Python $PYV; trying PyPI." "Meegeleverde wheels passen niet bij Python $PYV; PyPI wordt geprobeerd.")"
    "$REL/venv/bin/pip" install --quiet --find-links "$HERE/wheels" lokale-ai \
      || { rm -rf "$REL"; die "$(t "Python packages could not be installed (no matching wheels and no PyPI access)." "Python-pakketten konden niet geïnstalleerd worden (geen passende wheels en geen toegang tot PyPI).")"; }
  fi
else
  "$REL/venv/bin/pip" install --quiet "$HERE"
fi
cp -a "$HERE/deploy" "$REL/deploy"
chmod 0755 "$REL/deploy/"*.sh

# Environment file: create once, keep user changes on updates.
FIRST=0
if [[ ! -f $ENVF ]]; then
  FIRST=1
  install -m 0640 -o root -g "$SVC_USER" "$HERE/deploy/lokale-ai.env.example" "$ENVF"
  for d in /usr/share/ollama/.ollama/models /var/lib/ollama/models /root/.ollama/models; do
    if [[ -d $d ]]; then sed -i "s|^LAI_OLLAMA_MODELS_DIR=.*|LAI_OLLAMA_MODELS_DIR=$d|" "$ENVF"; break; fi
  done
fi
[[ -n $PORT ]] && sed -i "s|^LAI_PORT=.*|LAI_PORT=$PORT|" "$ENVF"
[[ -n $MANAGED ]] && sed -i "s|^LAI_MANAGED_BY=.*|LAI_MANAGED_BY=$MANAGED|" "$ENVF"
for kv in "${SETS[@]}"; do
  key="${kv%%=*}"; val="${kv#*=}"
  [[ $key =~ ^LAI_[A-Z0-9_]+$ ]] || die "$(t "--set only accepts LAI_* variables" "--set aanvaardt alleen LAI_*-variabelen"): $key"
  [[ $val != *$'\n'* ]] || die "$(t "--set value for $key contains a newline" "--set-waarde voor $key bevat een nieuwe regel")"
  if grep -qE "^${key}=" "$ENVF"; then
    "$PY" - "$ENVF" "$key" "$val" <<'PYEOF'
import sys
path, key, val = sys.argv[1:]
lines = open(path).read().splitlines()
lines = [f"{key}={val}" if ln.startswith(key + "=") else ln for ln in lines]
open(path, "w").write("\n".join(lines) + "\n")
PYEOF
  else
    printf '%s=%s\n' "$key" "$val" >> "$ENVF"
  fi
done

# Key that seals the MFA seeds in the database (a copy of the database alone then gives no MFA codes).
# Made once; keep it with the settings file (losing it means resetting MFA with the admin CLI).
if ! grep -qE '^LAI_SECRET_KEY=.+' "$ENVF"; then
  sed -i '/^LAI_SECRET_KEY=$/d' "$ENVF"
  printf 'LAI_SECRET_KEY=%s\n' "$("$PY" -c 'import secrets;print(secrets.token_urlsafe(32))')" >> "$ENVF"
fi

# Older settings files set LAI_SECURE_COOKIES=0 explicitly. With an https:// public URL that sent the session
# cookie without Secure; drop the line so the https default (Secure) applies. An explicit --set still wins.
if grep -qE '^LAI_PUBLIC_URL=https://' "$ENVF" && grep -qx 'LAI_SECURE_COOKIES=0' "$ENVF" \
  && ! grep -q '^LAI_SECURE_COOKIES=' <<<"$(printf '%s\n' "${SETS[@]}")"; then
  sed -i 's/^LAI_SECURE_COOKIES=0$/# LAI_SECURE_COOKIES=0  (off since 0.5.0: cookies are Secure with an https public URL)/' "$ENVF"
  say "$(t "Session cookie is now Secure (HTTPS only): log in via $(grep -E '^LAI_PUBLIC_URL=' "$ENVF" | cut -d= -f2-)." "Sessiecookie is nu Secure (alleen HTTPS): meld aan via $(grep -E '^LAI_PUBLIC_URL=' "$ENVF" | cut -d= -f2-).")"
fi

# First install without --admin-user: ask for a name on the terminal (also works for curl | bash), never
# silently keep the well-known "admin" when someone is there to answer.
if [[ $FIRST == 1 && -z $ADMIN_USER ]] && { exec 3</dev/tty; } 2>/dev/null; then
  for _ in 1 2 3; do
    printf '%s' "$(t "Name of the first admin [admin]: " "Naam van de eerste beheerder [admin]: ")" >/dev/tty
    read -r -t 120 -u 3 ADMIN_USER || ADMIN_USER=""
    ADMIN_USER="${ADMIN_USER:-admin}"
    [[ "$ADMIN_USER" =~ ^[A-Za-z0-9_.@-]{1,64}$ ]] && break
    say "$(t "Use letters, digits and . _ @ - (max 64)." "Gebruik letters, cijfers en . _ @ - (max. 64).")"
    ADMIN_USER=""
  done
  exec 3<&-
fi
ADMIN_USER="${ADMIN_USER:-admin}"
[[ "$ADMIN_USER" =~ ^[A-Za-z0-9_.@-]{1,64}$ ]] || die "$(t "Invalid --admin-user." "Ongeldige --admin-user.")"
ADMIN_PW=""
if [[ $FIRST == 1 ]]; then
  ADMIN_PW="$("$PY" -c 'import secrets;print(secrets.token_urlsafe(18))')"
  printf 'LAI_ADMIN_USER=%s\nLAI_ADMIN_PASSWORD=%s\n' "$ADMIN_USER" "$ADMIN_PW" >> "$ENVF"
fi

# Host firewall: if ufw is active, allow the web port from the chosen sources only (once).
# Default: the private ranges; narrow it with --allow-from (e.g. the reverse proxy's address).
if [[ $FIREWALL == 1 ]] && command -v ufw >/dev/null && grep -q "Status: active" <<<"$(ufw status 2>/dev/null)"; then
  LPORT="$(grep -E '^LAI_PORT=' "$ENVF" | cut -d= -f2)"
  if ! grep -qE "^${LPORT:-8095}/tcp .*ALLOW" <<<"$(ufw status)"; then
    IFS=, read -r -a NETS <<<"$ALLOW_FROM"
    for net in "${NETS[@]}"; do
      [[ $net =~ ^[0-9.]+(/[0-9]{1,2})?$|^[0-9a-fA-F:]+(/[0-9]{1,3})?$ ]] || die "$(t "Invalid --allow-from entry" "Ongeldige --allow-from-waarde"): $net"
      ufw allow proto tcp from "$net" to any port "${LPORT:-8095}" comment lokale-ai >/dev/null
    done
    say "$(t "ufw: port ${LPORT:-8095}/tcp opened for" "ufw: poort ${LPORT:-8095}/tcp geopend voor") $ALLOW_FROM"
  fi
fi

LPORT_CHECK="$(env_get LAI_PORT)"
if port_busy "${LPORT_CHECK:-8095}"; then
  [[ -n $ADMIN_PW ]] && sed -i '/^LAI_ADMIN_USER=/d;/^LAI_ADMIN_PASSWORD=/d' "$ENVF"
  [[ $FIRST == 1 ]] && rm -f "$ENVF"
  rm -rf "$REL"
  die "$(t "Port ${LPORT_CHECK:-8095} is already in use by another program. Choose another one with --port." "Poort ${LPORT_CHECK:-8095} is al in gebruik door een ander programma. Kies een andere met --port.")"
fi

install -m 0644 "$HERE/deploy/systemd/"lokale-ai.service "$HERE/deploy/systemd/"lokale-ai-update.{path,service} \
  "$HERE/deploy/systemd/"lokale-ai-helper.service /etc/systemd/system/
install -d -m 0750 /var/lib/lokale-ai-services
# Update log + status: written by root (update.sh), read by the app. Outside the app's own data dir so the app
# user cannot swap these files for links to other files that root would then write to.
install -d -o root -g "$SVC_USER" -m 0750 /var/lib/lokale-ai-update
# Root helper policy (root-owned): which systemd units the app may start/stop, and which never.
# Without units.allow the helper only allows the units of the shipped catalog (fail closed). On the first
# install with this file, the units the app already manages are carried over, filtered by the helper's rules.
install -d -o root -g root -m 0755 /etc/lokale-ai
if [[ ! -f /etc/lokale-ai/protected ]]; then
  printf '%s\n' "# One name part per line: units containing it are never started/stopped from Lokale AI." \
    pentest orchestrator aiverslag ai-verslag > /etc/lokale-ai/protected
  chmod 0644 /etc/lokale-ai/protected
fi
if [[ ! -f /etc/lokale-ai/units.allow ]]; then
  CURRENT=""
  if as_svc test -f "$DATA/lokaleai.db"; then
    CURRENT="$(as_svc "$PY" - "$DATA/lokaleai.db" <<'PYEOF' 2>/dev/null || true
import json, sqlite3, sys
db = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True)
row = db.execute("SELECT value FROM settings WHERE key='plugin.services'").fetchone()
for s in (json.loads(row[0]).get("services") or []) if row else []:
    if isinstance(s, dict) and isinstance(s.get("unit"), str):
        print(s["unit"])
PYEOF
)"
  fi
  {
    echo "# Units Lokale AI may start, stop and restart (one per line). Root-owned: edit as root."
    printf '%s\n' "$CURRENT" | "$REL/venv/bin/python" -c '
import sys
from lokaleai.helper import DENY_RE, PROTECTED_BUILTIN, UNIT_RE
seen = set()
for u in (ln.strip() for ln in sys.stdin):
    if u and u not in seen and UNIT_RE.fullmatch(u) and not DENY_RE.fullmatch(u) and not any(p in u.lower() for p in PROTECTED_BUILTIN):
        seen.add(u); print(u)'
  } > /etc/lokale-ai/units.allow
  chmod 0644 /etc/lokale-ai/units.allow
  say "$(t "Allowed units for the root helper: /etc/lokale-ai/units.allow" "Toegelaten units voor de root-helper: /etc/lokale-ai/units.allow") ($(grep -vc '^#' /etc/lokale-ai/units.allow || true))"
fi
[[ -L $PREFIX/current ]] && ln -sfn "$(readlink -f "$PREFIX/current")" "$PREFIX/previous"
ln -sfn "$REL" "$PREFIX/current"

if ! start_service; then
  say "$(t "New version did not come up. Rolling back." "Nieuwe versie kwam niet op. Terug naar de vorige.")"
  if [[ -L $PREFIX/previous ]]; then
    ln -sfn "$(readlink -f "$PREFIX/previous")" "$PREFIX/current"
    start_service || true
  fi
  # Never leave the first admin password readable in the settings file.
  [[ -n $ADMIN_PW ]] && sed -i '/^LAI_ADMIN_USER=/d;/^LAI_ADMIN_PASSWORD=/d' "$ENVF"
  die "$(t "Install failed. See: journalctl -u lokale-ai -n 50" "Installatie mislukt. Zie: journalctl -u lokale-ai -n 50")"
fi

if [[ -n $ADMIN_PW ]]; then
  # Bootstrap account exists now; drop the password from the env file.
  sed -i '/^LAI_ADMIN_USER=/d;/^LAI_ADMIN_PASSWORD=/d' "$ENVF"
  umask 077
  printf 'user: %s\npassword: %s\n' "$ADMIN_USER" "$ADMIN_PW" > /root/lokale-ai-admin.txt
  say "$(t "First admin: user '$ADMIN_USER', one-time password in /root/lokale-ai-admin.txt (you choose a new one at the first login; then set up MFA and delete the file)." "Eerste beheerder: gebruiker '$ADMIN_USER', eenmalig wachtwoord in /root/lokale-ai-admin.txt (bij de eerste aanmelding kies je een nieuw; stel daarna MFA in en wis het bestand).")"
fi

# Ollama is not part of Lokale AI: install it on request, otherwise point the way.
if [[ $WITH_OLLAMA == 1 ]]; then
  if curl -fsS http://127.0.0.1:11434/api/version >/dev/null 2>&1; then
    say "$(t "Ollama already runs on this machine; left as it is." "Ollama draait al op deze machine; ongemoeid gelaten.")"
  else
    say "$(t "Installing Ollama with the official installer" "Ollama installeren met de officiële installer")"
    OLOG="$(mktemp)"
    if ! sh "$HERE/lokaleai/catalog/ollama/install.sh" >"$OLOG" 2>&1; then
      tail -n 5 "$OLOG" >&2
      say "$(t "Ollama install failed; Lokale AI runs without it. Try again later under Plugins." "Ollama installeren mislukt; Lokale AI draait zonder. Probeer later opnieuw onder Plugins.")"
    fi
    rm -f "$OLOG"
  fi
elif ! curl -fsS http://127.0.0.1:11434/api/version >/dev/null 2>&1; then
  say "$(t "Ollama does not answer on 127.0.0.1:11434. Install it under Plugins in the web interface, or run this with --with-ollama." "Ollama antwoordt niet op 127.0.0.1:11434. Installeer het onder Plugins in de webinterface, of voer dit uit met --with-ollama.")"
fi

# Keep the last 3 releases (version order: 0.3.10 is newer than 0.3.9).
ls -1d "$PREFIX"/releases/* | sort -V | head -n -3 | while read -r old; do
  [[ "$(readlink -f "$PREFIX/current")" == "$old" || "$(readlink -f "$PREFIX/previous" 2>/dev/null)" == "$old" ]] || rm -rf "$old"
done
say "$(t "Lokale AI $VERSION is running on port" "Lokale AI $VERSION draait op poort") $(grep -E '^LAI_PORT=' "$ENVF" | cut -d= -f2)."
