#!/usr/bin/env bash
# Self-update, started by lokale-ai-update.path when the web interface asks for it (Admin > Updates).
# Downloads the latest release bundle from LAI_UPDATE_REPO, checks its sha256 and runs install.sh.
# Output goes to <data>/update.log (shown live in the web interface), the state to <data>/update.status.
set -euo pipefail
DATA="${LAI_DATA_DIR:-/var/lib/lokale-ai}"
TRIGGER="$DATA/update.request"
# Log and status live in a root-owned directory: the data dir belongs to the app user, who could otherwise
# replace them with links to files that this root script would then overwrite.
OUT="${LAI_UPDATE_DIR:-/var/lib/lokale-ai-update}"
GROUP=lokaleai
getent group "$GROUP" >/dev/null || GROUP=root
install -d -o root -g "$GROUP" -m 0750 "$OUT"
[[ "$(stat -c %U "$OUT")" == root && ! -L "$OUT" ]] || { echo "Unsafe update directory $OUT" >&2; exit 1; }
cd "$OUT"  # never run from / or from the app's own data dir
LOG="$OUT/update.log"
STATUS="$OUT/update.status"
FROM="$(grep -oE '__version__ = "[^"]+"' /opt/lokale-ai/current/venv/lib/python3*/site-packages/lokaleai/__init__.py 2>/dev/null | head -1 | cut -d'"' -f2 || true)"
STARTED="$(date +%s)"

status() {  # state [message] [to]
  local tmp="$STATUS.tmp"
  python3 - "$tmp" "$1" "${2:-}" "${3:-}" "$FROM" "$STARTED" "$$" <<'PY'
import json, sys, time
path, state, msg, to, frm, started, pid = sys.argv[1:]
json.dump({"state": state, "message": msg, "to": to or None, "from": frm or None,
           "started": int(started), "pid": int(pid), "finished": int(time.time()) if state in ("done", "failed") else None}, open(path, "w"))
PY
  install -m 0640 -o root -g "$GROUP" "$tmp" "$STATUS"
  rm -f "$tmp"
}

# Fresh log for this run, readable by the web app.
install -m 0640 -o root -g "$GROUP" /dev/null "$LOG"
exec > >(while IFS= read -r line; do printf '%s %s\n' "$(date '+%H:%M:%S')" "$line"; done >>"$LOG") 2>&1
log() { logger -t lokale-ai-update "$*" || true; echo "$*"; }

TMP="$(mktemp -d)"
TO=""
finish() {
  local rc=$?
  rm -rf "$TMP"; rm -f "$TRIGGER"
  if [[ $rc -eq 0 ]]; then status "done" "" "$TO"; else log "Update failed (exit $rc)."; status failed "exit $rc" "$TO"; fi
}
trap finish EXIT

status running "" ""
log "HomeNeuron update started (current version ${FROM:-unknown})."
if [[ "${LAI_MANAGED_BY:-}" == "clusterforge" ]]; then
  log "Managed by ClusterForge: self-update refused. Update via ClusterForge."
  exit 1
fi
REPO="${LAI_UPDATE_REPO:-jbogaert-labs/lokale-ai}"
[[ "${REPO,,}" == "jonasz1996/lokale-ai" ]] && REPO="jbogaert-labs/lokale-ai"
[[ "${REPO,,}" =~ ^(off|none|false|0)$ ]] && { log "LAI_UPDATE_REPO=off: no self-update."; exit 1; }
[[ "$REPO" =~ ^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$ ]] || { log "LAI_UPDATE_REPO not set or invalid: no self-update."; exit 1; }

api="https://api.github.com/repos/$REPO/releases/latest"
log "Asking GitHub for the latest release of $REPO"
# Never wait forever: a connection that hangs or crawls ends the update with a clear status.
get() { curl -fsSL --connect-timeout 20 --speed-limit 1000 --speed-time 60 --retry 2 "$@"; }
json="$(get --max-time 60 "$api")"
read -r TO url < <(printf '%s' "$json" | python3 -c 'import json,sys
d=json.load(sys.stdin)
a=[x["browser_download_url"] for x in d.get("assets",[]) if x["name"].endswith(".tar.gz") and "bundle" in x["name"]]
print(d.get("tag_name",""), a[0] if a else "")')
[[ -n "$url" ]] || { log "No bundle asset in the latest release."; exit 1; }
# When the repository is renamed, GitHub redirects the old name and answers with addresses under the new one.
if [[ "${REPO,,}" == "jbogaert-labs/lokale-ai" && "$url" == "https://github.com/jbogaert-labs/homeneuron/releases/download/"* ]]; then
  REPO="jbogaert-labs/homeneuron"
fi
[[ "$url" == "https://github.com/$REPO/releases/download/"* ]] || { log "Bundle URL is not a release of $REPO."; exit 1; }
# Never go back to an older version through the self-update (that is what --rollback is for).
newest="$(printf '%s\n%s\n' "${FROM:-0}" "${TO#v}" | sort -V | tail -1)"
if [[ -n "$FROM" && "$newest" == "$FROM" ]]; then
  log "Latest release ${TO} is not newer than ${FROM}: nothing to do."
  exit 0
fi
status running "" "$TO"
log "Downloading $TO: $url"
get --max-time 1800 -o "$TMP/bundle.tar.gz" "$url"
get --max-time 60 -o "$TMP/bundle.sha256" "$url.sha256"
want="$(awk '{print $1}' "$TMP/bundle.sha256")"
got="$(sha256sum "$TMP/bundle.tar.gz" | awk '{print $1}')"
[[ "$want" == "$got" ]] || { log "sha256 mismatch, update aborted. Nothing changed."; exit 1; }
log "Checksum OK."
mkdir "$TMP/x"
tar -xzf "$TMP/bundle.tar.gz" -C "$TMP/x"
dir="$(find "$TMP/x" -mindepth 1 -maxdepth 1 -type d | head -1)"
log "Installing $(basename "$dir") (database backup first, automatic rollback on failure)"
bash "$dir/deploy/install.sh"
log "Update to $TO finished."
