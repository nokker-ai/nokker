#!/bin/sh
# Test du bloc « coffre » de install.sh : avec NOKKER_VAULT_EXTERNAL=1, AUCUN appel compose ni vault-init, AppRole intact ;
# sans le drapeau, comportement d'avant (compose up openbao, puis vault-init). Lancer : sh deploy/lokkal/tests/vault-external.sh
set -eu
HERE=$(cd "$(dirname "$0")" && pwd); INSTALL="$HERE/../install.sh"
BLOCK=$(mktemp); trap 'rm -f "$BLOCK" "$BLOCK.log"' EXIT
sed -n '/^# VAULT-BLOCK-BEGIN/,/^# VAULT-BLOCK-END/p' "$INSTALL" > "$BLOCK"
[ -s "$BLOCK" ] || { echo "ÉCHEC : bloc introuvable dans install.sh"; exit 1; }
run() { # run <provider> <external> ; enregistre les appels dans $BLOCK.log
  : > "$BLOCK.log"
  PROV=$1 EXT=$2 BLOCK=$BLOCK LOG=$BLOCK.log TMP=${TMPDIR:-/tmp} DIR=/x PROJECT=p sh -c '
    getv() { case "$1" in NOKKER_SECRETS_PROVIDER) echo "$PROV";; NOKKER_VAULT_EXTERNAL) echo "$EXT";; COMPOSE_PROFILES) echo "";; *) echo "";; esac; }
    say() { echo "say $*" >> "$LOG"; }; warn() { echo "warn $*" >> "$LOG"; }; die() { echo "die $*" >> "$LOG"; exit 9; }
    compose() { echo "compose $*" >> "$LOG"; return 0; }
    . "$BLOCK"'
}
run openbao 1 || true; if grep -q '^compose' "$BLOCK.log"; then echo "ÉCHEC : appel compose avec NOKKER_VAULT_EXTERNAL=1"; cat "$BLOCK.log"; exit 1; fi
grep -q 'left untouched' "$BLOCK.log" || { echo "ÉCHEC : message externe absent"; exit 1; }
run openbao "" || true; grep -q 'compose --profile vault-init run --rm vault-init' "$BLOCK.log" || { echo "ÉCHEC : vault-init non lancé sans le drapeau"; exit 1; }
run file 1 || true; [ ! -s "$BLOCK.log" ] || { echo "ÉCHEC : provider file doit ne rien faire"; exit 1; }
echo "OK : coffre externe intact, comportement d'avant conservé"
