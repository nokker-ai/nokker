#!/bin/sh
# install.sh --update sauvegarde d'abord (backup.sh de la version cible), refuse de mettre à jour si la sauvegarde échoue, et
# n'y renonce qu'avec --sans-sauvegarde. backup.sh refuse une sauvegarde vide, illisible, ou faite sur un disque trop juste.
#   sh deploy/lokkal/tests/update-backup.sh      (sans Docker : un docker et un df factices, un Postgres imaginaire)
# update_backup est EXTRAITE de install.sh (marqueurs UPDATE-BACKUP-BEGIN/END), jamais recopiée ; backup.sh est lancé tel quel.
set -u
HERE=$(cd "$(dirname "$0")/.." && pwd)
T=$(mktemp -d); trap 'rm -rf "$T"' EXIT
FAIL=0; N=0
ok()   { N=$((N + 1)); }
fail() { N=$((N + 1)); FAIL=$((FAIL + 1)); printf 'FAIL %s\n' "$*"; }
verifie() { if [ "$2" = "$3" ]; then ok; else fail "$1 (attendu « $3 », vu « $2 »)"; fi; }
contient() { case "$2" in *"$3"*) ok;; *) fail "$1 : « $3 » absent de : $2";; esac; }
absent()   { case "$2" in *"$3"*) fail "$1 : « $3 » présent dans : $2";; *) ok;; esac; }

# docker et df factices -------------------------------------------------------------------------------------------
mkdir -p "$T/bin"
cat > "$T/bin/docker" <<'EOF'
#!/bin/sh
while [ $# -gt 0 ] && [ "$1" != --env-file ]; do shift; done; shift 2
case "$*" in
  "ps --status running --services") [ "${FAKE_PG_DOWN:-0}" = 1 ] || echo postgres;;
  "ps -aq openbao") ;;
  *pg_dumpall*) echo "-- globals";;
  *pg_dump\ *) for last; do :; done
    if [ "${FAKE_EMPTY_DB:-}" = "$last" ]; then :
    elif [ "${FAKE_CORRUPT_DB:-}" = "$last" ]; then printf 'garbage'
    else printf 'PGDMP-%s' "$last"; fi;;
  *psql*) echo "${FAKE_DB_BYTES:-1000000}";;
  *pg_restore*--list) d=$(cat); case "$d" in PGDMP*) exit 0;; *) exit 1;; esac;;
esac
EOF
cat > "$T/bin/df" <<'EOF'
#!/bin/sh
echo "Filesystem 1024-blocks Used Available Capacity Mounted on"
echo "fake 99999999 1 ${FAKE_FREE_KB:-90000000} 1% /"
EOF
chmod +x "$T/bin/docker" "$T/bin/df"
PATH="$T/bin:$PATH"; export PATH

# installation factice ---------------------------------------------------------------------------------------------
mkdir_install() { # $1 = dossier
  mkdir -p "$1/state" "$1/config" "$1/vault"
  printf 'NOKKER_VERSION=0.1.0-rc.9.45\nCOMPOSE_PROJECT_NAME=nokkertest\n' > "$1/.env"
  printf 'NOKKER_VERSION=0.1.0-rc.9.45\n' > "$1/VERSION"
  printf '    image: pgvector/pgvector@sha256:%064d\n' 7 > "$1/docker-compose.yml"
  echo secret-de-test > "$1/state/token"; echo "a: 1" > "$1/config/config.yaml"
}
DIR="$T/inst"; mkdir_install "$DIR"
BK="$T/bk.sh"; cp "$HERE/backup.sh" "$BK"
run_backup() { # sortie dans OUT, code dans RC ; $@ = options de backup.sh
  rm -rf "$T/out"; OUT=$(NOKKER_BACKUP_RESULT_FILE="$T/res" sh "$BK" backup --dir "$DIR" --to "$T/out" --lang en "$@" 2>&1); RC=$?
}

# 1. sauvegarde normale ----------------------------------------------------------------------------------------------
rm -f "$T/res"; run_backup
verifie "sauvegarde normale : code" "$RC" 0
ARC=$(cat "$T/res" 2>/dev/null || true)
[ -s "$ARC" ] && ok || fail "sauvegarde normale : l'archive du fichier résultat n'existe pas ou est vide ($ARC)"
LST=$(tar -tf "$ARC" 2>/dev/null || true)
contient "archive : base nokker" "$LST" "db/nokker.dump"
contient "archive : base corthexis" "$LST" "db/corthexis.dump"
contient "archive : fichiers" "$LST" "files.tar"

