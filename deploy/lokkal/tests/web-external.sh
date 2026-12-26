#!/bin/sh
# install.sh : le CHOIX des services web externes (Exa, Parallel, Firecrawl, Keenable ; recherche web et repli de web_fetch) et la config « fermée » pour un retour.
# Défaut éteint ; le choix est demandé à l'installation neuve ET à la mise à jour tant qu'il n'est pas enregistré (jamais déduit de web_search_enabled ni
# d'un ancien réglage) ; sans terminal ni option : éteint ; --yes ne vaut pas « oui ». Le choix vit dans .env (NOKKER_WEB_EXTERNAL=1|0), JAMAIS dans config.yaml :
# la version précédente refuse une clé inconnue. config.yaml reçoit web_search_enabled: false et previews_enabled: false (clés connues de la version précédente).
# Les fonctions sont lues dans install.sh (jamais recopiées).
#   sh deploy/lokkal/tests/web-external.sh      (sous sh, dash, bash s'ils sont là)
set -u
HERE=$(cd "$(dirname "$0")/.." && pwd)
FAIL=0; N=0
ok()   { N=$((N + 1)); }
fail() { N=$((N + 1)); FAIL=$((FAIL + 1)); printf 'FAIL %s\n' "$*"; }
TMP=$(mktemp -d); trap 'rm -rf "$TMP"' EXIT
TPL="$HERE/core-config.yaml"; INST="$HERE/install.sh"
{ sed -n '/^setv() {/,/^}/p;/^getv() {/p' "$INST"; sed -n '/^choose_web_external() {/,/^}/p;/^decide_web_read() {/,/^}/p;/^web_search_state() {/,/^}/p;/^remember_web_state() {/,/^}/p;/^pin_return_safe_config() {/,/^}/p' "$INST"; } > "$TMP/fns.sh"
for f in choose_web_external decide_web_read web_search_state remember_web_state pin_return_safe_config setv; do grep -q "^$f() {" "$TMP/fns.sh" && ok || fail "$f introuvable"; done
grep -q '^choose_web_external$' "$INST" && grep -q '^decide_web_read$' "$INST" && grep -q '^pin_return_safe_config$' "$INST" && ok || fail "install.sh n'appelle pas les deux"
! grep -q '^web_external_engines' "$TPL" && ok || fail "gabarit livré : web_external_engines (clé inconnue de la version précédente)"
grep -q '^web_search_enabled: false' "$TPL" && grep -q '^previews_enabled: false' "$TPL" && ok || fail "gabarit livré : web_search_enabled et previews_enabled doivent être à false"
grep -qE '^    --web-externe\|--external-web\) ' "$INST" && ok || fail "option : un bras pour --web-externe et --external-web"
grep -qF "grep -q -e 'the update continues without it' \"\$TMP.install.sh\" && set -- \"\$@\" \"\$WEBEXT\" non" "$INST" && ok || fail "relance conditionnelle"
! grep -q 'Allow these four\|Lokkal can use four outside services' "$INST" && ok || fail "la question ou son explication sont encore dans install.sh"
run() { # run <sh> <dossier> <WEBEXT> <YES> <fichier terminal ou vide> ; sortie dans $2/out
  NOKKER_TTY="${5:-$2/pas-de-terminal}" "$1" -c 'DIR=$0; WEBEXT=$1; YES=$2; msg() { _f=$1; shift; printf -- "$_f" "$@"; }
    say() { printf "SAY %s\n" "$(msg "$@")"; }; warn() { printf "WARN %s\n" "$(msg "$@")"; }
    die() { printf "DIE %s\n" "$(msg "$@")"; exit 1; }; . "$DIR/../fns.sh"; [ -z "${NEW:-}" ] || ENV_NEW=1; remember_web_state; choose_web_external; decide_web_read; pin_return_safe_config' "$2" "$3" "$4" >> "$2/out" 2>&1
}
val() { sed -n 's/^NOKKER_WEB_EXTERNAL=//p' "$1/.env"; }
cfg() { sed -n "s/^$2:[[:space:]]*\\([a-z]*\\).*/\\1/p" "$1/config/config.yaml"; }
mk() { # mk <dossier> <gabarit|ancienne> ; ancienne = config d'une version précédente : web_search_enabled: true, pas de previews_enabled ; .env présent
  mkdir -p "$1/config" "$1/state"; printf 'NOKKER_VERSION=0.1.0-rc.9.45\nNOKKER_PORT=7420\n' > "$1/.env"
  case "$2" in
    gabarit) cp "$TPL" "$1/config/config.yaml";;
    *) grep -vE '^(previews_enabled|web_external_engines):' "$TPL" | sed 's/^web_search_enabled:.*/web_search_enabled: true/' > "$1/config/config.yaml";;
  esac
}
for sh_ in sh dash bash; do
  command -v "$sh_" >/dev/null || continue
  # (a) plus de question, plus d'écriture. Ni option ni terminal, terminal « oui », option « oui » ou « non » : AUCUN NOKKER_WEB_EXTERNAL dans .env ;
  # config fermée quand même ; l'option dit « pas disponible » (et seulement elle).
  d=$TMP/a-$sh_; mk "$d" ancienne; run "$sh_" "$d" "" 0 ""
  [ -z "$(val "$d")" ] && ! grep -q 'web search through outside services\|cannot ask\|^SAY web services' "$d/out" && ok || fail "($sh_ a) $(cat "$d/out"; val "$d")"
  [ "$(cfg "$d" web_search_enabled)" = false ] && [ "$(cfg "$d" previews_enabled)" = false ] && ok || fail "($sh_ a) config pas fermée"
  grep -q '^SAY config/config.yaml: web_search_enabled, previews_enabled set to false, so that an older version you go back to starts with it off (backup: ' "$d/out" && ! grep '^SAY config/config.yaml' "$d/out" | grep -q '\.env' && ! grep -q 'voir NOKKER_WEB_EXTERNAL' "$d/config/config.yaml" && ok || fail "($sh_ a) message : $(cat "$d/out")"
  d=$TMP/b-$sh_; mk "$d" ancienne; echo o > "$d/rep"; run "$sh_" "$d" "" 0 "$d/rep"
  [ -z "$(val "$d")" ] && ! grep -q 'web services' "$d/out" && [ ! -s "$d/rep" ] || [ "$(cat "$d/rep")" = o ] && ok || fail "($sh_ b) le terminal a été interrogé ou écrit"
  ! grep -q 'Allow these four' "$d/rep" && ok || fail "($sh_ b) question posée"
  for w in oui; do
    d=$TMP/d-$w-$sh_; mk "$d" ancienne; run "$sh_" "$d" "--web-externe" 0 ""
    [ -z "$(val "$d")" ] && grep -q '^SAY --web-externe: web search through outside services is not available in this version; the update continues without it$' "$d/out" && ok || fail "($sh_ d $w) $(cat "$d/out"; val "$d")"
  done
  # (e) --yes : rien
  d=$TMP/e-$sh_; mk "$d" ancienne; run "$sh_" "$d" "" 1 ""
  [ -z "$(val "$d")" ] && ok || fail "($sh_ e --yes)"
  # (g) rejouer : rien ne change, pas de nouvelle copie
  d=$TMP/g-$sh_; mk "$d" gabarit; run "$sh_" "$d" "" 0 ""; nb=$(ls "$d/config" | grep -c before-closed || true); cp "$d/config/config.yaml" "$d/apres"; cp "$d/.env" "$d/env-apres"; run "$sh_" "$d" "" 0 ""
  cmp -s "$d/config/config.yaml" "$d/apres" && cmp -s "$d/.env" "$d/env-apres" && [ "$(ls "$d/config" | grep -c before-closed || true)" -eq "$nb" ] && ok || fail "($sh_ g rejouer)"
  # (i) une clé web_external_engines laissée par une version de test : retirée (la version précédente ne la connaît pas)
  d=$TMP/i-$sh_; mk "$d" gabarit; echo 'web_external_engines: true' >> "$d/config/config.yaml"; run "$sh_" "$d" "" 0 ""
  ! grep -q web_external_engines "$d/config/config.yaml" && ok || fail "($sh_ i) clé inconnue gardée"
  # (j) le reste du fichier ne bouge pas : une ancienne config gardée, seules deux lignes changent
  d=$TMP/j-$sh_; mk "$d" ancienne; cp "$d/config/config.yaml" "$d/avant"; run "$sh_" "$d" non 0 ""
  [ "$(diff "$d/avant" "$d/config/config.yaml" | grep -c '^[<>]')" -eq 3 ] && ok || fail "($sh_ j) $(diff "$d/avant" "$d/config/config.yaml")"
