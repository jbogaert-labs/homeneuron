#!/usr/bin/env bash
# HomeNeuron installer. Run as root from an unpacked release bundle:
#   sudo ./deploy/install.sh            # new install or update to this bundle
#   sudo ./deploy/install.sh --rollback # go back to the previous version
#   sudo ./deploy/install.sh --rollback --no-backup # the same when the database cannot be copied first (changes are lost)
#   sudo ./deploy/install.sh --port 8095 --managed-by clusterforge
#   sudo ./deploy/install.sh --set LAI_OIDC_ISSUER=https://... --set LAI_PUBLIC_URL=https://...
#   sudo ./deploy/install.sh --no-firewall          # leave ufw alone, also in later updates
#   sudo ./deploy/install.sh --with-ollama          # also install Ollama (official installer, needs internet)
#   sudo ./deploy/install.sh --allow-from 192.168.1.0/24,10.0.0.5  # ufw: who may reach the web port (default: private ranges)
#   sudo ./deploy/install.sh --admin-user alex      # name of the first admin (new installs only; default: admin)
#   sudo ./deploy/install.sh --uninstall [--purge]  # remove; --purge also deletes data and settings
#   sudo ./deploy/install.sh --lang nl              # messages in Dutch (default follows LAI_LANG/LANG)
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
FIREWALL=""   # empty = keep the stored choice; 0 = --no-firewall; 1 = --allow-from
PURGE=0
NO_BACKUP=0
ADMIN_USER=""
WITH_OLLAMA=0
ALLOW_FROM=""
PRIVATE_NETS="10.0.0.0/8,172.16.0.0/12,192.168.0.0/16"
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
    --allow-from) ALLOW_FROM="$2"; FIREWALL=1; shift ;;
    --with-ollama) WITH_OLLAMA=1 ;;
    --verwijder|--uninstall) ACTION=uninstall ;;
    --purge) PURGE=1 ;;
    --no-backup) NO_BACKUP=1 ;;
    --lang|--taal) shift ;;
    -h|--help)
      if [[ ${LNG,,} == nl* ]]; then
        cat <<'HELP'
HomeNeuron installer. Voer uit als root vanuit een uitgepakte release-bundel:
  sudo ./deploy/install.sh            # nieuwe installatie of update naar deze bundel
  sudo ./deploy/install.sh --rollback # terug naar de vorige versie (alias: --terug)
  sudo ./deploy/install.sh --rollback --no-backup # hetzelfde als de database niet eerst gekopieerd kan worden (wijzigingen gaan verloren)
  sudo ./deploy/install.sh --port 8095 --managed-by clusterforge
  sudo ./deploy/install.sh --set LAI_OIDC_ISSUER=https://... --set LAI_PUBLIC_URL=https://...
  sudo ./deploy/install.sh --no-firewall          # ufw niet aanraken, ook niet bij latere updates
  sudo ./deploy/install.sh --with-ollama          # ook Ollama installeren (officiële installer, internet nodig)
  sudo ./deploy/install.sh --allow-from 192.168.1.0/24,10.0.0.5  # ufw: wie de webpoort mag bereiken (standaard: privébereiken)
  sudo ./deploy/install.sh --admin-user alex      # naam van de eerste beheerder (alleen nieuwe installaties; standaard: admin)
  sudo ./deploy/install.sh --uninstall [--purge]  # verwijderen (alias: --verwijder); --purge wist ook data en instellingen
  sudo ./deploy/install.sh --lang en              # meldingen in het Engels (alias --taal; standaard volgt LAI_LANG/LANG)
MFA of wachtwoord kwijt: sudo -u lokaleai /opt/lokale-ai/current/venv/bin/lokale-ai admin reset-mfa GEBRUIKER
Werkt offline: alle Python-wheels zitten in wheels/. Raakt Ollama en andere diensten niet aan.
HELP
      else
        sed -n '2,15p' "$0" | sed 's/^# \{0,1\}//'
      fi
      exit 0 ;;
    *) echo "$(t "Unknown option" "Onbekende optie"): $1" >&2; exit 2 ;;
  esac
  shift
done

# Colours only on a terminal: in the update log they would show up as codes.
BLUE="" RED="" OFF=""
if [[ -t 1 && -t 2 ]]; then BLUE=$'\033[1;34m' RED=$'\033[1;31m' OFF=$'\033[0m'; fi
say() { printf '%s[lokale-ai]%s %s\n' "$BLUE" "$OFF" "$*"; }
die() { printf '%s[lokale-ai]%s %s\n' "$RED" "$OFF" "$*" >&2; exit 1; }
[[ $EUID -eq 0 ]] || die "$(t "Run as root." "Voer uit als root.")"
[[ $NO_BACKUP == 0 || $ACTION == rollback ]] || die "$(t "--no-backup only goes with --rollback." "--no-backup kan alleen samen met --rollback.")"

# One installer at a time: a second one would copy, change or restore the same database halfway.
exec 9>/run/lokale-ai-install.lock
flock -n 9 || die "$(t "Another install, update or rollback is running. Try again when it is done." "Er loopt al een installatie, update of terugzetting. Probeer het opnieuw als die klaar is.")"

env_get() { grep -E "^$1=" "$ENVF" 2>/dev/null | tail -1 | cut -d= -f2- || true; }

# Set KEY=VALUE in the settings file: replace the line, or add one. A last line without a newline is ended first,
# so a new setting never sticks to the previous one.
env_set() {
  python3 - "$ENVF" "$1" "$2" <<'PYEOF'
import sys
path, key, val = sys.argv[1:]
lines = open(path).read().splitlines()
new = [f"{key}={val}" if ln.startswith(key + "=") else ln for ln in lines]
if not any(ln.startswith(key + "=") for ln in lines):
    new.append(f"{key}={val}")
open(path, "w").write("\n".join(new) + "\n")
PYEOF
}

