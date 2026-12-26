#!/bin/sh
# NOKKER_EGRESS_CONTROL_KEY (proxy de sortie du noyau, docker-compose.egress-nokker.yml) : install.sh la génère si elle
# est absente du .env (aléatoire, 43 caractères base64 url), ne l'affiche pas et ne remplace jamais une valeur existante.
#   sh deploy/lokkal/tests/egress-key.sh
set -u
HERE=$(cd "$(dirname "$0")/.." && pwd)
FAIL=0; N=0
ok()   { N=$((N + 1)); }
fail() { N=$((N + 1)); FAIL=$((FAIL + 1)); printf 'FAIL %s\n' "$*"; }
TMP=$(mktemp -d); trap 'rm -rf "$TMP"' EXIT
sed -n '/^rand() {/,/^}/p' "$HERE/install.sh" > "$TMP/rand.sh"
grep '^\[ -n "\$(getv NOKKER_EGRESS_CONTROL_KEY)" \] || setv NOKKER_EGRESS_CONTROL_KEY "\$(rand 32)"$' "$HERE/install.sh" > "$TMP/ensure.sh"
[ -s "$TMP/rand.sh" ] && [ -s "$TMP/ensure.sh" ] && ok || fail "rand ou ligne d'écriture introuvables dans install.sh"
run() { # run <contenu .env> : exécute la ligne ; sortie standard dans $TMP/out
  printf '%s\n' "$1" > "$TMP/.env"; chmod 600 "$TMP/.env"
  sh -c '
    DIR=$0
    getv() { grep "^$1=" "$DIR/.env" 2>/dev/null | head -1 | cut -d= -f2-; }
    setv() { if grep -q "^$1=" "$DIR/.env"; then sed "s|^$1=.*|$1=$2|" "$DIR/.env" > "$DIR/.env.tmp" && mv "$DIR/.env.tmp" "$DIR/.env"; else printf "%s=%s\n" "$1" "$2" >> "$DIR/.env"; fi; }
    . "$DIR/rand.sh"; . "$DIR/ensure.sh"' "$TMP" > "$TMP/out" 2>&1
}
val() { grep '^NOKKER_EGRESS_CONTROL_KEY=' "$TMP/.env" | cut -d= -f2-; }
run "$(printf 'A=1\n')"
k=$(val)
[ "${#k}" -eq 43 ] && ok || fail "longueur de la clé générée : ${#k}"
case "$k" in *[!A-Za-z0-9_-]*) fail "alphabet de la clé : $k";; *) ok;; esac
[ ! -s "$TMP/out" ] && ok || fail "la clé a été affichée : $(cat "$TMP/out")"
[ "$(stat -c %a "$TMP/.env")" = 600 ] && ok || fail "droits du .env"
run "$(printf 'A=1\nNOKKER_EGRESS_CONTROL_KEY=gardee-a-la-main\n')"
[ "$(val)" = gardee-a-la-main ] && [ "$(grep -c '^NOKKER_EGRESS_CONTROL_KEY=' "$TMP/.env")" = 1 ] && ok || fail "valeur existante remplacée : $(val)"
run "$(printf 'A=1\n')"; k1=$(val); run "$(printf 'A=1\n')"; k2=$(val)
[ "$k1" != "$k2" ] && ok || fail "deux installations, même clé"
# Le même secret en fichier (secret compose `file:`) : 0400, contenu = la clé du .env, réécrit à la mise à jour.
grep -F 'egress-control.key.tmp' "$HERE/install.sh" > "$TMP/file.sh"
[ -s "$TMP/file.sh" ] && ok || fail "écriture de state/egress-control.key introuvable dans install.sh"
mkdir -p "$TMP/state"
runf() { sh -c 'DIR=$0; getv() { grep "^$1=" "$DIR/.env" | head -1 | cut -d= -f2-; }; . "$DIR/file.sh"' "$TMP" > "$TMP/outf" 2>&1; }
run "$(printf 'A=1\nNOKKER_EGRESS_CONTROL_KEY=cle-de-test\n')"; runf
[ "$(cat "$TMP/state/egress-control.key")" = cle-de-test ] && ok || fail "contenu du fichier de clé"
[ "$(stat -c %a "$TMP/state/egress-control.key")" = 400 ] && ok || fail "droits du fichier de clé : $(stat -c %a "$TMP/state/egress-control.key")"
run "$(printf 'A=1\nNOKKER_EGRESS_CONTROL_KEY=autre-cle\n')"; runf
[ "$(cat "$TMP/state/egress-control.key")" = autre-cle ] && [ ! -e "$TMP/state/egress-control.key.tmp" ] && ok || fail "réécriture du fichier de clé"
[ ! -s "$TMP/outf" ] && ok || fail "la clé a été affichée : $(cat "$TMP/outf")"
[ "$FAIL" -eq 0 ] && printf 'egress-key: %s ok\n' "$N" || { printf 'egress-key: %s FAIL sur %s\n' "$FAIL" "$N"; exit 1; }