done
# ── LECTURE WEB (NOKKER_WEB_READ) : une mise à jour ne rouvre JAMAIS en silence ce que la personne a fermé ──
rd() { sed -n 's/^NOKKER_WEB_READ=//p' "$1/.env"; }
upd() { : > "$1/out"; run "$2" "$1" non 0 ""; }   # une mise à jour : (re)passe par choose, decide, pin
for sh_ in sh dash bash; do
  command -v "$sh_" >/dev/null || continue
  # l'ancienne config avait web_search_enabled: true -> MAJ -> MAJ : ouverte (le false écrit par l'installeur n'est pas celui de la personne)
  d=$TMP/r1-$sh_; mk "$d" ancienne; upd "$d" "$sh_"; [ "$(rd "$d")" = 1 ] && [ "$(cfg "$d" web_search_enabled)" = false ] && ok || fail "($sh_ r1 1re MAJ) $(rd "$d")"
  upd "$d" "$sh_"; [ "$(rd "$d")" = 1 ] && ok || fail "($sh_ r1 2e MAJ : le false écrit par l'installeur a été pris pour celui de la personne)"
  ! grep -q 'web reading: closed' "$d/out" && ok || fail "($sh_ r1) message de fermeture à tort"
  # ancienne config avec web_search_enabled: false (la personne) -> MAJ : fermée, dit, avec la façon de rouvrir ; -> MAJ : toujours fermée
  d=$TMP/r2-$sh_; mk "$d" ancienne; sed -i 's/^web_search_enabled:.*/web_search_enabled: false/' "$d/config/config.yaml"
  : > "$d/out"; run "$sh_" "$d" non 0 ""
  [ "$(rd "$d")" = 0 ] && grep -q "^SAY web reading: closed, because the previous config.yaml had web_search_enabled turned off (to reopen: set NOKKER_WEB_READ=1 in $d/.env, then run: docker compose -f $d/docker-compose.yml up -d)" "$d/out" && ok || fail "($sh_ r2) $(cat "$d/out"; rd "$d")"
  upd "$d" "$sh_"; [ "$(rd "$d")" = 0 ] && ok || fail "($sh_ r2 2e MAJ : rouverte à tort)"
  # la personne rouvre (NOKKER_WEB_READ=1) puis MAJ : reste ouverte ; elle ferme (0) : reste fermée
  sed -i 's/^NOKKER_WEB_READ=.*/NOKKER_WEB_READ=1/' "$d/.env"; upd "$d" "$sh_"; [ "$(rd "$d")" = 1 ] && ok || fail "($sh_ r3 rouverte puis MAJ : $(rd "$d"))"
  d=$TMP/r4-$sh_; mk "$d" ancienne; echo NOKKER_WEB_READ=0 >> "$d/.env"; upd "$d" "$sh_"; [ "$(rd "$d")" = 0 ] && ok || fail "($sh_ r4 fermée par la personne puis MAJ)"
  # installation neuve : le false du gabarit n'est pas un choix de la personne
  d=$TMP/r5-$sh_; mk "$d" gabarit; : > "$d/out"; NEW=1 run "$sh_" "$d" non 0 ""; [ "$(rd "$d")" = 1 ] && ok || fail "($sh_ r5 neuve : $(rd "$d"))"
  # config.yaml sans la clé : ouverte
  d=$TMP/r6-$sh_; mk "$d" ancienne; sed -i '/^web_search_enabled:/d' "$d/config/config.yaml"; upd "$d" "$sh_"; [ "$(rd "$d")" = 1 ] && ok || fail "($sh_ r6 clé absente)"
  # settings.json de la personne (deny, ask) : gardé TEL QUEL
  d=$TMP/r7-$sh_; mk "$d" ancienne; printf '{"permissions": {"deny": ["Bash(rm -rf *)"], "ask": ["web_fetch"]}}\n' > "$d/state/settings.json"; cp "$d/state/settings.json" "$d/settings.avant"
  upd "$d" "$sh_"; upd "$d" "$sh_"; cmp -s "$d/state/settings.json" "$d/settings.avant" && ok || fail "($sh_ r7) settings.json modifié"