# 2. un dump vide, un dump illisible, Postgres arrêté : refus, aucune archive ----------------------------------------------
for cas in "FAKE_EMPTY_DB=corthexis" "FAKE_CORRUPT_DB=nokker" "FAKE_PG_DOWN=1"; do
  rm -f "$T/res"; env "$cas" true; ( export "$cas"; run_backup; printf '%s\n%s\n' "$RC" "$OUT" > "$T/r" ); RC=$(sed -n 1p "$T/r"); OUT=$(sed 1d "$T/r")
  [ "$RC" != 0 ] && ok || fail "$cas : la sauvegarde devait être refusée"
  [ ! -s "$T/res" ] && ok || fail "$cas : un chemin d'archive a été rendu malgré le refus"
  [ -z "$(ls "$T/out" 2>/dev/null)" ] && ok || fail "$cas : une archive a été posée malgré le refus"
done
( export FAKE_EMPTY_DB=nokker; run_backup; printf '%s\n' "$OUT" > "$T/r" ); contient "dump vide : message" "$(cat "$T/r")" "backup refused: nokker is empty or cannot be read back"

# 3. disque trop juste : refus net avant de commencer ------------------------------------------------------------------------
( export FAKE_FREE_KB=10 FAKE_DB_BYTES=0; run_backup; printf '%s\n%s\n' "$RC" "$OUT" > "$T/r" ); RC=$(sed -n 1p "$T/r"); OUT=$(sed 1d "$T/r")
[ "$RC" != 0 ] && ok || fail "disque plein : la sauvegarde devait être refusée"
contient "disque plein : message" "$OUT" "not enough disk space"
absent "disque plein : aucun dump commencé" "$OUT" "databases (pg_dump)"

# 2b. la copie posée dans le dossier de destination est comparée à l'original : une copie tronquée est refusée
cat > "$T/bin/cp" <<'EOF'
#!/bin/sh
for last; do :; done
if [ "${FAKE_CP_TRUNC:-0}" = 1 ]; then case "$last" in */out/nokker-backup-*) : > "$last"; exit 0;; esac; fi
exec /bin/cp "$@"
EOF
chmod +x "$T/bin/cp"
( export FAKE_CP_TRUNC=1; run_backup; printf '%s\n%s\n' "$RC" "$OUT" > "$T/r" ); RC=$(sed -n 1p "$T/r"); OUT=$(sed 1d "$T/r")
[ "$RC" != 0 ] && ok || fail "copie tronquée : la sauvegarde devait être refusée"
contient "copie tronquée : message" "$OUT" "backup refused:"

# 4. phrase de passe : archive chiffrée ----------------------------------------------------------------------------------------
if command -v openssl >/dev/null 2>&1; then
  ( export NOKKER_BACKUP_PASSPHRASE=phrase-de-test; rm -f "$T/res"; run_backup; printf '%s\n' "$RC" > "$T/r" )
  verifie "chiffrée : code" "$(cat "$T/r")" 0
  case "$(cat "$T/res" 2>/dev/null)" in *.tar.enc) ok;; *) fail "chiffrée : l'archive devrait finir en .tar.enc ($(cat "$T/res" 2>/dev/null))";; esac
fi

# 5. update_backup (extraite de install.sh) ---------------------------------------------------------------------------------------
sed -n '/^# SIG-BEGIN/,/^# SIG-END/p;/^# UPDATE-BACKUP-BEGIN/,/^# UPDATE-BACKUP-END/p' "$HERE/install.sh" > "$T/ub.sh"
sed -n '/^FIRST_SAFE_VERSION=/,/^defect_notice() {/p;/^defect_notice() {/,/^}/p' "$HERE/install.sh" | awk '!seen[$0]++ || /^}/ || /^  /' >> "$T/ub.sh"
[ -s "$T/ub.sh" ] && ok || fail "update_backup introuvable dans install.sh"
grep -q '^\[ "\$MODE" = update \] && update_backup ' "$HERE/install.sh" && ok || fail "install.sh n'appelle pas update_backup en mode --update"
# elle est appelée AVANT le remplacement des fichiers du paquet
a=$(grep -n '^\[ "\$MODE" = update \] && update_backup ' "$HERE/install.sh" | cut -d: -f1)
b=$(grep -n '^for f in docker-compose.yml initdb sql web VERSION install.sh backup.sh; do rm -rf' "$HERE/install.sh" | cut -d: -f1)
[ -n "$a" ] && [ -n "$b" ] && [ "$a" -lt "$b" ] && ok || fail "la sauvegarde doit précéder le remplacement des fichiers (ligne $a, remplacement $b)"

