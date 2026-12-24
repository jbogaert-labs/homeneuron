#!/usr/bin/env bash
# Installer tests on a throw-away machine (as root; it installs and removes the app).
#   tests/installer/run.sh dist/lokale-ai-<version>
# ufw is replaced by a stand-in. FAKE_SYSTEMD=1 also replaces systemd, for a run inside a container.
set -euo pipefail
[[ $EUID -eq 0 ]] || { echo "Run as root." >&2; exit 1; }
B="$(cd "$1" && pwd)"
T="$(cd "$(dirname "$0")" && pwd)"
[[ ! -e /opt/lokale-ai && ! -e /etc/lokale-ai.env ]] || { echo "HomeNeuron is installed here already." >&2; exit 1; }
W="$(mktemp -d)"
mkdir "$W/bin"
cp "$T/fake/ufw" "$W/bin/"
[[ -z ${FAKE_SYSTEMD:-} ]] || cp "$T/fake/systemctl" "$W/bin/"
printf '#!/bin/sh\n' > "$W/bin/docker"  # no containers of catalog services
chmod +x "$W/bin/"*
export PATH="$W/bin:$PATH" FAKE_UFW_RULES="$W/rules" LAI_LANG=en
ENVF=/etc/lokale-ai.env
DB=/var/lib/lokale-ai/lokaleai.db