done
# `web_search_engines: []` dans l'ancien config.yaml -> fermée, avec son texte propre ; MAJ -> MAJ : toujours fermée ; la personne rouvre (1) : reste ouverte
for sh_ in sh dash bash; do
  command -v "$sh_" >/dev/null || continue
  d=$TMP/t3-$sh_; mk "$d" ancienne; sed -i 's/^web_search_enabled:.*/web_search_enabled: true\nweb_search_engines: []/' "$d/config/config.yaml"
  : > "$d/out"; run "$sh_" "$d" non 0 ""
  [ "$(rd "$d")" = 0 ] && grep -q "^SAY web reading: closed, because the previous config.yaml had an empty list of search engines (web_search_engines: \[\]) (to reopen: set NOKKER_WEB_READ=1 in $d/.env, then run: docker compose -f $d/docker-compose.yml up -d)\$" "$d/out" && ! grep -q 'web_search_enabled turned off' "$d/out" && ok || fail "($sh_ t3 texte ou état : $(rd "$d") $(cat "$d/out"))"
  upd "$d" "$sh_"; [ "$(rd "$d")" = 0 ] && ok || fail "($sh_ t3 2e MAJ : rouverte à tort)"
  sed -i 's/^NOKKER_WEB_READ=.*/NOKKER_WEB_READ=1/' "$d/.env"; upd "$d" "$sh_"; [ "$(rd "$d")" = 1 ] && ok || fail "($sh_ t3 rouverte puis MAJ : $(rd "$d"))"