# version précédente PUBLIÉE : paquet + somme dans une « release » locale (NOKKER_RELEASE_BASE), comme le ferait le retour
REL="$T/rel"; mkdir -p "$REL"; echo "paquet de test" > "$REL/nokker-lokkal-0.1.0-rc.9.45.tar.gz"
sha256sum "$REL/nokker-lokkal-0.1.0-rc.9.45.tar.gz" | sed "s|  .*|  nokker-lokkal-0.1.0-rc.9.45.tar.gz|" > "$REL/nokker-lokkal-0.1.0-rc.9.45.tar.gz.sha256"
NOKKER_RELEASE_BASE="file://$REL"; export NOKKER_RELEASE_BASE
echo o > "$T/tty-oui"; echo n > "$T/tty-non"
harness() { # $1 = backup.sh à lancer, $2 = valeur de NOBACKUP (3e : NORETURN) ; sortie dans OUT, code dans RC
  OUT=$( ( need() { command -v "$1" >/dev/null 2>&1; }; sha256() { sha256sum "$1" | cut -d' ' -f1; }; REPO=test/repo; ID_RE=x
           NORETURN=${3:-0}; YES=${YES:-0}
           msg() { _f=$1; shift; printf -- "$_f" "$@"; }
           # docker compose factice : journal des appels dans $T/compose.log ; FAKE_PG = running (défaut) | stopped | nostart (le démarrage échoue)
           compose() { echo "compose $*" >> "$T/compose.log"
             case "$*" in
               "ps --status running --services") [ "${FAKE_PG:-running}" = running ] && echo postgres; return 0;;
               "up -d --wait postgres") [ "${FAKE_PG:-running}" = nostart ] && return 1; FAKE_PG=running; return 0;;
               "stop postgres") return 0;;
               *) echo "APPEL INATTENDU : $*" >> "$T/compose.log"; return 1;; esac; }
           say()  { printf 'SAY: '; printf -- "$@"; printf '\n'; }
           warn() { printf 'WARN: '; printf -- "$@"; printf '\n'; }
           die()  { printf 'DIE: '; printf -- "$@"; printf '\n'; exit 1; }
           . "$T/ub.sh"; DIR="$DIR"; L=en; NOBACKUP=$2; update_backup "$1"; echo FIN-NORMALE ) 2>&1 ); RC=$?
}
# 5a. sauvegarde réussie : chemin et commande de retour affichés, la mise à jour continue
rm -rf "$T/home"; mkdir "$T/home"; HOME="$T/home"; export HOME
harness "$BK" 0
verifie "update_backup réussie : code" "$RC" 0
contient "update_backup réussie : suite" "$OUT" "FIN-NORMALE"
contient "update_backup réussie : chemin" "$OUT" "backup kept: $T/home/nokker-backups/nokker-backup-"
contient "update_backup réussie : commande de retour" "$OUT" "to go back: first sh \"$DIR/install.sh\" --update --version 0.1.0-rc.9.45 --dir \"$DIR\", then sh \"$DIR/backup-for-return.sh\" restore \"$T/home/nokker-backups/"
# le retour repose l'ancien backup.sh : la restauration se fait avec celui de la version cible, gardé à côté
cmp -s "$DIR/backup-for-return.sh" "$BK" && ok || fail "backup-for-return.sh n'est pas le backup.sh de la version cible"
# 5b. sauvegarde qui échoue : refus net, rien après
( export FAKE_EMPTY_DB=nokker; harness "$BK" 0; printf '%s\n%s\n' "$RC" "$OUT" > "$T/r" ); RC=$(sed -n 1p "$T/r"); OUT=$(sed 1d "$T/r")
verifie "sauvegarde en échec : code" "$RC" 1
contient "sauvegarde en échec : refus" "$OUT" "DIE: backup failed: nothing was updated"
contient "sauvegarde en échec : l'option est nommée" "$OUT" "--no-backup"
absent "sauvegarde en échec : la mise à jour ne continue pas" "$OUT" "FIN-NORMALE"
# 5c. backup.sh absent ou muet : même refus
harness "$T/inexistant.sh" 0
verifie "backup.sh introuvable : code" "$RC" 1
contient "backup.sh introuvable : refus" "$OUT" "DIE: backup failed"
# 5d. --sans-sauvegarde : jamais appelée, avertissement
cat > "$T/spy.sh" <<'EOF'
#!/bin/sh
echo appelé >> "$SPY_LOG"; exit 1
EOF
( export SPY_LOG="$T/spy.log"; harness "$T/spy.sh" 1; printf '%s\n%s\n' "$RC" "$OUT" > "$T/r" ); RC=$(sed -n 1p "$T/r"); OUT=$(sed 1d "$T/r")
verifie "--sans-sauvegarde : code" "$RC" 0
contient "--sans-sauvegarde : avertissement" "$OUT" "WARN: --no-backup: updating WITHOUT a backup"
contient "--sans-sauvegarde : la mise à jour continue" "$OUT" "FIN-NORMALE"
[ ! -e "$T/spy.log" ] && ok || fail "--sans-sauvegarde : backup.sh a été appelé"
# 5a2. la commande de retour AFFICHÉE, copiée depuis la sortie et rejouée telle quelle, vise la bonne installation, même dans un
# dossier qui contient un espace, et ne touche jamais ~/.nokker (une autre installation du même compte)
HOME="$T/home2"; export HOME; mkdir -p "$HOME"; mkdir_install "$HOME/.nokker"; echo "ne-pas-toucher" > "$HOME/.nokker/state/decoy"
DS="$T/mon dossier/inst"; mkdir -p "$T/mon dossier"; mkdir_install "$DS"; echo AVANT > "$DS/state/token"; cp "$BK" "$DS/backup.sh"
DIR_SAVE=$DIR; DIR=$DS
harness "$BK" 0
verifie "retour dans un dossier avec espace : sauvegarde" "$RC" 0
LINE=$(printf '%s\n' "$OUT" | sed -n 's/^SAY: to go back: first //p')
CMD1=${LINE%%, then sh *}; CMD2="sh ${LINE#*, then sh }"
contient "commande 1 : --dir porte le dossier entre guillemets" "$CMD1" "--dir \"$DS\""
contient "commande 2 : --dir porte le dossier entre guillemets" "$CMD2" "--dir \"$DS\""
contient "commande 1 : script entre guillemets" "$CMD1" "sh \"$DS/install.sh\" "
contient "commande 2 : script et archive entre guillemets" "$CMD2" "sh \"$DS/backup-for-return.sh\" restore \"$T/home2/nokker-backups/"
# commande 1 : un installeur factice écrit ses arguments, un par ligne : le dossier avec espace doit arriver en UN argument
cp "$DS/install.sh" "$T/install.keep" 2>/dev/null || true
printf '#!/bin/sh\nfor a; do printf "<%%s>\\n" "$a"; done\n' > "$DS/install.sh"
ARGS=$(eval "$CMD1")
verifie "commande 1 rejouée : arguments" "$ARGS" "<--update>
<--version>
<0.1.0-rc.9.45>
<--dir>
<$DS>"
# commande 2 : sans --yes elle s'arrête à la confirmation DE LA BONNE installation (une mauvaise dirait « no Lokkal install »)
OUT2=$(eval "$CMD2" 2>&1); RC2=$?
verifie "commande 2 rejouée : s'arrête à la confirmation" "$RC2" 1
contient "commande 2 rejouée : bonne installation" "$OUT2" "confirm with --yes"
absent "commande 2 rejouée : pas l'autre installation" "$OUT2" "no Lokkal install"
# avec --yes : restaure la bonne installation (le jeton revient à AVANT), jamais ~/.nokker
echo APRES > "$DS/state/token"
OUT3=$(eval "$CMD2 --yes" 2>&1); RC3=$?
verifie "commande 2 rejouée avec --yes : code" "$RC3" 0
verifie "la bonne installation est restaurée" "$(cat "$DS/state/token")" "AVANT"
verifie "~/.nokker : fichier témoin intact" "$(cat "$HOME/.nokker/state/decoy")" "ne-pas-toucher"
[ ! -e "$HOME/.nokker/vault-restore" ] && ok || fail "~/.nokker a reçu un dossier de restauration"
verifie "~/.nokker : jeton intact" "$(cat "$HOME/.nokker/state/token")" "secret-de-test"
DIR=$DIR_SAVE; HOME="$T/home"; export HOME
# 5a3. un chemin qui contient « " », « $ », « ` », « \ » ou un saut de ligne casserait la ligne recopiée (et $ ou ` pourraient exécuter
# quelque chose) : la sauvegarde est faite, mais le texte « version précédente inconnue » remplace la commande
BS=$(printf '\\')
for car in '"' '$' '`' "$BS" '
'; do
  for ou in dossier archive; do
    nom=$(printf 'x%sy' "$car")
    if [ "$ou" = dossier ]; then DIR="$T/cas-d-$(printf '%s' "$car" | od -An -tx1 | tr -d ' \n')/$nom"; HOME="$T/home3"
    else DIR="$T/inst-ok-$(printf '%s' "$car" | od -An -tx1 | tr -d ' \n')"; HOME="$T/home-$nom"; fi
    export HOME; mkdir -p "$HOME" "$(dirname "$DIR")"; mkdir_install "$DIR"
    NOKKER_TTY="$T/tty-oui"; export NOKKER_TTY; harness "$BK" 0; unset NOKKER_TTY
    lbl="caractère $(printf '%s' "$car" | od -An -c | tr -s ' ' | sed 's/^ //') dans le $ou"
    verifie "$lbl : mise à jour non bloquée" "$RC" 0
    contient "$lbl : sauvegarde faite" "$OUT" "backup kept:"
    contient "$lbl : texte 3d" "$OUT" "the way back cannot be shown safely for this folder or file name: keep this backup, and ask for help before going back"
    absent "$lbl : pas le texte 3b (la version est connue)" "$OUT" "previous version unknown"
    absent "$lbl : aucune commande de retour" "$OUT" "to go back"
  done