health() {
  local port host end=$((SECONDS + 30))
  port="$(env_get LAI_PORT)"
  host="$(env_get LAI_HOST)"
  # 0.0.0.0 / :: listen everywhere: test on this machine; a specific address is tested on that address.
  case "$host" in ""|0.0.0.0|::|"[::]") host=127.0.0.1 ;; *:*) host="[$host]" ;; esac
  # A time limit on every attempt: an address that nothing answers on would otherwise hold it up for minutes.
  # A new version that is still changing the database gets more time: it answers after that. Only for the first file
  # that says so: a new one means that the service stopped halfway and was started again.
  local limit=$((SECONDS + 1800)) busy first=""
  while ((SECONDS < end)); do
    busy="$(as_svc stat -c '%i %Z' "$DATA/lokaleai.db.migrating" 2>/dev/null || true)"
    first="${first:-$busy}"
    if [[ -n $busy && $busy == "$first" ]] && ((SECONDS < limit)) && systemctl is-active --quiet lokale-ai.service; then
      end=$((SECONDS + 30))
    fi
    if curl -fsS --max-time 5 "http://${host}:${port:-8095}/healthz" >/dev/null 2>&1; then return 0; fi
    sleep 1
  done
  return 1
}

port_busy() {  # port, port in use by the running version (empty on a new install)
  # Something other than HomeNeuron already listens on the port. The port that the running version has is fine.
  [[ $1 == "$2" ]] && systemctl is-active --quiet lokale-ai.service 2>/dev/null && return 1
  if command -v ss >/dev/null; then grep -q . <<<"$(ss -Hltn "sport = :$1" 2>/dev/null)"; return $?; fi
  return 1
}

# Exit status of a no-op run by systemd as the service user with the given unit properties.
sandbox_probe() {
  local rc=0 p
  local -a args=()
  for p in "$@"; do args+=(-p "$p"); done
  systemd-run --quiet --wait --collect -p User="$SVC_USER" "${args[@]}" /bin/true >/dev/null 2>&1 || rc=$?
  echo "$rc"
}

# Some containers (unprivileged LXC without nesting) refuse parts of the systemd sandbox. Try both parts with a
# no-op and relax only what this machine really refuses. The app's own log or exit status plays no role here.
# Statuses from systemd.exec(5): 226 NAMESPACE, 228 SECCOMP, 232 ADDRESS_FAMILIES.
DROPIN=/etc/systemd/system/lokale-ai.service.d/10-container.conf
tune_sandbox() {
  command -v systemd-run >/dev/null || return 0
  local ns sc
  ns="$(sandbox_probe ProtectSystem=strict ProtectHome=yes PrivateTmp=yes ProtectKernelTunables=yes \
    ProtectKernelModules=yes ProtectControlGroups=yes ProtectHostname=yes ProtectKernelLogs=yes)"
  sc="$(sandbox_probe NoNewPrivileges=yes SystemCallArchitectures=native SystemCallFilter=@system-service \
    SystemCallErrorNumber=EPERM RestrictNamespaces=yes RestrictRealtime=yes \
    "RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6 AF_NETLINK")"
  if [[ $ns != 226 && $sc != 228 && $sc != 232 ]]; then
    if [[ -f $DROPIN && $ns == 0 && $sc == 0 ]]; then
      rm -f "$DROPIN"
      rmdir "$(dirname "$DROPIN")" 2>/dev/null || true
      say "$(t "Full service sandbox works here: earlier relaxation removed." "Volledige sandbox werkt hier: eerdere versoepeling verwijderd.")"
    fi
    return 0
  fi
  mkdir -p "$(dirname "$DROPIN")"
  {
    echo "# Written by the HomeNeuron installer: this machine refuses part of the service sandbox."
    echo "[Service]"
    if [[ $ns == 226 ]]; then
      printf '%s\n' ProtectSystem=no ProtectHome=no PrivateTmp=no ProtectKernelTunables=no ProtectKernelModules=no \
        ProtectControlGroups=no ProtectHostname=no ProtectKernelLogs=no
    fi
    if [[ $sc == 228 || $sc == 232 ]]; then
      printf '%s\n' SystemCallFilter= RestrictAddressFamilies= RestrictNamespaces=no RestrictRealtime=no
    fi
  } > "$DROPIN"
  say "$(t "WARNING: this machine refuses part of the service sandbox (status $ns/$sc). That part is switched off in $DROPIN. For an LXC container: enable nesting and run the installer again." "LET OP: deze machine weigert een deel van de service-sandbox (status $ns/$sc). Dat deel staat uit in $DROPIN. Bij een LXC-container: zet nesting aan en voer de installer opnieuw uit.")"
}

# ---------------------------------------------------------------- firewall --
# Only rules with our own comment are ever removed.
ufw_active() { command -v ufw >/dev/null && grep -q "Status: active" <<<"$(ufw status 2>/dev/null)"; }

ufw_sources() {  # port: who may reach it now, one source per line
  ufw status 2>/dev/null | awk -v p="$1/tcp" '$1 == p && $2 == "ALLOW" { print ($3 == "IN" ? $4 : $3) }' | sort -u
}

ufw_own() {  # port or "": numbers of our own rules (for that port), highest first, so deleting keeps the rest valid
  ufw status numbered 2>/dev/null | grep "# lokale-ai" | grep -E "^\[ *[0-9]+\] ${1:+$1/tcp }" \
    | sed -E 's/^\[ *([0-9]+)\].*/\1/' | sort -rn || true
}

ufw_drop_own() {
  local n
  for n in $(ufw_own "$1"); do ufw --force delete "$n" >/dev/null || return 0; done
}