step() { printf '\n=== %s\n' "$*"; }
fail() { echo "FAILED: $*" >&2; exit 1; }
rules() { sort "$W/rules" 2>/dev/null | paste -sd' ' -; }
up() { grep -qF "\"${2:-}" <<<"$(curl -fsS "http://127.0.0.1:${1:-8095}/healthz")" || fail "no answer from version ${2:-?} on port ${1:-8095}"; }
sql() { python3 -c 'import sqlite3,sys; c=sqlite3.connect(sys.argv[1], isolation_level=None); print(*[r[0] for r in c.execute(sys.argv[2])])' "$DB" "$1"; }
refused() { if "$@"; then fail "should not have worked: $*"; fi; }

V="$(sed -nE 's/^__version__ = "([^"]+)".*/\1/p' "$B/lokaleai/__init__.py")"
# Two other "versions" of the bundle: one that works, and one that changes the database and then stops.
variant() {  # directory, version, working (1/0)
  cp -a "$B" "$W/$1"
  python3 - "$W/$1" "$2" "$3" <<'PY'
import glob, re, shutil, sys, zipfile
root, version, works = sys.argv[1:]
whl = glob.glob(f"{root}/wheels/lokale_ai-*.whl")[0]
with zipfile.ZipFile(whl) as src, zipfile.ZipFile(whl + ".new", "w", zipfile.ZIP_DEFLATED) as dst:
    for name in src.namelist():
        data = src.read(name)
        if name == "lokaleai/__init__.py":
            data = re.sub(rb'__version__ = "[^"]+"', f'__version__ = "{version}"'.encode(), data)
        if name == "lokaleai/main.py" and works == "full":  # changes the database, fills the disk and stops
            new = data.replace(b"    try:\n        app = create_app(s)", b"    import shutil\n    create_app(s).state.ctx.db.execute(\"UPDATE users SET username='broken'\")\n"
                               b"    with open(s.data_dir / 'junk', 'wb') as f:\n        while shutil.disk_usage(s.data_dir).free > 3 << 20:\n            f.write(b'x' * 65536), f.flush()\n"
                               b"    os._exit(1)\n    try:\n        app = create_app(s)")
            assert new != data
            data = new
        if name == "lokaleai/main.py" and works == "0":
            new = data.replace(b"    try:\n        app = create_app(s)", b"    create_app(s).state.ctx.db.execute(\"UPDATE users SET username='broken'\")\n"
                               b"    sys.exit(1)\n    try:\n        app = create_app(s)")
            assert new != data
            data = new
        if name == "lokaleai/main.py" and works == "slow":  # a migration that takes longer than the normal wait
            new = data.replace(b"    uvicorn.run(app, host", b"    m = s.data_dir / 'lokaleai.db.migrating'\n    m.touch()\n"
                               b"    time.sleep(40)\n    m.unlink()\n    uvicorn.run(app, host")
            assert new != data
            data = new
        if name == "lokaleai/main.py" and works == "loop":  # keeps failing halfway, like a service that is restarted
            new = data.replace(b"    uvicorn.run(app, host", b"    m = s.data_dir / 'lokaleai.db.migrating'\n    for _ in range(600):\n"
                               b"        m.touch()\n        time.sleep(2)\n        m.unlink()\n    uvicorn.run(app, host")
            assert new != data
            data = new
        dst.writestr(name, data)
shutil.move(whl + ".new", whl)
init = f"{root}/lokaleai/__init__.py"
text = re.sub(r'__version__ = "[^"]+"', f'__version__ = "{version}"', open(init).read())
open(init, "w").write(text)
PY
}
variant next 98.0.0 1
variant broken 99.0.0 0
variant filler 99.1.0 full
variant slow 98.5.0 slow
variant loop 98.6.0 loop

step "A new install that cannot start is undone"
refused "$B/deploy/install.sh" --set LAI_HOST=192.0.2.1
[[ ! -e $ENVF && ! -e $DB && ! -e /root/lokale-ai-admin.txt && ! -e /opt/lokale-ai/current ]] || fail "leftovers of the failed install"
[[ -z "$(rules)" ]] || fail "firewall opened for a failed install"

step "New install: password file, firewall, stored choice"
"$B/deploy/install.sh" --allow-from 192.168.1.0/24
up 8095 "$V"
grep -q '^password: .' /root/lokale-ai-admin.txt || fail "no password file"
refused grep -q ADMIN_PASSWORD "$ENVF"
[[ "$(rules)" == "8095|192.168.1.0/24|lokale-ai 8096|192.168.1.0/24|lokale-ai" ]] || fail "rules: $(rules)"
grep -qx 'LAI_ALLOW_FROM=192.168.1.0/24' "$ENVF" || fail "choice not stored"

step "The same version again, with a settings file that does not end in a newline and has no port"
sed -i '/^LAI_PORT=/d' "$ENVF"
printf 'LAI_LAST=1' >> "$ENVF"
"$B/deploy/install.sh" --set LAI_NEW=2 --set LAI_OLLAMA_URL=http://127.0.0.2:9 | tee "$W/out"
grep -q 'http://127.0.0.2:9 (LAI_OLLAMA_URL)' "$W/out" || fail "the address of Ollama elsewhere is not named"
refused grep -q $'\033' "$W/out"  # no colour codes in a log
grep -q 'Open:.*:8095$' "$W/out" || fail "the address at the end has no port"
up 8095 "$V"
grep -qx 'LAI_LAST=1' "$ENVF" && grep -qx 'LAI_NEW=2' "$ENVF" || fail "settings stuck together"
[[ ! -e /opt/lokale-ai/previous ]] || fail "previous points at the same version"

step "The firewall is left as it is in a later run"
: > "$W/rules"
"$B/deploy/install.sh"
[[ -z "$(rules)" ]] || fail "rules changed: $(rules)"

step "A failed update puts the version, settings and database back"
cp "$ENVF" "$W/env.before"
refused "$W/broken/deploy/install.sh" --set LAI_RETENTION_DAYS=1 --port 8195
up 8095 "$V"
cmp "$ENVF" "$W/env.before" || fail "settings not restored"
[[ "$(sql 'SELECT username FROM users')" == admin ]] || fail "database not restored"

step "A port that is in use is refused before anything changes"
python3 -m http.server 8295 --bind 127.0.0.1 >/dev/null 2>&1 &
HTTP=$!
sleep 1
refused "$B/deploy/install.sh" --port 8295
kill "$HTTP"
cmp "$ENVF" "$W/env.before" || fail "settings changed"
up 8095 "$V"

step "Another port moves the firewall rules along"
"$B/deploy/install.sh" --allow-from 10.1.0.0/16
"$B/deploy/install.sh" --port 8195
up 8195 "$V"
[[ "$(rules)" == "8096|10.1.0.0/16|lokale-ai 8195|10.1.0.0/16|lokale-ai" ]] || fail "rules: $(rules)"

step "Update and back, twice: each version gets its own database"
"$W/next/deploy/install.sh"
up 8195 98.0.0
sql "UPDATE users SET username='changed-later'"
/opt/lokale-ai/current/deploy/install.sh --rollback
up 8195 "$V"
[[ "$(sql 'SELECT username FROM users')" == admin ]] || fail "older database not restored"
/opt/lokale-ai/current/deploy/install.sh --rollback
up 8195 98.0.0
[[ "$(sql 'SELECT username FROM users')" == changed-later ]] || fail "changes since the update are lost"

step "Only one installer at a time"
(exec 9>/run/lokale-ai-install.lock && flock 9 && refused "$B/deploy/install.sh")
up 8195 98.0.0

step "Full disk: a rollback without room for a copy is refused, and leaves nothing half done"
DATA=/var/lib/lokale-ai
BACKUPS=/var/lib/lokale-ai-backups
small() {  # directory, size: the same content on a small file system
  cp -a "$1" "$W/keep" && mount -t tmpfs -o "size=$2" tmpfs "$1" && cp -a "$W/keep/." "$1/" && rm -rf "$W/keep"
}
big() { cp -a "$1" "$W/keep" && umount "$1" && cp -a "$W/keep/." "$1/" && rm -rf "$W/keep"; }
sql "INSERT INTO settings(key, value) VALUES('test.large', '\"' || hex(randomblob(2500000)) || '\"')"
n="$(find "$BACKUPS" -mindepth 1 | wc -l)"
small "$BACKUPS" 4m
refused /opt/lokale-ai/current/deploy/install.sh --rollback
up 8195 98.0.0
[[ "$(sql 'SELECT username FROM users')" == changed-later ]] || fail "database changed by a refused rollback"
[[ "$(find "$BACKUPS" -mindepth 1 | wc -l)" == "$n" ]] || fail "half a backup was left"
[[ -z "$(find "$DATA" -name '.backup.*')" ]] || fail "temporary copy was left"
refused "$W/broken/deploy/install.sh"  # no room: refused before anything changes
up 8195 98.0.0
big "$BACKUPS"

step "Full disk during an update: the previous version still comes back, and no change is lost"
systemctl stop lokale-ai.service
owner="$(stat -c %u:%g "$DATA")"
small "$DATA" 60m
chown "$owner" "$DATA"
chmod 0750 "$DATA"
systemctl start lokale-ai.service
refused "$W/filler/deploy/install.sh"
up 8195 98.0.0
[[ "$(readlink -f /opt/lokale-ai/current)" == *98.0.0* ]] || fail "current points at the failed version"
[[ "$(sql "SELECT username FROM users")" == broken ]] || fail "latest changes in the journal are lost"
[[ ! -e $DB.restore ]] || fail "half a database was left"
systemctl stop lokale-ai.service
rm "$DATA/junk"
big "$DATA"
systemctl start lokale-ai.service
sql "UPDATE users SET username='changed-later'"
sql "DELETE FROM settings WHERE key='test.large'"

step "--no-firewall is remembered"
: > "$W/rules"
"$B/deploy/install.sh" --no-firewall
"$W/next/deploy/install.sh" --port 8095
[[ -z "$(rules)" ]] || fail "rules changed: $(rules)"

step "An update that needs a long time for the database is not a failure"
"$W/slow/deploy/install.sh"
up 8095 98.5.0

step "An update that starts on the database over and over is one, and does not take half an hour to be undone"
SECONDS=0
refused "$W/loop/deploy/install.sh"
((SECONDS < 120)) || fail "undone only after $SECONDS s"
up 8095 98.5.0
[[ ! -e $DB.migrating ]] || fail "a sign of a stopped version was left"

step "Backup, and restore on an empty machine as in docs/install.md"
mkdir -p /var/lib/lokale-ai-services/example /var/lib/lokale-ai/plugins/demo
echo 'API_KEY=x' > /var/lib/lokale-ai-services/example/.env
echo '{}' > /var/lib/lokale-ai/plugins/demo/manifest.json
ln -s /etc/shadow /var/lib/lokale-ai/plugins/demo/link
chown -Rh lokaleai: /var/lib/lokale-ai/plugins
sql "UPDATE users SET username='from-backup'"
KEY="$(grep '^LAI_SECRET_KEY=' "$ENVF")"
/opt/lokale-ai/current/venv/bin/lokale-ai backup "$W/backup"
FILE="$(echo "$W"/backup/lokale-ai-*.tar.gz)"
[[ "$(stat -c %a "$FILE")" == 600 ]] || fail "backup is readable for others"
refused grep -q shadow <<<"$(tar -tvzf "$FILE")"
[[ -f /etc/systemd/system/lokale-ai-backup.timer ]] || fail "no daily backup"
/opt/lokale-ai/current/deploy/install.sh --uninstall --purge
[[ ! -e /etc/systemd/system/lokale-ai-backup.timer ]] || fail "timer left behind"
"$W/next/deploy/install.sh" --no-firewall
systemctl stop lokale-ai
rm -f /var/lib/lokale-ai/lokaleai.db-wal /var/lib/lokale-ai/lokaleai.db-shm
tar -xzpf "$FILE" -C /
systemctl start lokale-ai
sleep 5
up 8095 98.0.0
[[ "$(sql 'SELECT username FROM users')" == from-backup ]] || fail "database not restored"
[[ "$(grep '^LAI_SECRET_KEY=' "$ENVF")" == "$KEY" ]] || fail "key not restored"
[[ "$(stat -c %U /var/lib/lokale-ai/lokaleai.db)" == lokaleai ]] || fail "wrong owner"
[[ -f /var/lib/lokale-ai-services/example/.env && -f /var/lib/lokale-ai/plugins/demo/manifest.json ]] || fail "not everything restored"

step "The update knows the earlier names of the repository, and accepts files of the official one only"
mkdir "$W/github"
cat > "$W/github/curl" <<'FAKE'
#!/bin/bash
# GitHub: the newest release, with its files under $ASSETS. The files themselves do not match their checksum.
out="" url=""
while (($#)); do case "$1" in -o) out="$2"; shift ;; https://*) url="$1" ;; esac; shift; done
if [[ $url == https://api.github.com/* ]]; then
  printf '{"tag_name":"v99.0.0","assets":[{"name":"lokale-ai-bundle-99.0.0.tar.gz","browser_download_url":"https://github.com/%s/releases/download/v99.0.0/lokale-ai-bundle-99.0.0.tar.gz"}]}' "$ASSETS"
else
  echo "$url" > "$out"
fi
FAKE
chmod +x "$W/github/curl"
asks() {  # repository in the settings, repository in the answer, what the log should say
  refused env PATH="$W/github:$PATH" ASSETS="$2" LAI_UPDATE_REPO="$1" LAI_UPDATE_DIR="$W/update" "$B/deploy/update.sh"
  sleep 0.5  # the log is written by a second process
  grep -q "$3" "$W/update/update.log" || { cat "$W/update/update.log"; fail "$1 -> $2: not '$3'"; }
}
asks jbogaert-labs/homeneuron jbogaert-labs/homeneuron "sha256 mismatch"
asks jbogaert-labs/lokale-ai jbogaert-labs/homeneuron "sha256 mismatch"
asks Jonasz1996/lokale-ai jbogaert-labs/homeneuron "sha256 mismatch"
asks jbogaert-labs/homeneuron jbogaert-labs/lokale-ai "is not a release of"
asks jbogaert-labs/homeneuron someone/homeneuron "is not a release of"
asks jbogaert-labs/homeneuron jbogaert-labs/homeneuron-x "is not a release of"
asks someone/fork jbogaert-labs/homeneuron "is not a release of"

step "Remove everything, also the settings of catalog services"
mkdir -p /var/lib/lokale-ai-services/example
echo 'API_KEY=x' > /var/lib/lokale-ai-services/example/.env
/opt/lokale-ai/current/deploy/install.sh --uninstall --purge
for f in /opt/lokale-ai "$ENVF" /var/lib/lokale-ai /var/lib/lokale-ai-services /var/lib/lokale-ai-backups; do
  [[ ! -e $f ]] || fail "$f is still there"
done
rm -rf "$W"
printf '\nAll installer tests passed.\n'