done
# un chemin sans ces caractères (espace, apostrophe, accent) garde la commande
DIR="$T/d'un dossier é/inst"; HOME="$T/home4"; export HOME; mkdir -p "$HOME" "$(dirname "$DIR")"; mkdir_install "$DIR"
harness "$BK" 0; contient "espace, apostrophe, accent : commande gardée" "$OUT" "to go back: first sh"
DIR=$DIR_SAVE; HOME="$T/home"; export HOME
# 5d2. version précédente inconnue : texte 3b, jamais « --version ? »
mv "$DIR/VERSION" "$DIR/VERSION.off"
NOKKER_TTY="$T/tty-oui"; export NOKKER_TTY; harness "$BK" 0; unset NOKKER_TTY
verifie "version inconnue : code" "$RC" 0
contient "version inconnue : texte 3b" "$OUT" "previous version unknown: keep this backup, and ask for help before going back"
absent "version inconnue : pas de commande de retour" "$OUT" "to go back"
case "$OUT" in *"?"*) fail "version inconnue : un ? dans la sortie : $OUT";; *) ok;; esac
mv "$DIR/VERSION.off" "$DIR/VERSION"
# 5d3. --no-backup et --sans-sauvegarde : même effet (la ligne d'analyse des options est EXTRAITE d'install.sh)
ARM=$(grep -E '^    --sans-sauvegarde\|--no-backup\) NOBACKUP=1; shift;;' "$HERE/install.sh" || true)
[ -n "$ARM" ] && ok || fail "install.sh : une seule ligne doit porter --sans-sauvegarde et --no-backup"
for opt in --sans-sauvegarde --no-backup --autre; do
  r=$(eval "NOBACKUP=0; set -- '$opt'; while [ \$# -gt 0 ]; do case \"\$1\" in $ARM
    *) shift;; esac; done; echo \$NOBACKUP")
  case "$opt" in --autre) verifie "$opt : sans effet" "$r" 0;; *) verifie "$opt : sans sauvegarde" "$r" 1;; esac