ufw_open() {  # port, sources separated by commas or newlines
  local net
  for net in ${2//,/ }; do
    [[ $net == Anywhere ]] && net=any
    ufw allow proto tcp from "$net" to any port "$1" comment lokale-ai >/dev/null
  done
}

# The units as they came with a release, so a version always runs with its own.
install_units() {
  local src="$1/deploy/systemd"
  [[ -f $src/lokale-ai.service ]] || return 0
  install -m 0644 "$src/"lokale-ai.service "$src/"lokale-ai-update.{path,service} "$src/"lokale-ai-helper.service \
    /etc/systemd/system/
  # The daily backup came later: a version without it must not leave a timer that can only fail.
  if [[ -f $src/lokale-ai-backup.timer ]]; then
    install -m 0644 "$src/"lokale-ai-backup.{service,timer} /etc/systemd/system/
  elif [[ -f /etc/systemd/system/lokale-ai-backup.timer ]]; then
    systemctl disable --now lokale-ai-backup.timer >/dev/null 2>&1 || true
    rm -f /etc/systemd/system/lokale-ai-backup.{service,timer}
  fi
}

start_service() {
  tune_sandbox
  systemctl daemon-reload
  systemctl enable lokale-ai.service lokale-ai-update.path lokale-ai-helper.service >/dev/null 2>&1 || true
  # The helper is optional for the web app: if it does not start, only service actions are unavailable.
  systemctl restart lokale-ai-helper.service || say "$(t "Warning: lokale-ai-helper did not start (service actions unavailable)." "Let op: lokale-ai-helper startte niet (acties op diensten niet beschikbaar).")"
  # Left behind by a version that was stopped while it changed the database: not a sign that this one is busy.
  systemctl stop lokale-ai.service || true
  if id "$SVC_USER" >/dev/null 2>&1; then as_svc rm -f "$DATA/lokaleai.db.migrating" || true; fi
  systemctl restart lokale-ai.service
  systemctl restart lokale-ai-update.path || true
  if [[ -f /etc/systemd/system/lokale-ai-backup.timer ]]; then
    systemctl enable --now lokale-ai-backup.timer >/dev/null 2>&1 || true
  fi
  health
}

if [[ $ACTION == uninstall ]]; then
  say "$(t "Removing HomeNeuron (services installed from the catalog keep running; remove them in the app first)." "HomeNeuron wordt verwijderd (diensten uit de catalogus blijven draaien; verwijder die eerst in de app).")"
  systemctl disable --now lokale-ai.service lokale-ai-helper.service lokale-ai-update.path 2>/dev/null || true
  systemctl disable --now lokale-ai-backup.timer 2>/dev/null || true
  rm -f /etc/systemd/system/lokale-ai-backup.{service,timer}
  rm -f /etc/systemd/system/lokale-ai.service /etc/systemd/system/lokale-ai-helper.service \
    /etc/systemd/system/lokale-ai-update.{path,service}
  rm -rf /etc/systemd/system/lokale-ai.service.d
  systemctl daemon-reload
  rm -rf "$PREFIX"
  if command -v ufw >/dev/null; then ufw_drop_own ""; fi
  if [[ $PURGE == 1 ]]; then
    rm -rf "$DATA" "$ENVF" /root/lokale-ai-admin.txt /var/lib/lokale-ai-update /var/lib/lokale-ai-backups /etc/lokale-ai
    # Settings of catalog services (they can hold API keys). A service that still has containers keeps its folder:
    # without it, it could no longer be stopped or removed.
    LEFT=()
    for d in /var/lib/lokale-ai-services/*/; do
      [[ -d $d ]] || continue
      id="$(basename "$d")"
      if command -v docker >/dev/null \
        && ! c="$(docker ps -aq --filter "label=com.docker.compose.project=lai-$id" 2>/dev/null)" || [[ -n ${c:-} ]]; then
        LEFT+=("$id")
      else
        rm -rf -- "$d"
      fi
      c=""
    done
    rmdir /var/lib/lokale-ai-services 2>/dev/null || true
    userdel "$SVC_USER" 2>/dev/null || true
    say "$(t "Removed, including data and settings." "Verwijderd, inclusief data en instellingen.")"
    if ((${#LEFT[@]})); then
      say "$(t "Kept, because their containers can still be there: ${LEFT[*]}. Their settings (these can hold API keys) are in /var/lib/lokale-ai-services. To remove one: docker compose -p lai-NAME down (add -v to delete its data), then delete its folder." "Bewaard, want hun containers kunnen er nog zijn: ${LEFT[*]}. Hun instellingen (daar kunnen API-sleutels in staan) staan in /var/lib/lokale-ai-services. Er een verwijderen: docker compose -p lai-NAAM down (met -v wis je ook de gegevens), en wis daarna zijn map.")"
    fi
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

BACKUP=""  # the backup made in this run
version_of() {  # release directory: the version in it ("" when it cannot be read)
  local f
  for f in "$1"/venv/lib/python3*/site-packages/lokaleai/__init__.py; do
    [[ -f $f ]] && sed -nE 's/^__version__ = "([^"]+)".*/\1/p' "$f" | head -1 && return 0
  done
  return 0
}

# Whether a file is a complete database. Reads it as it is: no journal is used or made next to it.
db_ok() {
  "$PY" -c 'import sqlite3, sys, urllib.parse
db = sqlite3.connect("file:" + urllib.parse.quote(sys.argv[1]) + "?mode=ro&immutable=1", uri=True)
sys.exit(db.execute("PRAGMA quick_check(1)").fetchone()[0] != "ok")' "$1" >/dev/null 2>&1 </dev/null
}

free_kb() { df -Pk "$1" | awk 'NR == 2 { print $4 }'; }

# An update needs room for the copy that is made first, for the backup itself, and for a new version that rewrites
# the database (or for putting the backup back). Checked here, because running out halfway is much worse.
check_space() {
  as_svc test -f "$DATA/lokaleai.db" 2>/dev/null || return 0
  local size need_data need_backup
  size="$(as_svc sh -c 'du -ck "$1" "$1-wal" 2>/dev/null | tail -1 | cut -f1' sh "$DATA/lokaleai.db")"
  need_data=$((2 * size + 20480))
  need_backup=$((size + 1024))
  install -d -o root -g root -m 0700 "$BACKUPS"
  if [[ "$(stat -c %d "$DATA")" == "$(stat -c %d "$BACKUPS")" ]]; then need_data=$((need_data + need_backup)); fi
  if (($(free_kb "$DATA") < need_data)); then
    die "$(t "Not enough free space in $DATA: $((need_data / 1024)) MB needed. Nothing was changed." "Te weinig vrije ruimte in $DATA: $((need_data / 1024)) MB nodig. Er is niets gewijzigd.")"
  elif (($(free_kb "$BACKUPS") < need_backup)); then
    die "$(t "Not enough free space in $BACKUPS: $((need_backup / 1024)) MB needed. Nothing was changed." "Te weinig vrije ruimte in $BACKUPS: $((need_backup / 1024)) MB nodig. Er is niets gewijzigd.")"
  fi
}

