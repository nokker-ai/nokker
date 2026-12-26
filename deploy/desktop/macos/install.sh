#!/bin/bash
# Installe le nœud Bureau sur un Mac (mode `session`, M1 — docs/DESKTOP-DIRECT.md §5). NON exécuté sur un Mac à ce jour : première exécution = spike.
# Tout se pose chez la personne (pas d'administrateur) : ~/Library/Application Support/nokker-desktop, ~/Applications/Nokker Desktop.app,
# ~/Library/LaunchAgents/ch.nokker.desktop.plist. Le binaire amont est vérifié contre le LOCK (tarball PUIS chaque fichier), jamais contre
# le checksums.txt de la release. La permission « Accessibilité » n'est PAS accordée ici : la personne l'accorde à « Nokker Desktop ».
# Usage : install.sh [--start]   (NOKKER_SRC = dossier du paquet nokker, par défaut la racine de ce dépôt)
set -euo pipefail
die() { echo "install.sh : $*" >&2; exit 1; }
[ "$(uname -s)" = Darwin ] || die "macOS seulement"
[ "$(sw_vers -productVersion | cut -d. -f1)" -ge 13 ] || die "macOS 13 ou plus"
case "$(uname -m)" in arm64) ARCH=aarch64;; x86_64) ARCH=x86_64;; *) die "architecture non épinglée : $(uname -m)";; esac
[ "$ARCH" = aarch64 ] || die "Apple Silicon seulement pour l'instant (requirements-macos.txt : roues arm64 épinglées par sha256)"
python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 14) else 1)' || die "Python 3.14 ou plus (brew install python@3.14, puis python3 --version) : le noyau est testé en 3.14"
HERE="$(cd "$(dirname "$0")" && pwd)"
LOCK="$HERE/../agent-desktop.lock.json"
SRC="${NOKKER_SRC:-$(cd "$HERE/../../.." && pwd)}"
SUPPORT="$HOME/Library/Application Support/nokker-desktop"
APP="$HOME/Applications/Nokker Desktop.app"
LOGS="$HOME/Library/Logs"
PLIST="$HOME/Library/LaunchAgents/ch.nokker.desktop.plist"
KEY="darwin-$ARCH"
lock() { python3 -c 'import json,sys; d=json.load(open(sys.argv[1])); print(eval(sys.argv[2], {"d": d}))' "$LOCK" "$1"; }

TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"' EXIT
URL="$(lock "d['tarballs']['$KEY']['url']")"; WANT="$(lock "d['tarballs']['$KEY']['sha256']")"
curl -fsSL -o "$TMP/ad.tar.gz" "$URL"
[ "$(shasum -a 256 "$TMP/ad.tar.gz" | cut -d' ' -f1)" = "$WANT" ] || die "tarball : sha256 différent du lock"
mkdir "$TMP/x"; tar -xzf "$TMP/ad.tar.gz" -C "$TMP/x"
mkdir -p "$SUPPORT/bin" "$SUPPORT/state" "$LOGS" "$HOME/Library/LaunchAgents"; chmod 700 "$SUPPORT" "$SUPPORT/state"
for NAME in $(lock "' '.join(d['binaries']['$KEY'])"); do
  [ -f "$TMP/x/$NAME" ] || die "$NAME absent du tarball"
  [ "$(shasum -a 256 "$TMP/x/$NAME" | cut -d' ' -f1)" = "$(lock "d['binaries']['$KEY']['$NAME']")" ] || die "$NAME : sha256 différent du lock"
  install -m 0755 "$TMP/x/$NAME" "$SUPPORT/bin/$NAME"
done
cp "$LOCK" "$SUPPORT/agent-desktop.lock.json"

python3 -m venv "$SUPPORT/venv"
"$SUPPORT/venv/bin/pip" install --quiet --require-hashes --only-binary=:all: -r "$HERE/requirements-macos.txt"
"$SUPPORT/venv/bin/pip" install --quiet --no-deps "$SRC"

rm -rf "$APP"; mkdir -p "$APP/Contents/MacOS"
cp "$HERE/Info.plist" "$APP/Contents/Info.plist"
# Lanceur COMPILÉ (mesuré sur un Mac le 16.12 : parent signé qui attend le nœud, donc le « processus responsable » TCC reste l'app ; un exec ou un
# script perd la permission). Pas de repli en script : sans `cc` (Xcode Command Line Tools), on s'arrête.
command -v cc >/dev/null || die "cc absent : installe les Xcode Command Line Tools (xcode-select --install)"
cc -O2 -Wall -Wextra -o "$APP/Contents/MacOS/nokker-desktop" "$HERE/launcher.c" || die "compilation de launcher.c impossible"
# Signature ad hoc : TCC retient l'autorisation par identité de code. Une mise à jour change cette identité : l'autorisation peut devenir
# périmée (le nœud le dit : « a11y_denied_macos »).
codesign --force --sign - --identifier ch.nokker.desktop "$APP"

sed -e "s|__APP__|$APP|g" -e "s|__SUPPORT__|$SUPPORT|g" -e "s|__LOGS__|$LOGS|g" "$HERE/ch.nokker.desktop.plist" > "$PLIST"
plutil -lint "$PLIST" >/dev/null
echo "Installé. Le nœud ne démarre QUE par launchd, dans la session graphique (mesuré : lancé par ssh, la permission ne s'applique pas)."
echo "Accorde « Accessibilité » à « Nokker Desktop » (Réglages Système › Confidentialité et sécurité › Accessibilité), puis :"
echo "  launchctl bootstrap gui/$(id -u) \"$PLIST\""
[ "${1:-}" = "--start" ] && launchctl bootstrap "gui/$(id -u)" "$PLIST"
exit 0