done
# 5d4. la relance ne passe --sans-sauvegarde qu'à un installeur cible qui la connaît (sinon « unknown option » et arrêt)
FWD=$(grep -F -e "grep -q -e '--sans-sauvegarde' \"\$TMP.install.sh\"" "$HERE/install.sh" | sed 's/^ *//' || true)
[ -n "$FWD" ] && ok || fail "install.sh : la relance doit tester que l'installeur cible connaît --sans-sauvegarde"
echo "    --sans-sauvegarde|--no-backup) NOBACKUP=1; shift;;" > "$T/pkg-new.install.sh"; echo "    --yes) YES=1;;" > "$T/pkg-old.install.sh"
for cible in new old; do
  r=$(eval "TMP='$T/pkg-$cible'; NOBACKUP=1; set -- --update --version X; $FWD; echo \"\$*\"")
  if [ $cible = new ]; then verifie "relance vers un installeur qui connaît l'option" "$r" "--update --version X --sans-sauvegarde"
  else verifie "relance vers un installeur plus ancien : option non transmise" "$r" "--update --version X"; fi
done
# 5g. le retour doit être VRAI pour être affiché : le paquet de la version précédente est retéléchargé et vérifié comme le ferait le retour
PUB="$REL"; V=0.1.0-rc.9.45; PK="nokker-lokkal-$V.tar.gz"
scenario() { # $1 = libellé, $2 = base de release, $3 = terminal (fichier ou vide), $4 = NORETURN, $5 = YES ; sortie : OUT, RC
  ( NOKKER_RELEASE_BASE=$2; export NOKKER_RELEASE_BASE; [ -z "$3" ] || { NOKKER_TTY=$3; export NOKKER_TTY; }
    [ -n "$3" ] || { NOKKER_TTY="$T/pas-de-terminal"; export NOKKER_TTY; }
    YES=${5:-0}; export YES; harness "$BK" 0 "${4:-0}"; printf '%s\n%s\n' "$RC" "$OUT" > "$T/r" ); RC=$(sed -n 1p "$T/r"); OUT=$(sed 1d "$T/r"); }