# Every step is checked by itself: "set -e" does nothing in a function that is called as part of a condition.
# A backup gets its name only when it is complete, so a half copy can never be restored later.
backup_db() {
  id "$SVC_USER" >/dev/null 2>&1 || return 0
  if ! as_svc test -f "$DATA/lokaleai.db"; then
    [[ ! -e $DATA/lokaleai.db && ! -L $DATA/lokaleai.db ]] \
      || say "$(t "WARNING: $DATA/lokaleai.db is not a file the service user can read; no database backup made." "LET OP: $DATA/lokaleai.db is geen bestand dat de servicegebruiker kan lezen; geen databaseback-up gemaakt.")"
    return 0
  fi
  install -d -o root -g root -m 0700 "$BACKUPS" || die "Cannot make $BACKUPS"
  [[ "$(stat -c %U "$BACKUPS")" == root && ! -L "$BACKUPS" ]] || die "Unsafe backup directory $BACKUPS"
  # Left behind by a run that was killed.
  (cd / && as_svc find "$DATA" -mindepth 1 -maxdepth 1 -type f -name '.backup.??????' -delete) || true
  rm -rf -- "$BACKUPS/.new"
  local name tmp="" new="$BACKUPS/.new"
  # sqlite's online backup (consistent while the app runs), as the service user, into its own temp file.
  if ! { tmp="$(as_svc mktemp "$DATA/.backup.XXXXXX")" \
    && as_svc "$PY" - "$DATA/lokaleai.db" "$tmp" <<'PYEOF'
import sqlite3, sys
src = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True); dst = sqlite3.connect(sys.argv[2])
src.backup(dst); dst.close(); src.close()
PYEOF
  } || ! install -d -o root -g root -m 0700 "$new" \
    || ! as_svc cat "$tmp" > "$new/lokaleai.db" \
    || ! chmod 0600 "$new/lokaleai.db" \
    || ! db_ok "$new/lokaleai.db"; then
    [[ -z $tmp ]] || as_svc rm -f "$tmp"
    rm -rf -- "$new"
    die "$(t "Database backup failed (disk full, or the database is damaged); nothing was changed." "Databaseback-up mislukt (schijf vol, of de database is beschadigd); er is niets gewijzigd.")"
  fi
  as_svc rm -f "$tmp"
  # Which version this database belongs to: a rollback needs one that the older version can read.
  if [[ -L $PREFIX/current ]] && ! version_of "$(readlink -f "$PREFIX/current")" > "$new/version"; then
    rm -rf -- "$new"
    die "$(t "Database backup failed; nothing was changed." "Databaseback-up mislukt; er is niets gewijzigd.")"
  fi
  name="$(date +%Y%m%d-%H%M%S)"
  while [[ -e $BACKUPS/$name ]]; do sleep 1; name="$(date +%Y%m%d-%H%M%S)"; done
  mv -T -- "$new" "$BACKUPS/$name" || die "Cannot make $BACKUPS/$name"
  BACKUP="$BACKUPS/$name"
  say "$(t "Database backup" "Databaseback-up"): $BACKUPS/$name"
}

# Versions before 0.5.0 kept backups in the data dir, with unsealed MFA seeds. Move them to the root-only place:
# the service user reads and deletes, root only writes its own copy.
move_old_backups() {
  local old="$DATA/backups" n newest
  id "$SVC_USER" >/dev/null 2>&1 && as_svc test -d "$old" || return 0
  newest="$(basename "$(newest_backup)")"
  [[ -n $newest ]] || return 0
  while IFS= read -r -d '' n; do
    [[ $n =~ ^[0-9]{8}-[0-9]{6}$ ]] || continue
    # Never let one of these pass for the newest backup (that is the one a rollback restores).
    if [[ $n < $newest && ! -e $BACKUPS/$n ]] && as_svc test -f "$old/$n/lokaleai.db"; then
      install -d -o root -g root -m 0700 "$BACKUPS/$n"
      if ! as_svc cat "$old/$n/lokaleai.db" > "$BACKUPS/$n/lokaleai.db"; then
        rm -rf -- "${BACKUPS:?}/$n"
        continue
      fi
      chmod 0600 "$BACKUPS/$n/lokaleai.db"
    fi
    as_svc rm -f -- "$old/$n/lokaleai.db" "$old/$n/lokaleai.db-wal" "$old/$n/lokaleai.db-shm" || true
    rmdir -- "$old/$n" 2>/dev/null || true
  done < <(cd / && as_svc find "$old" -mindepth 1 -maxdepth 1 -type d -printf '%f\0')
  rmdir -- "$old" 2>/dev/null || true
  say "$(t "Older database backups moved to $BACKUPS (root only)." "Oudere databaseback-ups verplaatst naar $BACKUPS (alleen root).")"
}

