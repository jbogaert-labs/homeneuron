#!/usr/bin/env bash
# Download a HomeNeuron release from GitHub, verify its checksum and run the installer.
#   curl -fsSL https://docs.jbogaert.be/homeneuron/install.sh | sudo bash
#   curl -fsSL https://docs.jbogaert.be/homeneuron/install.sh | sudo bash -s -- --version 0.9.1 --port 8095
#   curl -fsSL https://docs.jbogaert.be/homeneuron/install.sh | sudo bash -s -- --lang nl   # messages in Dutch
# Every option other than --version and --repo is passed to deploy/install.sh.
# Offline boxes: download the bundle elsewhere and run deploy/install.sh from it instead.
set -euo pipefail
REPO="${LAI_REPO:-jbogaert-labs/homeneuron}"
VERSION=""
ARGS=()
LNG="${LAI_LANG:-${LC_ALL:-${LC_MESSAGES:-${LANG:-en}}}}"
while [[ $# -gt 0 ]]; do
  case "$1" in
    --version) VERSION="${2#v}"; shift ;;
    --repo) REPO="$2"; shift ;;
    --lang|--taal) LNG="$2"; ARGS+=("$1" "$2"); shift ;;  # also passed on to install.sh
    *) ARGS+=("$1") ;;
  esac
  shift
done
t() { if [[ ${LNG,,} == nl* ]]; then printf '%s' "$2"; else printf '%s' "$1"; fi; }
# Colours only on a terminal: in the update log they would show up as codes.
BLUE="" RED="" OFF=""
if [[ -t 1 && -t 2 ]]; then BLUE=$'\033[1;34m' RED=$'\033[1;31m' OFF=$'\033[0m'; fi
say() { printf '%s[lokale-ai]%s %s\n' "$BLUE" "$OFF" "$*"; }
die() { printf '%s[lokale-ai]%s %s\n' "$RED" "$OFF" "$*" >&2; exit 1; }
[[ $EUID -eq 0 ]] || die "$(t "Run as root (sudo bash)." "Voer uit als root (sudo bash).")"
command -v curl >/dev/null || die "$(t "curl not found." "curl niet gevonden.")"
command -v sha256sum >/dev/null || die "$(t "sha256sum not found." "sha256sum niet gevonden.")"
if [[ -z $VERSION ]]; then
  # Newest published (non-pre-)release, as the self-update uses. Without the API (rate limit), follow the
  # github.com/<repo>/releases/latest redirect instead.
  VERSION="$(curl -fsSL "https://api.github.com/repos/$REPO/releases/latest" 2>/dev/null \
    | sed -nE 's/.*"tag_name": *"v([0-9]+\.[0-9]+\.[0-9]+[^"]*)".*/\1/p' | head -1 || true)"
  if [[ -z $VERSION ]]; then
    VERSION="$(curl -fsSLI -o /dev/null -w '%{url_effective}' "https://github.com/$REPO/releases/latest" 2>/dev/null \
      | sed -nE 's#.*/tag/v([0-9]+\.[0-9]+\.[0-9]+[^/]*)$#\1#p' || true)"
  fi
  [[ -n $VERSION ]] || die "$(t "Could not find the latest release of $REPO." "Kon de nieuwste release van $REPO niet vinden.")"
fi
[[ $VERSION =~ ^[0-9]+\.[0-9]+\.[0-9]+([.-][A-Za-z0-9.]+)?$ ]] || die "$(t "Odd version" "Vreemde versie"): $VERSION"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
BASE="https://github.com/$REPO/releases/download/v$VERSION"
F="lokale-ai-bundle-$VERSION.tar.gz"
say "$(t "Downloading HomeNeuron $VERSION" "HomeNeuron $VERSION downloaden")"
curl -fsSL -o "$TMP/$F" "$BASE/$F"
curl -fsSL -o "$TMP/$F.sha256" "$BASE/$F.sha256"
(cd "$TMP" && sha256sum -c "$F.sha256") || die "$(t "Checksum does not match. Nothing installed." "Checksum klopt niet. Niets geïnstalleerd.")"
tar -C "$TMP" -xzf "$TMP/$F"
# With bash in front: /tmp can be mounted noexec.
bash "$TMP/lokale-ai-$VERSION/deploy/install.sh" "${ARGS[@]}"