done
# l'installeur n'écrit nulle part dans settings.json
! grep -nE "settings\.json" "$INST" | grep -vE '^[0-9]+:[[:space:]]*#' | grep -qE '>|sed -i|mv |cp ' && ok || fail "install.sh écrit dans settings.json ?"
# ── LES FORMES de web_search_enabled : ce que la version précédente en faisait VRAIMENT (`if not config.web_search_enabled`, PyYAML safe_load) ──
# état attendu : closed = l'ancienne version coupait tout son web ; open = elle le laissait. Les doutes (valeur inattendue, clé en double, YAML cassé) ferment.
state() { printf '%s\n' "$2" > "$1/config.f"; "$3" -c '. "$0/fns.sh"; web_search_state "$0/config.f"' "$1" 2>/dev/null; }
form() { # form <attendu> <ligne(s) yaml> [étiquette]
  for sh_ in sh dash bash; do
    command -v "$sh_" >/dev/null || continue
    d=$TMP/f-$sh_; mkdir -p "$d"; cp "$TMP/fns.sh" "$d/fns.sh"
    got=$(state "$d" "$2" "$sh_")
    [ "$got" = "$1" ] && ok || fail "($sh_ forme « $2 ») attendu $1, obtenu « $got »"
  done
}
for v in false False FALSE no No NO off Off OFF null Null '~' '""' "''" 0 0.0 0x0 '[]' '{}'; do form closed "web_search_enabled: $v"; done
form closed "web_search_enabled:"
form closed "web_search_enabled: false   # commentaire"
form closed "web_search_enabled: no # off"
for v in true True yes Yes on On y n 1 "'false'" '"false"' "'off'" '"0"' 2 0.5; do form open "web_search_enabled: $v"; done
form open "autre: 1"
# `web_search_engines: []` ferme aussi (recherche, repli, lecture) : une mise à jour ne rouvre jamais web_fetch là où la liste était vide
form closed-engines "web_search_engines: []"
form closed-engines "web_search_enabled: true
web_search_engines: []"
form closed-engines "web_search_enabled: true
web_search_engines: [ ]   # aucun moteur"
form closed "web_search_enabled: false
web_search_engines: []"   # la cause « éteint » garde son texte
form open "web_search_enabled: true
web_search_engines: [exa]"
form open "web_search_engines: [exa, parallel]"
form open ""
form doubt "web_search_enabled: true
web_search_enabled: false"
form doubt "web_search_enabled: false
web_search_enabled: true"
form doubt "web_search_enabled: [oups"
form doubt "- liste
- au sommet"
form doubt "web_search_enabled: {a: 1}"
form doubt "web_search_enabled: [1]"
form open "web_search_enabled: true
tiers:
  small:
    web_search_enabled: false"