# Keep the newest 5, and the one that a rollback needs. Names are made by backup_db, anything else is left alone.
prune_backups() {
  [[ -d $BACKUPS ]] || return 0
  local -a all=()
  local d keep=""
  if [[ -L $PREFIX/previous ]]; then keep="$(backup_for "$(version_of "$(readlink -f "$PREFIX/previous")")")"; fi
  while IFS= read -r -d '' d; do
    [[ $(basename "$d") =~ ^[0-9]{8}-[0-9]{6}$ ]] && all+=("$d")
  done < <(find "$BACKUPS" -mindepth 1 -maxdepth 1 -type d -print0 | sort -z)
  local n=${#all[@]}
  ((n > 5)) || return 0
  for d in "${all[@]:0:n-5}"; do [[ $d == "$keep" ]] || rm -rf -- "$d"; done
}

list_backups() {
  [[ -d $BACKUPS ]] || return 0
  find "$BACKUPS" -mindepth 1 -maxdepth 1 -type d -regextype posix-extended -regex '.*/[0-9]{8}-[0-9]{6}' -print0 \
    | sort -z | tr '\0' '\n'
}
newest_backup() { list_backups | tail -1; }

# The newest backup that belongs to a version. Backups made before 0.8.0 do not say which version they are of:
# the newest of those is used when none matches. A damaged one (older installers could leave a half copy) is skipped.
backup_for() {
  local d plain=""
  while IFS= read -r d; do
    [[ -n $d ]] || continue
    if [[ -f $d/version ]]; then
      if [[ -n $1 && "$(cat "$d/version")" == "$1" ]] && db_ok "$d/lokaleai.db"; then
        printf '%s' "$d"
        return 0
      fi
    elif [[ -z $plain ]] && db_ok "$d/lokaleai.db"; then
      plain="$d"
    fi
  done < <(list_backups | tac)
  printf '%s' "$plain"
}

# Put a backup back: root reads its own copy, the service user writes it into the data dir. The database in use is
# only replaced when the copy is complete; when that fails it stays as it was, with its journal (it can hold the
# latest changes).
restore_db() {
  if ! as_svc sh -c 'umask 077; cat > "$1.restore" && sync "$1.restore"' sh "$DATA/lokaleai.db" < "$1/lokaleai.db"; then
    as_svc rm -f "$DATA/lokaleai.db.restore" || true
    return 1
  fi
  # A WAL file left by the newer version must not be replayed onto the older database.
  as_svc sh -c 'rm -f "$1-wal" "$1-shm" && mv -f "$1.restore" "$1"' sh "$DATA/lokaleai.db"
}

if [[ $ACTION == rollback ]]; then
  [[ -L $PREFIX/previous ]] || die "$(t "No previous version to roll back to." "Geen vorige versie om naar terug te gaan.")"
  prev="$(readlink -f "$PREFIX/previous")"
  cur="$(readlink -f "$PREFIX/current")"
  say "$(t "Rolling back" "Terug naar vorige versie:") $(basename "$cur") -> $(basename "$prev")"
  PY="$(command -v python3)"
  latest_backup="$(backup_for "$(version_of "$prev")")"
  # What changed since the update stays available: rolling back once more brings it back.
  # Without that copy the rollback would throw it away, so then it only goes on when asked to.
  if [[ $NO_BACKUP == 1 ]]; then
    say "$(t "No copy of the current database is made (--no-backup)." "Er wordt geen kopie van de huidige database gemaakt (--no-backup).")"
  elif ! (backup_db); then
    die "$(t "Not rolled back: what changed since the update would be lost. Free some disk space, or add --no-backup to go back without a copy." "Niet teruggezet: wat sinds de update veranderd is, zou verloren gaan. Maak schijfruimte vrij, of voeg --no-backup toe om zonder kopie terug te gaan.")"
  fi
  systemctl stop lokale-ai.service || true
  if [[ -n $latest_backup ]]; then
    if ! restore_db "$latest_backup"; then
      start_service || true
      die "$(t "The database could not be put back (disk full?). Nothing was changed; the current version runs on." "De database kon niet teruggezet worden (schijf vol?). Er is niets gewijzigd; de huidige versie draait verder.")"
    fi
    say "$(t "Database restored from" "Database teruggezet uit") $latest_backup"
  else
    say "$(t "No database backup of that version: the current database stays in use." "Geen databaseback-up van die versie: de huidige database blijft in gebruik.")"
  fi
  ln -sfn "$prev" "$PREFIX/current"
  ln -sfn "$cur" "$PREFIX/previous"
  install_units "$prev"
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
say "$(t "Installing HomeNeuron $VERSION into $REL" "HomeNeuron $VERSION installeren in $REL")"

id "$SVC_USER" >/dev/null 2>&1 || useradd --system --home-dir "$DATA" --shell /usr/sbin/nologin "$SVC_USER"
getent group systemd-journal >/dev/null && usermod -aG systemd-journal "$SVC_USER" || true
install -d -o "$SVC_USER" -g "$SVC_USER" -m 0750 "$DATA"
install -d -m 0755 "$PREFIX/releases"
OLD=""  # the release that runs now; a failed update goes back to it
if [[ -L $PREFIX/current && -d "$(readlink -f "$PREFIX/current")" ]]; then OLD="$(readlink -f "$PREFIX/current")"; fi
NEW_DB=0
[[ -e $DATA/lokaleai.db || -L $DATA/lokaleai.db ]] || NEW_DB=1
IFS=, read -r -a NETS <<<"$ALLOW_FROM"
for net in "${NETS[@]}"; do
  [[ $net =~ ^[0-9.]+(/[0-9]{1,2})?$|^[0-9a-fA-F:]+(/[0-9]{1,3})?$ ]] || die "$(t "Invalid --allow-from entry" "Ongeldige --allow-from-waarde"): $net"
done
for kv in "${SETS[@]}"; do
  [[ ${kv%%=*} =~ ^LAI_[A-Z0-9_]+$ ]] || die "$(t "--set only accepts LAI_* variables" "--set aanvaardt alleen LAI_*-variabelen"): ${kv%%=*}"
  [[ $kv != *$'\n'* ]] || die "$(t "--set value for ${kv%%=*} contains a newline" "--set-waarde voor ${kv%%=*} bevat een nieuwe regel")"
done
ADMIN_USER="${ADMIN_USER:-admin}"
[[ "$ADMIN_USER" =~ ^[A-Za-z0-9_.@-]{1,64}$ ]] || die "$(t "Invalid --admin-user." "Ongeldige --admin-user.")"

# Back up the database before touching anything.
# The data dir belongs to the service user, so root never reads or writes through it: the service user makes
# the copy (it can only read what it may read anyway) and streams it into a directory that only root can write.
check_space
backup_db
move_old_backups
prune_backups

mkdir -p "$REL"
"$PY" -m venv "$REL/venv"
if [[ -d $HERE/wheels ]]; then
  REQ="$HERE/deploy/requirements-bundle.txt"  # fixed versions with hashes
  if ! { "$REL/venv/bin/pip" install --quiet --no-index --find-links "$HERE/wheels" --require-hashes -r "$REQ" \
    && "$REL/venv/bin/pip" install --quiet --no-index --no-deps --find-links "$HERE/wheels" lokale-ai; }; then
    # E.g. a newer Python than the bundled wheels: fall back to PyPI when there is internet.
    PYV="$("$PY" -V 2>&1 | cut -d' ' -f2)"
    say "$(t "Bundled wheels do not fit Python $PYV; trying PyPI." "Meegeleverde wheels passen niet bij Python $PYV; PyPI wordt geprobeerd.")"
    { "$REL/venv/bin/pip" install --quiet --find-links "$HERE/wheels" --require-hashes -r "$REQ" \
      && "$REL/venv/bin/pip" install --quiet --no-index --no-deps --find-links "$HERE/wheels" lokale-ai; } \
      || { rm -rf "$REL"; die "$(t "Python packages could not be installed (no matching wheels and no PyPI access)." "Python-pakketten konden niet geïnstalleerd worden (geen passende wheels en geen toegang tot PyPI).")"; }
  fi
else
  "$REL/venv/bin/pip" install --quiet "$HERE"
fi
cp -a "$HERE/deploy" "$REL/deploy"
chmod 0755 "$REL/deploy/"*.sh

# Environment file: create once, keep user changes on updates.
FIRST=0
ENV_BEFORE=""  # copy of the settings as they were, put back when the update fails
OLD_PORT=""
OLD_TLSP=""
if [[ -f $ENVF ]]; then
  ENV_BEFORE="$(mktemp)"
  trap 'rm -f "$ENV_BEFORE"' EXIT
  cat "$ENVF" > "$ENV_BEFORE"
  OLD_PORT="$(env_get LAI_PORT)"
  OLD_PORT="${OLD_PORT:-8095}"
  OLD_TLSP="$(env_get LAI_TLS_PORT)"
fi
restore_env() { [[ -z $ENV_BEFORE ]] || cat "$ENV_BEFORE" > "$ENVF"; }  # in place: owner and mode stay
if [[ ! -f $ENVF ]]; then
  FIRST=1
  install -m 0640 -o root -g "$SVC_USER" "$HERE/deploy/lokale-ai.env.example" "$ENVF"
  for d in /usr/share/ollama/.ollama/models /var/lib/ollama/models /root/.ollama/models; do
    if [[ -d $d ]]; then sed -i "s|^LAI_OLLAMA_MODELS_DIR=.*|LAI_OLLAMA_MODELS_DIR=$d|" "$ENVF"; break; fi
  done
fi
[[ -z $PORT ]] || env_set LAI_PORT "$PORT"
[[ -z $MANAGED ]] || env_set LAI_MANAGED_BY "$MANAGED"
for kv in "${SETS[@]}"; do env_set "${kv%%=*}" "${kv#*=}"; done

# Checked before anything of the running version changes.
WEB="$(env_get LAI_PORT)"
WEB="${WEB:-8095}"
if port_busy "$WEB" "$OLD_PORT"; then
  restore_env
  [[ $FIRST == 0 ]] || rm -f "$ENVF"
  rm -rf "$REL"
  die "$(t "Port $WEB is already in use by another program. Choose another one with --port." "Poort $WEB is al in gebruik door een ander programma. Kies een andere met --port.")"
fi

# Who may reach the ports is a choice that every later run keeps, also the self-update.
if [[ $FIREWALL == 0 ]]; then
  env_set LAI_FIREWALL 0
elif [[ -n $ALLOW_FROM ]]; then
  env_set LAI_FIREWALL 1
  env_set LAI_ALLOW_FROM "$ALLOW_FROM"
elif [[ -z "$(env_get LAI_FIREWALL)" ]]; then
  if [[ $FIRST == 1 ]]; then
    env_set LAI_FIREWALL 1
    env_set LAI_ALLOW_FROM "$PRIVATE_NETS"
  elif ufw_active && [[ -n "$(ufw_own "$OLD_PORT")" ]]; then
    # Installed before the choice was stored: our rules are there, so keep the sources they have now.
    env_set LAI_FIREWALL 1
    env_set LAI_ALLOW_FROM "$(ufw_sources "$OLD_PORT" | paste -sd, -)"
  else
    env_set LAI_FIREWALL 0
  fi
fi

# Key that seals the MFA seeds in the database (a copy of the database alone then gives no MFA codes).
# Made once; keep it with the settings file (losing it means resetting MFA with the admin CLI).
if ! grep -qE '^LAI_SECRET_KEY=.+' "$ENVF"; then
  env_set LAI_SECRET_KEY "$("$PY" -c 'import secrets;print(secrets.token_urlsafe(32))')"
fi

# Older settings files set LAI_SECURE_COOKIES=0 explicitly. With an https:// public URL that sent the session
# cookie without Secure; drop the line so the https default (Secure) applies. An explicit --set still wins.
if grep -qE '^LAI_PUBLIC_URL=https://' "$ENVF" && grep -qx 'LAI_SECURE_COOKIES=0' "$ENVF" \
  && ! grep -q '^LAI_SECURE_COOKIES=' <<<"$(printf '%s\n' "${SETS[@]}")"; then
  sed -i 's/^LAI_SECURE_COOKIES=0$/# LAI_SECURE_COOKIES=0  (off since 0.5.0: cookies are Secure with an https public URL)/' "$ENVF"
  say "$(t "Session cookie is now Secure (HTTPS only): log in via $(grep -E '^LAI_PUBLIC_URL=' "$ENVF" | cut -d= -f2-)." "Sessiecookie is nu Secure (alleen HTTPS): meld aan via $(grep -E '^LAI_PUBLIC_URL=' "$ENVF" | cut -d= -f2-).")"
fi

# Direct HTTPS next to the plain web port, with a certificate made here. Logging in then also works without the
# reverse proxy (the session cookie needs HTTPS once the public URL is https). LAI_TLS_PORT=0 switches it off.
TLS_DIR=/etc/lokale-ai/tls
if ! grep -q '^LAI_TLS_PORT=' "$ENVF"; then
  TLSP=$((WEB + 1))
  if ! command -v openssl >/dev/null; then
    say "$(t "openssl not found: no direct HTTPS port. Install openssl and run this again to get one." "openssl niet gevonden: geen rechtstreekse HTTPS-poort. Installeer openssl en voer dit opnieuw uit.")"
  elif command -v ss >/dev/null && grep -q . <<<"$(ss -Hltn "sport = :$TLSP" 2>/dev/null)"; then
    say "$(t "Port $TLSP is in use: no direct HTTPS port. Choose one with --set LAI_TLS_PORT=..." "Poort $TLSP is in gebruik: geen rechtstreekse HTTPS-poort. Kies er een met --set LAI_TLS_PORT=...")"
  else
    env_set LAI_TLS_PORT "$TLSP"
  fi
fi
TLSP="$(env_get LAI_TLS_PORT)"
[[ $TLSP =~ ^[1-9][0-9]{1,4}$ ]] || TLSP=""

# Make the certificate, or renew our own one when it runs out within 90 days. A certificate of your own
# (LAI_TLS_CERT/LAI_TLS_KEY, or files put in the same place) is left alone.
make_cert() {
  [[ -n $TLSP && -z "$(env_get LAI_TLS_CERT)" ]] || return 0
  command -v openssl >/dev/null || return 0
  if [[ -f $TLS_DIR/cert.pem ]]; then
    grep -Eq "(Lokale AI|HomeNeuron) self-signed" <<<"$(openssl x509 -in "$TLS_DIR/cert.pem" -noout -subject 2>/dev/null)" || return 0
    openssl x509 -in "$TLS_DIR/cert.pem" -noout -checkend 7776000 >/dev/null 2>&1 && return 0
  fi
  local host san ip tmp
  host="$(hostname 2>/dev/null | tr -cd 'A-Za-z0-9.-' | cut -c1-60)"
  host="${host:-lokale-ai}"
  san="DNS:$host,DNS:localhost,IP:127.0.0.1"
  for ip in $(hostname -I 2>/dev/null || true); do san+=",IP:$ip"; done
  install -d -o root -g root -m 0755 /etc/lokale-ai
  install -d -o root -g "$SVC_USER" -m 0750 "$TLS_DIR"
  tmp="$(mktemp -d)"
  if (umask 077; openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes -days 825 \
    -subj "/O=HomeNeuron self-signed/CN=$host" -addext "subjectAltName=$san" \
    -keyout "$tmp/key.pem" -out "$tmp/cert.pem" >/dev/null 2>&1); then
    install -o root -g "$SVC_USER" -m 0640 "$tmp/key.pem" "$TLS_DIR/key.pem"
    install -o root -g "$SVC_USER" -m 0644 "$tmp/cert.pem" "$TLS_DIR/cert.pem"
  else
    say "$(t "Making the certificate failed; the direct HTTPS port stays off." "Certificaat maken mislukt; de rechtstreekse HTTPS-poort blijft uit.")"
  fi
  rm -rf "$tmp"
}
make_cert

# No question for the name: in `curl … | sudo bash` the answer never arrives. The last lines show who was made.
# The file with the password is there before the account is: the account never exists without it.
ADMIN_PW=""
if [[ $FIRST == 1 && $NEW_DB == 1 ]]; then
  ADMIN_PW="$("$PY" -c 'import secrets;print(secrets.token_urlsafe(18))')"
  (umask 077; printf 'user: %s\npassword: %s\n' "$ADMIN_USER" "$ADMIN_PW" > /root/lokale-ai-admin.txt)
  env_set LAI_ADMIN_USER "$ADMIN_USER"
  env_set LAI_ADMIN_PASSWORD "$ADMIN_PW"
fi
drop_admin_env() { sed -i '/^LAI_ADMIN_USER=/d;/^LAI_ADMIN_PASSWORD=/d' "$ENVF"; }

install_units "$HERE"
install -d -m 0750 /var/lib/lokale-ai-services
# Update log + status: written by root (update.sh), read by the app. Outside the app's own data dir so the app
# user cannot swap these files for links to other files that root would then write to.
install -d -o root -g "$SVC_USER" -m 0750 /var/lib/lokale-ai-update
# Root helper policy (root-owned): which systemd units the app may start/stop, and which never.
# Without units.allow the helper only allows the units of the shipped catalog (fail closed). On the first
# install with this file, the units the app already manages are carried over, filtered by the helper's rules.
install -d -o root -g root -m 0755 /etc/lokale-ai
if [[ ! -f /etc/lokale-ai/protected ]]; then
  {
    echo "# One name part per line: units containing it are never started/stopped from HomeNeuron."
    # An update from a version without this file keeps the names that were built in then.
    [[ $FIRST == 1 ]] || printf '%s\n' pentest orchestrator aiverslag ai-verslag
  } > /etc/lokale-ai/protected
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
    echo "# Units HomeNeuron may start, stop and restart (one per line). Root-owned: edit as root."
    printf '%s\n' "$CURRENT" | "$REL/venv/bin/python" -c '
import sys
from lokaleai.helper import DENY_RE, PROTECTED_FALLBACK, UNIT_RE
seen = set()
for u in (ln.strip() for ln in sys.stdin):
    if u and u not in seen and UNIT_RE.fullmatch(u) and not DENY_RE.fullmatch(u) and not any(p in u.lower() for p in PROTECTED_FALLBACK):
        seen.add(u); print(u)'
  } > /etc/lokale-ai/units.allow
  chmod 0644 /etc/lokale-ai/units.allow
  UNITS="$(grep -vc '^#' /etc/lokale-ai/units.allow || true)"
  [[ $UNITS == 0 ]] || say "$(t "Services you can start and stop from the web interface: $UNITS (list: /etc/lokale-ai/units.allow)." "Diensten die je vanuit de webinterface kan starten en stoppen: $UNITS (lijst: /etc/lokale-ai/units.allow).")"
