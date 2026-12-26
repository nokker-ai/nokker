#!/bin/sh
# Paquet Lokkal épinglé par EMPREINTE : pin-images.py (réécriture + refus de toute étiquette mobile), images.third-party.lock, et le repli
# docker de web_search_state (install.sh) qui doit utiliser la référence épinglée du compose, pas l'étiquette. Aucune image tirée, aucun réseau :
# `docker` et `python3` sont des doublures dans un PATH jetable. Fonctions lues dans install.sh (jamais recopiées).
#   sh deploy/lokkal/tests/pin-images.sh      (sous sh, dash, bash s'ils sont là)
set -u
HERE=$(cd "$(dirname "$0")/.." && pwd); PIN="$HERE/pin-images.py"
FAIL=0; N=0
ok()   { N=$((N + 1)); }
fail() { N=$((N + 1)); FAIL=$((FAIL + 1)); printf 'FAIL %s\n' "$*"; }
TMP=$(mktemp -d); trap 'rm -rf "$TMP"' EXIT
command -v python3 >/dev/null || { echo "SKIP python3 absent"; exit 0; }
hex() { printf '%s' "$1" | sha256sum | cut -d' ' -f1; }
# --- (A) pin-images.py sur le vrai compose et le vrai install.sh
cp "$HERE/docker-compose.yml" "$TMP/dc.yml"; cp "$HERE/install.sh" "$TMP/in.sh"
python3 "$PIN" check "$TMP/dc.yml" "$TMP/in.sh" >/dev/null 2>&1 && fail "(A1) le compose du dépôt devrait avoir des étiquettes mobiles" || ok
: > "$TMP/lock"
for r in ghcr.io/nokker-ai/nokker ghcr.io/nokker-ai/nokker-web ghcr.io/nokker-ai/sandbox ghcr.io/nokker-ai/sandboxd ghcr.io/nokker-ai/home-bridge ghcr.io/nokker-ai/nokker-desktop openbao/openbao python; do
  printf '%s sha256:%s\n' "$r" "$(hex "$r")" >> "$TMP/lock"; done
python3 "$PIN" pin "$TMP/lock" "$TMP/dc.yml" "$TMP/in.sh" > "$TMP/pin.out" 2>&1 && ok || fail "(A2) pin: $(cat "$TMP/pin.out")"
python3 "$PIN" check "$TMP/dc.yml" "$TMP/in.sh" >/dev/null 2>&1 && ok || fail "(A3) check après pin"
grep -q 'exempt (pull_policy: never' "$TMP/pin.out" && ok || fail "(A4) les images locales exemptées ne sont pas listées"
grep -c 'pay-agent\|pay-chrome' "$TMP/pin.out" | grep -qx 2 && ok || fail "(A4b) pay-agent et pay-chrome attendus dans la liste des exemptions"
! grep -nE 'image: .*\$\{NOKKER_VERSION|_IMAGES?: .*NOKKER_VERSION' "$TMP/dc.yml" | grep -v 'pay-' | grep -q . && ok || fail "(A5) NOKKER_VERSION encore dans une image (hors pay)"
if grep 'getv NOKKER_VERSION' "$TMP/in.sh" | grep -q 'ghcr.io/nokker-ai'; then fail "(A6) install.sh: étiquette sur une image à nous"; else ok; fi
# un lock incomplet = échec ; un dépôt en trop = échec ; un lock mal formé = échec
cp "$HERE/docker-compose.yml" "$TMP/dc2.yml"; grep -v '^openbao' "$TMP/lock" > "$TMP/lock-inc"
python3 "$PIN" pin "$TMP/lock-inc" "$TMP/dc2.yml" >/dev/null 2>&1 && fail "(A7) lock incomplet accepté" || ok
cp "$HERE/docker-compose.yml" "$TMP/dc2.yml"; { cat "$TMP/lock"; echo "ghcr.io/nokker-ai/inconnue sha256:$(hex x)"; } > "$TMP/lock-ex"
python3 "$PIN" pin "$TMP/lock-ex" "$TMP/dc2.yml" "$TMP/in.sh" >/dev/null 2>&1 && fail "(A8) dépôt en trop accepté" || ok
echo "ghcr.io/nokker-ai/nokker sha256:court" > "$TMP/lock-bad"
python3 "$PIN" pin "$TMP/lock-bad" "$TMP/dc2.yml" >/dev/null 2>&1 && fail "(A9) lock mal formé accepté" || ok
# rejouer le pin sur un fichier déjà épinglé : rien ne change
cp "$TMP/dc.yml" "$TMP/dc.avant"; python3 "$PIN" pin "$TMP/lock" "$TMP/dc.yml" >/dev/null 2>&1; cmp -s "$TMP/dc.yml" "$TMP/dc.avant" && ok || fail "(A10) pin pas idempotent"
# le lock des tierces : bien formé, et il couvre exactement ce que le compose en demande
python3 - "$HERE/images.third-party.lock" <<'PY' && ok || fail "(A11) images.third-party.lock"
import re,sys
rows=[l.split("#",1)[0].split() for l in open(sys.argv[1]) if l.split("#",1)[0].strip()]
assert sorted(r[0] for r in rows)==["openbao/openbao","python"], rows
assert all(re.fullmatch(r"sha256:[0-9a-f]{64}",r[1]) for r in rows), rows
PY
# --- (B) bundle.sh : sans lock comme avant ; avec REQUIRE et sans lock : refus ; avec lock : paquet épinglé et vérifié
( cd "$HERE" && NOKKER_REQUIRE_PINNED=1 NOKKER_IMAGES_LOCK="$TMP/inexistant" bash bundle.sh 0.0.0-test "$TMP/o1" >/dev/null 2>&1 ) && fail "(B1) REQUIRE sans lock accepté" || ok
( cd "$HERE" && NOKKER_IMAGES_LOCK="$TMP/inexistant" bash bundle.sh 0.0.0-test "$TMP/o2" >/dev/null 2>&1 ) && ok || fail "(B2) sans lock ni REQUIRE: comportement d'avant cassé"
( cd "$HERE" && NOKKER_REQUIRE_PINNED=1 NOKKER_IMAGES_LOCK="$TMP/lock" bash bundle.sh 0.0.0-test "$TMP/o3" >/dev/null 2>&1 ) && ok || fail "(B3) bundle avec lock"
mkdir "$TMP/x" && tar -xzf "$TMP/o3/nokker-lokkal-0.0.0-test.tar.gz" -C "$TMP/x" 2>/dev/null
python3 "$PIN" check "$TMP/x/nokker/docker-compose.yml" "$TMP/x/nokker/install.sh" >/dev/null 2>&1 && ok || fail "(B4) paquet pas épinglé"
cmp -s "$TMP/o3/install.sh" "$TMP/x/nokker/install.sh" && ok || fail "(B5) install.sh servi seul ≠ celui du paquet"
( cd "$TMP/o3" && sha256sum -c install.sh.sha256 >/dev/null 2>&1 ) && ok || fail "(B6) install.sh.sha256"
[ -f "$TMP/x/nokker/images.lock" ] && ok || fail "(B7) images.lock absent du paquet"
# --- (C) repli docker de web_search_state : référence épinglée du compose d'abord, étiquette ensuite
mkdir -p "$TMP/bin"
cat > "$TMP/bin/python3" <<'SH'
#!/bin/sh
exit 1
SH
cat > "$TMP/bin/docker" <<'SH'
#!/bin/sh
# image inspect REF → 0 si REF est dans $PRESENT ; image ls → $TAGS ; run → note la référence dans $LOG, rend « closed »
case "$1 $2" in
  "image inspect") for r in $PRESENT; do [ "$r" = "$3" ] && exit 0; done; exit 1;;
  "image ls") for t in $TAGS; do echo "$t"; done; exit 0;;
