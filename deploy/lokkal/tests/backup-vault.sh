#!/bin/sh
# Test de la copie du coffre par backup.sh, sur de VRAIS conteneurs jetables : l'archive est relue (contenu, taille), pas seulement le
# code de retour. Lancer : sh deploy/lokkal/tests/backup-vault.sh   (docker requis ; IMAGE= pour une autre image avec tar et sleep)
set -eu
HERE=$(cd "$(dirname "$0")" && pwd); SCRIPT=${BACKUP_SH:-$HERE/../backup.sh}
IMAGE=${IMAGE:-$(sed -n 's/^ *image: \(pgvector\/pgvector@sha256:[0-9a-f]*\)$/\1/p' "$HERE/../docker-compose.yml" | head -1)}
T=$(mktemp -d); N="nk-test-coffre-$$"
fin() { docker rm -f "$N-bind" "$N-vide" "$N-vol" >/dev/null 2>&1 || true; docker volume rm "$N-v" >/dev/null 2>&1 || true
  docker run --rm --network none -v "$T:/t" --entrypoint sh "$IMAGE" -c 'rm -rf /t/coffre /t/vide' >/dev/null 2>&1 || true; rm -rf "$T"; }
trap fin EXIT
sed -n '/^# VAULT-BACKUP-BEGIN/,/^# VAULT-BACKUP-END/p' "$SCRIPT" > "$T/bloc"; [ -s "$T/bloc" ] || { echo "ÉCHEC : bloc introuvable dans backup.sh"; exit 1; }
rate() { echo "ÉCHEC : $*"; exit 1; }
mkdir -p "$T/coffre/core" "$T/vide"; echo "preuve-$$" > "$T/coffre/core/_keyring"; chmod 700 "$T/coffre/core"
c() { docker run -d --name "$1" --network none --memory 64m --entrypoint sleep -v "$2:/openbao/file" "$IMAGE" 600 >/dev/null; }
c "$N-bind" "$T/coffre"; c "$N-vide" "$T/vide"; c "$N-vol" "$N-v"
docker exec -u 0 "$N-vol" sh -c 'echo vol > /openbao/file/seal'
essai() { # essai <NOKKER_VAULT_CONTAINER> <provider> <conteneur du service openbao> <archive>
  VC=$1 PROV=$2 SVC=$3 OUT=$4 PGIMG=$IMAGE BLOC=$T/bloc sh -c '
    getv() { case "$1" in NOKKER_VAULT_CONTAINER) echo "$VC";; NOKKER_SECRETS_PROVIDER) echo "$PROV";; esac; }
    say() { :; }; warn() { echo "warn $*" >&2; }; die() { echo "die $*" >&2; exit 9; }
    dc() { [ -z "$SVC" ] || docker inspect -f "{{.Id}}" "$SVC"; }
    set -eu; . "$BLOC"; backup_vault "$OUT"' 2>"$T/err"; }
tourne() { [ "$(docker inspect -f '{{.State.Running}}' "$1")" = true ]; }

essai "" openbao "$N-bind" "$T/a.tar" || rate "dossier de l'hôte : refusé ($(cat "$T/err"))"
[ "$(tar -xOf "$T/a.tar" ./core/_keyring)" = "preuve-$$" ] || rate "dossier de l'hôte : le coffre n'est pas dans l'archive"
tourne "$N-bind" || rate "coffre non relancé"
essai "$N-bind" openbao "" "$T/b.tar" || rate "coffre externe nommé : refusé"
[ "$(tar -xOf "$T/b.tar" ./core/_keyring)" = "preuve-$$" ] || rate "coffre externe : pas dans l'archive"
essai "" openbao "$N-vol" "$T/c.tar" || rate "volume docker : refusé"
[ "$(tar -xOf "$T/c.tar" ./seal)" = vol ] || rate "volume docker : pas dans l'archive"
if essai "" openbao "$N-vide" "$T/d.tar"; then rate "coffre VIDE accepté"; fi; grep -q 'empty or unreadable' "$T/err" || rate "coffre vide : mauvais message"
tourne "$N-vide" || rate "coffre non relancé après un refus"
if essai "" openbao "" "$T/e.tar"; then rate "coffre introuvable accepté en silence"; fi; grep -q 'container not found' "$T/err" || rate "introuvable : mauvais message"
docker stop -t 1 "$N-bind" >/dev/null; essai "" openbao "$N-bind" "$T/f.tar" || rate "coffre déjà arrêté : refusé"
if tourne "$N-bind"; then rate "un coffre arrêté exprès a été relancé"; fi
essai "" file "" "$T/g.tar" || rate "sans OpenBao : refusé"; [ ! -e "$T/g.tar" ] || rate "sans OpenBao : archive créée"
echo "OK : 7 cas (dossier, externe, volume, vide refusé, introuvable refusé, déjà arrêté, sans OpenBao)"