fi
PREV_BEFORE="$(readlink "$PREFIX/previous" 2>/dev/null || true)"
# Installing the same version again keeps the previous one: that is where a rollback should go.
if [[ -n $OLD && "$(version_of "$OLD")" != "$VERSION" ]]; then ln -sfn "$OLD" "$PREFIX/previous"; fi
ln -sfn "$REL" "$PREFIX/current"

if ! start_service; then
  systemctl stop lokale-ai.service || true
  if [[ -n $OLD ]]; then
    # Everything back as it was: the version, its units, the settings, and the database (the new version may have
    # changed it in a way the old one cannot read).
    say "$(t "New version did not come up. Rolling back." "Nieuwe versie kwam niet op. Terug naar de vorige.")"
    # The old version comes first and the new one is deleted, so a full disk has room again for the rest.
    ln -sfn "$OLD" "$PREFIX/current"
    if [[ -n $PREV_BEFORE ]]; then ln -sfn "$PREV_BEFORE" "$PREFIX/previous"; else rm -f "$PREFIX/previous"; fi
    rm -rf "$REL"
    restore_env
    RESTORED=1
    [[ -z $BACKUP ]] || restore_db "$BACKUP" || RESTORED=0
    install_units "$OLD"
    if start_service && [[ $RESTORED == 1 ]]; then
      say "$(t "The previous version runs again, with its settings and database." "De vorige versie draait weer, met haar instellingen en database.")"
    elif [[ $RESTORED == 0 ]]; then
      say "$(t "WARNING: the database could not be put back (disk full?). The previous version was started with the database as the new version left it. The backup is $BACKUP/lokaleai.db: make room, stop lokale-ai, delete lokaleai.db-wal and lokaleai.db-shm in $DATA and copy it there as user $SVC_USER." "LET OP: de database kon niet teruggezet worden (schijf vol?). De vorige versie is gestart met de database zoals de nieuwe versie die achterliet. De back-up is $BACKUP/lokaleai.db: maak ruimte vrij, stop lokale-ai, wis lokaleai.db-wal en lokaleai.db-shm in $DATA en kopieer hem daarheen als gebruiker $SVC_USER.")"
    fi
    die "$(t "Update failed. See: journalctl -u lokale-ai -n 100" "Update mislukt. Zie: journalctl -u lokale-ai -n 100")"
  fi
  # A new install: undo it, so running the installer again starts from scratch and shows a password that works.
  systemctl disable --now lokale-ai.service lokale-ai-helper.service lokale-ai-update.path >/dev/null 2>&1 || true
  systemctl disable --now lokale-ai-backup.timer >/dev/null 2>&1 || true
  rm -f "$PREFIX/current"
  if [[ $FIRST == 1 ]]; then
    rm -f "$ENVF"
    if [[ $NEW_DB == 1 ]]; then
      as_svc rm -f "$DATA/lokaleai.db" "$DATA/lokaleai.db-wal" "$DATA/lokaleai.db-shm"
      rm -f /root/lokale-ai-admin.txt
    fi
  fi
  rm -rf "$REL"
  die "$(t "Install failed and was undone. See: journalctl -u lokale-ai -n 50. Then run the installer again." "Installatie mislukt en teruggedraaid. Zie: journalctl -u lokale-ai -n 50. Voer de installer daarna opnieuw uit.")"