DIR=$DIR_SAVE; HOME="$T/home"; export HOME; mkdir -p "$HOME"
# publiée : la commande est affichée, aucune question
scenario publiée "file://$PUB" "" 0
verifie "publiée : code" "$RC" 0
contient "publiée : commande de retour" "$OUT" "to go back: first sh"
absent "publiée : pas de 3c" "$OUT" "could not be downloaded and checked"
# jamais publiée / réseau coupé : le paquet est introuvable → 3c, puis la confirmation
mkdir -p "$T/rel-vide"
for cas in "jamais publiée|file://$T/rel-vide" "réseau coupé|file://$T/rel-inexistant"; do
  nom=${cas%%|*}; base=${cas#*|}
  scenario "$nom" "$base" "" 0
  verifie "$nom : refus sans terminal ni option" "$RC" 1
  contient "$nom : texte 3c avec la version" "$OUT" "the package of version $V could not be downloaded and checked: without it, you cannot go back on your own. Keep this backup."
  absent "$nom : aucune commande de retour" "$OUT" "to go back"
  contient "$nom : rien n'est mis à jour" "$OUT" "nothing was updated: no way back was found, and this run cannot ask for confirmation (use --no-return to update anyway)"
  scenario "$nom" "$base" "$T/tty-oui" 0
  verifie "$nom : confirmé au terminal : code" "$RC" 0
  contient "$nom : confirmé : 3c affiché avant la question" "$OUT" "could not be downloaded and checked"
  scenario "$nom" "$base" "$T/tty-non" 0
  verifie "$nom : refusé au terminal : code" "$RC" 1
  contient "$nom : refusé : rien n'est mis à jour" "$OUT" "nothing was updated (the backup is kept)"
  scenario "$nom" "$base" "" 1
  verifie "$nom : --sans-retour : code" "$RC" 0
  contient "$nom : --sans-retour : avertissement" "$OUT" "WARN: --no-return: updating without a way back"
  scenario "$nom" "$base" "" 0 1
  verifie "$nom : --yes seul ne confirme PAS" "$RC" 1
done
# somme fausse : le paquet est téléchargé mais ne se vérifie pas
mkdir -p "$T/rel-somme"; cp "$PUB/$PK" "$T/rel-somme/$PK"; echo "0000  $PK" > "$T/rel-somme/$PK.sha256"
scenario somme "file://$T/rel-somme" "" 0
verifie "somme fausse : refus" "$RC" 1
contient "somme fausse : 3c" "$OUT" "could not be downloaded and checked"
# signature : cosign présent. Fausse (ou bundle absent) → pas de retour ; bonne → retour
mkdir -p "$T/cos" "$T/rel-sig"; cp "$PUB/$PK" "$PUB/$PK.sha256" "$T/rel-sig/"
printf '#!/bin/sh\nexit 1\n' > "$T/cos/cosign"; chmod +x "$T/cos/cosign"
( PATH="$T/cos:$PATH"; export PATH; scenario "bundle absent" "file://$T/rel-sig" "" 0; printf '%s\n%s\n' "$RC" "$OUT" > "$T/r2" ); RC=$(sed -n 1p "$T/r2"); OUT=$(sed 1d "$T/r2")
verifie "cosign présent, bundle absent : refus" "$RC" 1
echo '{}' > "$T/rel-sig/$PK.sigstore.json"
( PATH="$T/cos:$PATH"; export PATH; scenario "signature fausse" "file://$T/rel-sig" "" 0; printf '%s\n%s\n' "$RC" "$OUT" > "$T/r2" ); RC=$(sed -n 1p "$T/r2"); OUT=$(sed 1d "$T/r2")
verifie "signature fausse : refus" "$RC" 1
contient "signature fausse : 3c" "$OUT" "could not be downloaded and checked"
printf '#!/bin/sh\nexit 0\n' > "$T/cos/cosign"
( PATH="$T/cos:$PATH"; export PATH; scenario "signature bonne" "file://$T/rel-sig" "" 0; printf '%s\n%s\n' "$RC" "$OUT" > "$T/r2" ); RC=$(sed -n 1p "$T/r2"); OUT=$(sed 1d "$T/r2")
verifie "signature bonne : retour affiché" "$RC" 0
contient "signature bonne : commande" "$OUT" "to go back: first sh"
# cosign « content » mais pièce de signature absente du release : pas de retour (une signature qu'on n'a pas ne se vérifie pas)
rm -f "$T/rel-sig/$PK.sigstore.json"
( PATH="$T/cos:$PATH"; export PATH; scenario "sans bundle" "file://$T/rel-sig" "" 0; printf '%s\n%s\n' "$RC" "$OUT" > "$T/r2" ); RC=$(sed -n 1p "$T/r2"); OUT=$(sed 1d "$T/r2")
verifie "cosign ok mais aucune signature publiée : refus" "$RC" 1
contient "aucune signature publiée : 3c" "$OUT" "could not be downloaded and checked"
# version inconnue : 3b, puis la confirmation ; sans terminal : refus
mv "$DIR/VERSION" "$DIR/VERSION.off"
scenario inconnue "file://$PUB" "" 0
verifie "version inconnue sans terminal : refus" "$RC" 1
contient "version inconnue : 3b" "$OUT" "previous version unknown"
mv "$DIR/VERSION.off" "$DIR/VERSION"
# l'option : même effet sous les deux noms (ligne d'analyse extraite d'install.sh)
ARM2=$(grep -E '^    --sans-retour\|--no-return\) NORETURN=1; shift;;' "$HERE/install.sh" || true)
[ -n "$ARM2" ] && ok || fail "install.sh : une seule ligne doit porter --sans-retour et --no-return"
for opt in --sans-retour --no-return --autre; do
  r=$(eval "NORETURN=0; set -- '$opt'; while [ \$# -gt 0 ]; do case \"\$1\" in $ARM2
    *) shift;; esac; done; echo \$NORETURN")
  case "$opt" in --autre) verifie "$opt : sans effet" "$r" 0;; *) verifie "$opt : confirme" "$r" 1;; esac