esac
if [ "$1" = run ]; then for a; do last=$a; done; ref=""; for a in "$@"; do case "$a" in *@sha256:*|*:*lokkal) ref=$a;; esac; done; echo "$ref" >> "$LOG"; cat >/dev/null; echo closed; exit 0; fi
exit 1
SH
chmod +x "$TMP/bin/python3" "$TMP/bin/docker"
REF="ghcr.io/nokker-ai/nokker@sha256:$(hex core)"
{ sed -n '/^web_search_state() {/,/^}/p' "$HERE/install.sh"; } > "$TMP/fn.sh"
grep -q '^web_search_state() {' "$TMP/fn.sh" && ok || fail "(C0) web_search_state introuvable"
runc() { # runc <sh> <compose-ligne> <PRESENT> <TAGS> → écrit $TMP/c/LOG et la sortie
  rm -rf "$TMP/c"; mkdir -p "$TMP/c"; printf 'services:\n  core:\n    %s\n' "$2" > "$TMP/c/docker-compose.yml"; : > "$TMP/c/cfg.yaml"; : > "$TMP/c/LOG"
  PATH="$TMP/bin:$PATH" DIR="$TMP/c" PRESENT="$3" TAGS="$4" LOG="$TMP/c/LOG" "$1" -c '. "$0"; web_search_state "$1"' "$TMP/fn.sh" "$TMP/c/cfg.yaml" > "$TMP/c/out" 2>&1
}
PIN_LINE="image: \${NOKKER_IMAGE:-$REF}"
OLD_LINE='image: ${NOKKER_IMAGE:-ghcr.io/nokker-ai/nokker}:${NOKKER_VERSION}-lokkal'
for sh_ in sh dash bash; do
  command -v "$sh_" >/dev/null || continue
  runc "$sh_" "$PIN_LINE" "$REF" "ghcr.io/nokker-ai/nokker:0.0.0-test-lokkal"
  [ "$(head -1 "$TMP/c/LOG")" = "$REF" ] && [ "$(cat "$TMP/c/out")" = closed ] && ok || fail "($sh_ C1) référence épinglée pas utilisée en premier: $(cat "$TMP/c/LOG" "$TMP/c/out")"
  runc "$sh_" "$PIN_LINE" "" "ghcr.io/nokker-ai/nokker:0.0.0-test-lokkal"
  [ "$(head -1 "$TMP/c/LOG")" = "ghcr.io/nokker-ai/nokker:0.0.0-test-lokkal" ] && [ "$(cat "$TMP/c/out")" = closed ] && ok || fail "($sh_ C2) repli par étiquette quand l'image épinglée n'est pas là: $(cat "$TMP/c/LOG" "$TMP/c/out")"
  runc "$sh_" "$OLD_LINE" "$REF" "ghcr.io/nokker-ai/nokker:0.0.0-test-lokkal"
  [ "$(head -1 "$TMP/c/LOG")" = "ghcr.io/nokker-ai/nokker:0.0.0-test-lokkal" ] && ok || fail "($sh_ C3) compose non épinglé : l'étiquette comme avant: $(cat "$TMP/c/LOG")"
  runc "$sh_" "$PIN_LINE" "" ""
  [ ! -s "$TMP/c/LOG" ] && [ "$(cat "$TMP/c/out")" = doubt ] && ok || fail "($sh_ C4) aucune image : doubt attendu: $(cat "$TMP/c/LOG" "$TMP/c/out")"
done
echo "pin-images: $N contrôles, $FAIL échec(s)"; [ "$FAIL" = 0 ]