fi
# The account exists now; the password does not stay in the settings file.
[[ -z $ADMIN_PW ]] || drop_admin_env

# Host firewall (ufw), only when it is active and we manage it. Rules are made on a new install, when --allow-from is
# given, and for a port that changed. In every other run they stay as they are, also when someone removed them.
if [[ "$(env_get LAI_FIREWALL)" == 1 ]] && ufw_active; then
  FROM="$(env_get LAI_ALLOW_FROM)"
  open_port() {  # new port, port before
    [[ -n $1 ]] || return 0
    [[ $FIRST == 1 || -n $ALLOW_FROM || $1 != "$2" ]] || return 0
    [[ -z $2 ]] || ufw_drop_own "$2"
    ufw_drop_own "$1"
    [[ -z "$(ufw_sources "$1")" ]] || return 0  # someone made a rule for it
    ufw_open "$1" "$FROM"
    say "$(t "ufw: port $1/tcp opened for" "ufw: poort $1/tcp geopend voor") $FROM"
  }
  [[ -z $OLD_TLSP || $OLD_TLSP == "$TLSP" ]] || ufw_drop_own "$OLD_TLSP"
  [[ -z $OLD_PORT || $OLD_PORT == "$WEB" ]] || ufw_drop_own "$OLD_PORT"
  open_port "$WEB" "$OLD_PORT"
  open_port "$TLSP" "$OLD_TLSP"