done
# la relance ne transmet --sans-retour qu'à un installeur cible qui la connaît
FWD2=$(grep -F -e "grep -q -e '--sans-retour' \"\$TMP.install.sh\"" "$HERE/install.sh" | sed 's/^ *//' || true)
[ -n "$FWD2" ] && ok || fail "install.sh : la relance doit tester que l'installeur cible connaît --sans-retour"
echo "    --sans-retour|--no-return) NORETURN=1; shift;;" > "$T/pkg-new2.install.sh"; echo "    --yes) YES=1;;" > "$T/pkg-old2.install.sh"
for cible in new2 old2; do
  r=$(eval "TMP='$T/pkg-${cible%2}'; TMP='$T/pkg-$cible'; NORETURN=1; set -- --update --version X; $FWD2; echo \"\$*\"")
  if [ $cible = new2 ]; then verifie "relance : option transmise à un installeur qui la connaît" "$r" "--update --version X --sans-retour"
  else verifie "relance : option non transmise à un installeur plus ancien" "$r" "--update --version X"; fi
done
# 5g2. avis « défaut de sécurité connu » : sur une ligne à part, juste après la commande de retour, pour une version antérieure à la première sans défaut
RTXT="version 0.1.0-rc.9.45 has a known security defect: if you go back to it, stop Lokkal whenever you do not need it, and update again as soon as you can."
harness "$BK" 0
contient "avis de défaut : 9.45" "$OUT" "SAY: $RTXT"
case "$OUT" in *"to go back: first"*"$RTXT"*) ok;; *) fail "avis : pas juste après la ligne de retour : $OUT";; esac
mkrel() { # mkrel <version> : un paquet publié de plus (le retour vérifie qu'il se télécharge)
  echo "paquet $1" > "$REL/nokker-lokkal-$1.tar.gz"; ( cd "$REL" && sha256sum "nokker-lokkal-$1.tar.gz" > "nokker-lokkal-$1.tar.gz.sha256" ); }
for v in 0.1.0-rc.9.48.1 0.1.0-rc.9.48.2 0.1.0-rc.9.48.3 0.1.0-rc.9.49 0.1.0-rc.10.1 0.1.0-rc.9.9 0.1.0-rc.9.44 1.0.0 0.1.0-rc.x inconnue; do mkrel "$v"; done
for v in 0.1.0-rc.9.48.1 0.1.0-rc.9.48.2 0.1.0-rc.9.48.3 0.1.0-rc.9.49 0.1.0-rc.10.1 0.1.0-rc.9.9 ; do
  printf 'NOKKER_VERSION=%s\n' "$v" > "$DIR/VERSION"; harness "$BK" 0
  case "$v" in 0.1.0-rc.9.48.1|0.1.0-rc.9.9) want=oui;; *) want=non;; esac
  case "$OUT" in *"known security defect"*) got=oui;; *) got=non;; esac
  verifie "avis de défaut : $v" "$got" "$want"