# pas de lecteur disponible : fermé
d=$TMP/nolecteur; mkdir -p "$d"; cp "$TMP/fns.sh" "$d/fns.sh"; printf 'web_search_enabled: true\n' > "$d/config.f"
got=$(PATH=/nonexistent /bin/sh -c '. "$0/fns.sh"; web_search_state "$0/config.f"' "$d" 2>/dev/null); [ "$got" = doubt ] && ok || fail "sans lecteur : « $got » (attendu doubt)"
# QUELLE ligne sort, pour chaque cas : fermé = « turned off », doute = « could not be read with certainty », ouvert = aucune ligne « web reading »
line_of() { # line_of <yaml> <attendu : off|doubt|none> <étiquette>
  for sh_ in sh dash bash; do command -v "$sh_" >/dev/null || continue
    d=$TMP/l-$sh_; mk "$d" ancienne; printf '%s\n' "$1" > "$d/config/config.yaml"; : > "$d/out"; run "$sh_" "$d" non 0 ""
    off=$(grep -c '^SAY web reading: closed, because the previous config.yaml had web_search_enabled turned off (to reopen: set NOKKER_WEB_READ=1 in '"$d"'/.env, then run: docker compose -f '"$d"'/docker-compose.yml up -d)$' "$d/out")
    dbt=$(grep -c '^SAY web reading: closed, because the previous config.yaml could not be read with certainty (to reopen: set NOKKER_WEB_READ=1 in '"$d"'/.env, then run: docker compose -f '"$d"'/docker-compose.yml up -d)$' "$d/out")
    any=$(grep -c 'web reading:' "$d/out")
    case "$2" in
      off)   [ "$off" = 1 ] && [ "$dbt" = 0 ] && [ "$any" = 1 ] && [ "$(rd "$d")" = 0 ] && ok || fail "($sh_ ligne « $3 ») attendu : texte « éteint », obtenu off=$off doute=$dbt";;
      doubt) [ "$dbt" = 1 ] && [ "$off" = 0 ] && [ "$any" = 1 ] && [ "$(rd "$d")" = 0 ] && ok || fail "($sh_ ligne « $3 ») attendu : texte « doute », obtenu off=$off doute=$dbt";;
      none)  [ "$any" = 0 ] && [ "$(rd "$d")" = 1 ] && ok || fail "($sh_ ligne « $3 ») attendu : aucune ligne et lecture ouverte, obtenu $(cat "$d/out"; rd "$d")";;
    esac
  done
}
for v in false False no off Off null '~' '""' 0 0.0 '[]' '{}'; do line_of "web_search_enabled: $v" off "$v"; done
line_of "web_search_enabled:" off "vide"
for v in true yes on 1 "'false'" '"off"'; do line_of "web_search_enabled: $v" none "$v"; done
line_of "autre: 1" none "clé absente"
line_of "web_search_enabled: true
web_search_enabled: false" doubt "clé en double"
line_of "web_search_enabled: [oups" doubt "YAML cassé"
line_of "- liste" doubt "racine en liste"
line_of "web_search_enabled: [1]" doubt "liste non vide"
# aucun lecteur disponible : texte du doute
d=$TMP/l-nolecteur; mk "$d" ancienne; : > "$d/out"
PATH=/nonexistent /bin/sh -c 'DIR=$0; WEBEXT=non; YES=0; msg() { _f=$1; shift; printf -- "$_f" "$@"; }; say() { printf "SAY %s\n" "$(msg "$@")"; }; warn() { :; }; die() { exit 1; }; . "$DIR/../fns.sh"; remember_web_state; choose_web_external; decide_web_read' "$d" >> "$d/out" 2>&1
grep -q 'could not be read with certainty' "$d/out" && [ "$(rd "$d")" = 0 ] && ok || fail "sans lecteur : $(cat "$d/out"; rd "$d")"
# ce que la mise à jour fait de ces formes : false/no/off/null/vide/0 ferment ; 'false' entre guillemets reste ouvert ; clé en double ferme
for pair in "False:0" "no:0" "off:0" "null:0" "~:0" "0:0" "'false':1" "true:1"; do
  v=${pair%:*}; want=${pair##*:}
  d=$TMP/u-$want-$(echo "$v" | tr -c 'a-z0-9' _)
  for sh_ in sh dash bash; do command -v "$sh_" >/dev/null || continue; mk "$d" ancienne; sed -i "s/^web_search_enabled:.*/web_search_enabled: $v/" "$d/config/config.yaml"; : > "$d/out"; run "$sh_" "$d" non 0 ""
    [ "$(rd "$d")" = "$want" ] && ok || fail "($sh_ MAJ avec web_search_enabled: $v) READ=$(rd "$d"), attendu $want"; done
done
# config.yaml non modifié REMPLACÉ par le gabarit livré (web_search_enabled: false) : l'état se lit AVANT, jamais sur le gabarit
d=$TMP/avant; mk "$d" ancienne
"$sh_" -c 'DIR=$0; . "$DIR/../fns.sh"; remember_web_state; cp "$1" "$DIR/config/config.yaml"; echo "$OLD_WEB_STATE"' "$d" "$TPL" > "$d/avant.out" 2>/dev/null
[ "$(cat "$d/avant.out")" = open ] && ok || fail "état relevé après remplacement : $(cat "$d/avant.out")"
# ── UNE seule ligne `false` par clé fermée  : une clé en double est lue par une ancienne version sur sa DERNIÈRE ligne ──
nl() { grep -c "^$2:" "$1/config/config.yaml"; }
for sh_ in sh dash bash; do
  command -v "$sh_" >/dev/null || continue
  for case_ in "false true" "true false" "false false true" "true" "absent"; do
    d=$TMP/dbl-$sh_-$(echo "$case_" | tr -c 'a-z' _); mk "$d" ancienne
    grep -v '^web_search_enabled:' "$d/config/config.yaml" > "$d/c.tmp"; mv "$d/c.tmp" "$d/config/config.yaml"
    [ "$case_" = absent ] || for v in $case_; do echo "web_search_enabled: $v" >> "$d/config/config.yaml"; done
    echo "previews_enabled: true" >> "$d/config/config.yaml"; echo "previews_enabled: false" >> "$d/config/config.yaml"  # aussi en double
    : > "$d/out"; run "$sh_" "$d" non 0 ""
    [ "$(nl "$d" web_search_enabled)" = 1 ] && [ "$(nl "$d" previews_enabled)" = 1 ] && [ "$(cfg "$d" web_search_enabled)" = false ] && [ "$(cfg "$d" previews_enabled)" = false ] \
      && ok || fail "($sh_ doublon [$case_]) $(grep -n '^web_search_enabled\|^previews_enabled' "$d/config/config.yaml")"
    grep -q '^SAY config/config.yaml: web_search_enabled, previews_enabled set to false' "$d/out" && ls "$d/config" | grep -q before-closed && ok || fail "($sh_ doublon [$case_]) ligne ou copie absente : $(cat "$d/out")"
    upd "$d" "$sh_"; [ "$(nl "$d" web_search_enabled)" = 1 ] && ! grep -q '^SAY config/config.yaml' "$d/out" && ok || fail "($sh_ doublon [$case_]) rejeu"
  done
done
echo "web-external.sh : $N contrôles, $FAIL échec(s)"; [ "$FAIL" -eq 0 ] && echo OK
[ "$FAIL" -eq 0 ]