fi

# Ollama is not part of HomeNeuron: install it on request, otherwise point the way.
if [[ $WITH_OLLAMA == 1 ]]; then
  if curl -fsS --max-time 5 http://127.0.0.1:11434/api/version >/dev/null 2>&1; then
    say "$(t "Ollama already runs on this machine; left as it is." "Ollama draait al op deze machine; ongemoeid gelaten.")"
  else
    say "$(t "Installing Ollama with the official installer" "Ollama installeren met de officiële installer")"
    OLOG="$(mktemp)"
    if ! sh "$HERE/lokaleai/catalog/ollama/install.sh" >"$OLOG" 2>&1; then
      tail -n 5 "$OLOG" >&2
      say "$(t "Ollama install failed; HomeNeuron runs without it. Try again later under Plugins." "Ollama installeren mislukt; HomeNeuron draait zonder. Probeer later opnieuw onder Plugins.")"
    fi
    rm -f "$OLOG"
  fi
else
  OLLAMA="$(env_get LAI_OLLAMA_URL)"
  OLLAMA="${OLLAMA:-http://127.0.0.1:11434}"
  if curl -fsS --max-time 5 "${OLLAMA%/}/api/version" >/dev/null 2>&1; then
    :
  elif [[ $OLLAMA =~ ^http://(127\.0\.0\.1|localhost)(:|/|$) ]]; then
    say "$(t "Ollama does not answer on $OLLAMA. Install it under Plugins in the web interface, or run this with --with-ollama." "Ollama antwoordt niet op $OLLAMA. Installeer het onder Plugins in de webinterface, of voer dit uit met --with-ollama.")"
  else
    say "$(t "Ollama does not answer on $OLLAMA (LAI_OLLAMA_URL). Check that it runs there and can be reached from this machine." "Ollama antwoordt niet op $OLLAMA (LAI_OLLAMA_URL). Kijk na of het daar draait en vanaf deze machine bereikbaar is.")"
  fi
fi

# Keep the last 3 releases (version order: 0.3.10 is newer than 0.3.9).
ls -1d "$PREFIX"/releases/* | sort -V | head -n -3 | while read -r old; do
  [[ "$(readlink -f "$PREFIX/current")" == "$old" || "$(readlink -f "$PREFIX/previous" 2>/dev/null)" == "$old" ]] || rm -rf "$old"
done

# The last lines say where to go and how to log in.
IP="$(hostname -I 2>/dev/null | awk '{print $1}')"
IP="${IP:-localhost}"
[[ $IP == *:* ]] && IP="[$IP]"
URL="$(env_get LAI_PUBLIC_URL)"
URL="${URL:-http://$IP:$WEB}"
SUDO=""
command -v sudo >/dev/null && SUDO="sudo "
say "$(t "HomeNeuron $VERSION is running." "HomeNeuron $VERSION draait.")"
say "  $(t "Open:     " "Open:      ") $URL"
if [[ -n $TLSP && -f $TLS_DIR/cert.pem ]]; then
  say "  $(t "Or direct:" "Of direct: ") https://$IP:$TLSP  $(t "(own certificate: the browser warns once)" "(eigen certificaat: de browser waarschuwt eenmalig)")"
fi
if [[ -n $ADMIN_PW ]]; then
  say "  $(t "User:     " "Gebruiker: ") $ADMIN_USER"
  say "  $(t "Password: " "Wachtwoord:") ${SUDO}cat /root/lokale-ai-admin.txt"
  say "$(t "The first login asks for a password of your own and sets up two-factor authentication. Delete the file after that." "Bij de eerste aanmelding kies je een eigen wachtwoord en stel je tweestapsverificatie in. Wis het bestand daarna.")"
fi