done
printf 'NOKKER_VERSION=%s\n' "0.1.0-rc.9.44" > "$DIR/VERSION"; harness "$BK" 0; contient "avis de défaut : 9.44" "$OUT" "known security defect"
for v in "1.0.0" "0.1.0-rc.x" "inconnue"; do printf 'NOKKER_VERSION=%s\n' "$v" > "$DIR/VERSION"; harness "$BK" 0; absent "avis : version illisible « $v » : aucun avis" "$OUT" "known security defect"; done
printf 'NOKKER_VERSION=0.1.0-rc.9.45\n' > "$DIR/VERSION"
# l'avis (b) avant la relance d'un installeur plus ancien : défini ET appelé juste après « installer of version »
/usr/bin/grep -A1 "say 'installer of version %s' \"\$VERSION\"" "$HERE/install.sh" | /usr/bin/grep -q 'defect_notice "\$VERSION"' && ok || fail "install.sh : l'avis n'est pas affiché avant la relance d'un autre installeur"
# 5h. Lokkal ARRÊTÉ : seule la base démarre (jamais le noyau ni le relais de l'ancienne version), la sauvegarde se fait, la mise à jour continue
dbtest() { # dbtest <FAKE_PG> <FAKE_EMPTY_DB ou vide> <NOBACKUP> ; journal dans $T/compose.log
  rm -f "$T/compose.log"; touch "$T/compose.log"
  ( export FAKE_PG="$1"; [ -z "$2" ] || export FAKE_EMPTY_DB="$2"; NOKKER_TTY="$T/tty-oui"; export NOKKER_TTY; harness "$BK" "$3"; printf '%s\n%s\n' "$RC" "$OUT" > "$T/r" )
  RC=$(sed -n 1p "$T/r"); OUT=$(sed 1d "$T/r"); LOG=$(cat "$T/compose.log")
}
dbtest stopped "" 0
verifie "arrêté : code" "$RC" 0
contient "arrêté : annonce" "$OUT" "Lokkal is stopped: starting only its database for the backup (Lokkal itself is started after the update, with the new version)"
contient "arrêté : sauvegarde faite" "$OUT" "backup kept:"
contient "arrêté : la mise à jour continue" "$OUT" "FIN-NORMALE"
verifie "arrêté : le journal compose = vérifier, démarrer la base, rien d'autre" "$LOG" "compose ps --status running --services
compose up -d --wait postgres"
case "$LOG" in *core*|*relay*|*"up -d"$'\n'*|*"up -d --wait core"*) fail "arrêté : un autre service a été démarré : $LOG";; *) ok;; esac
dbtest running "" 0
verifie "déjà en marche : rien n'est démarré" "$LOG" "compose ps --status running --services"
contient "déjà en marche : pas d'annonce" "$OUT" "backup kept:"; absent "déjà en marche : pas d'annonce d'arrêt" "$OUT" "Lokkal is stopped"
# la sauvegarde échoue : rien n'est changé, la base est REMISE à l'arrêt, refus net
dbtest stopped nokker 0
verifie "arrêté, sauvegarde en échec : code" "$RC" 1
contient "arrêté, sauvegarde en échec : refus" "$OUT" "DIE: backup failed: nothing was updated"
contient "arrêté, sauvegarde en échec : base arrêtée de nouveau (dit)" "$OUT" "the database is stopped again, as before"
verifie "arrêté, sauvegarde en échec : journal, la base est remise à l'arrêt" "$LOG" "compose ps --status running --services
compose up -d --wait postgres
compose stop postgres"
absent "arrêté, sauvegarde en échec : la mise à jour ne continue pas" "$OUT" "FIN-NORMALE"
# la base ne démarre pas : refus net, rien d'autre tenté, la base remise à l'arrêt
dbtest nostart "" 0
verifie "la base ne démarre pas : code" "$RC" 1
contient "la base ne démarre pas : refus net" "$OUT" "DIE: the database did not start. Nothing was changed and Lokkal stays stopped. Try once more; if it fails again, write to us before going further: beta@nokker.ai"
absent "la base ne démarre pas : aucune sauvegarde tentée" "$OUT" "backing up"
verifie "la base ne démarre pas : journal" "$LOG" "compose ps --status running --services
compose up -d --wait postgres
compose stop postgres"
# --no-backup : aucun appel compose
dbtest stopped "" 1
verifie "--no-backup : aucun appel compose" "$LOG" ""
# 5e. le défaut est AVEC sauvegarde
grep -q 'NOBACKUP=0' "$HERE/install.sh" && ok || fail "le défaut doit être NOBACKUP=0"
# 5f. pas d'installation : pas de sauvegarde (l'erreur propre vient plus bas)
rm -f "$DIR/.env"; ( export SPY_LOG="$T/spy.log"; harness "$T/spy.sh" 0; printf '%s\n' "$RC" > "$T/r" )
verifie "sans installation : code" "$(cat "$T/r")" 0
[ ! -e "$T/spy.log" ] && ok || fail "sans installation : backup.sh a été appelé"

[ $FAIL = 0 ] && echo "update-backup.sh : $N contrôles OK" || echo "update-backup.sh : $N contrôles, $FAIL échec(s)"
exit $FAIL
