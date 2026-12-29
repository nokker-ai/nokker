#!/bin/sh
# Sauvegarde et restauration complètes d'une installation Lokkal (~/.nokker), posé par l'installeur à côté d'install.sh.
#   backup.sh backup  [--to <dossier>|s3://<bucket>/<préfixe>] [--keep N] [--encrypt] [--dir ~/.nokker]   (défaut ~/nokker-backups)
#   backup.sh restore <archive>|s3://<bucket>/<clé>              [--yes] [--dir ~/.nokker]
#   backup.sh list    [--to <dossier>|s3://<bucket>/<préfixe>]
# Contenu de l'archive (un seul .tar, chiffré en .tar.enc si une phrase de passe est donnée) : meta, .env, config/,
# state/ (jeton local, coffre local, skills, points de retour), vault/ (parts de déverrouillage et AppRole), les bases
# nokker et corthexis (pg_dump -Fc) et, avec le profil vault, le volume du coffre OpenBao. Ni les dossiers de travail de
# l'utilisateur (ils sont à lui), ni les modèles téléchargés (rechargés au démarrage).
# L'archive contient les secrets de l'installation (.env). Vers un dossier (disque, NAS monté) : 0600, chiffrée avec
# --encrypt ou dès que NOKKER_BACKUP_PASSPHRASE est posée, sinon en clair avec un avertissement. Vers S3 : toujours
# chiffrée. Phrase de passe : NOKKER_BACKUP_PASSPHRASE, sinon demandée au terminal. --keep N vaut pour un dossier et S3.
# list n'a pas besoin d'installation (bucket S3, dossier). Sous WSL, un chemin Windows (C:\…) est traduit (wslpath).
# S3 (tout service compatible) par curl --aws-sigv4, sans autre outil : NOKKER_BACKUP_S3_ENDPOINT (https://…),
# NOKKER_BACKUP_S3_REGION, AWS_ACCESS_KEY_ID, AWS_SECRET_ACCESS_KEY, lus dans l'environnement ou ~/.nokker/backup.env.
# Langue des messages : --lang en|fr > NOKKER_LANG > LC_ALL > LC_MESSAGES > LANG (comme install.sh et la commande nokker).
set -eu

# Langue : même règle et même forme qu'install.sh (formats anglais entre apostrophes, traduction dans fr_text).
lang_of() { case "$1" in [Ff][Rr]*) echo fr;; *) echo en;; esac; }
L=$(lang_of "${NOKKER_LANG:-${LC_ALL:-${LC_MESSAGES:-${LANG:-}}}}")
LANG_OPT=""; n=$#   # --lang retiré des arguments (n'importe où), sa valeur gardée
while [ "$n" -gt 0 ]; do
  a=$1; shift; n=$((n - 1))
  if [ "$a" = --lang ]; then LANG_OPT=${1:-}; [ "$n" -gt 0 ] && { shift; n=$((n - 1)); }
  else set -- "$@" "$a"; fi
done
case "$LANG_OPT" in '') ;; [Ee][Nn]|[Ee][Nn][_-]*) L=en;; [Ff][Rr]|[Ff][Rr][_-]*) L=fr;; *) LANG_OPT="!$LANG_OPT";; esac

# >>> fr_text (catalogue : une ligne par message, format anglais → format français)
fr_text() {
  case "$1" in
    'unknown option: %s') f="option inconnue : %s";;
    '--lang: en or fr expected (got %s)') f="--lang : en ou fr attendu (reçu %s)";;
    '--keep: a number is expected') f="--keep : nombre attendu";;
    'no Lokkal install in %s') f="aucune installation Lokkal dans %s";;
    'postgres image not found in docker-compose.yml') f="image postgres introuvable dans docker-compose.yml";;
    'passphrase required: NOKKER_BACKUP_PASSPHRASE') f="phrase de passe requise : NOKKER_BACKUP_PASSPHRASE";;
    'Backup passphrase: ') f="Phrase de passe de la sauvegarde : ";;
    'empty passphrase') f="phrase de passe vide";;
    'cannot decrypt (passphrase?)') f="déchiffrement impossible (phrase de passe ?)";;
    'openssl is required to encrypt the backup') f="openssl requis pour chiffrer la sauvegarde";;
    'curl is required for S3') f="curl requis pour S3";;
    'postgres is not running (nokker doctor --fix)') f="postgres ne tourne pas (nokker doctor --fix)";;
    'databases (pg_dump)') f="bases (pg_dump)";;
    'files (.env, config, state, vault)') f="fichiers (.env, config, state, vault)";;
    'OpenBao vault (%s, vault stopped during the copy)') f="coffre OpenBao (%s, coffre arrêté le temps de la copie)";;
    'OpenBao vault: container not found; set NOKKER_VAULT_CONTAINER=<name> in .env (backup refused: it would not hold the vault)') f="coffre OpenBao : conteneur introuvable ; poser NOKKER_VAULT_CONTAINER=<nom> dans .env (sauvegarde refusée : elle n'aurait pas le coffre)";;
    'OpenBao vault: the copy is empty or unreadable, backup refused') f="coffre OpenBao : copie vide ou illisible, sauvegarde refusée";;
    'OpenBao vault: %s did not restart, start it by hand') f="coffre OpenBao : %s n'a pas redémarré, à relancer à la main";;
    'OpenBao vault held outside the standard volume: NOT replaced; the saved copy is in %s') f="coffre OpenBao tenu hors du volume standard : PAS remplacé ; la copie sauvegardée est dans %s";;
    'retention: deleted s3://%s/%s') f="rétention : supprimé s3://%s/%s";;
    'backup NOT encrypted (it holds the secrets of the install): do not copy it elsewhere as it is') f="sauvegarde NON chiffrée (contient les secrets de l'installation) : ne la copiez pas ailleurs telle quelle";;
    'backup: %s (%s bytes)') f="sauvegarde : %s (%s octets)";;
    'which archive to restore? (backup.sh list)') f="archive à restaurer ? (backup.sh list)";;
    'not found: %s') f="introuvable : %s";;
    'openssl is required') f="openssl requis";;
    'invalid archive') f="archive invalide";;
    'wrong checksums: damaged archive') f="empreintes incorrectes : archive abîmée";;
    'backup in %s, install in %s: update first (nokker update --version %s)') f="sauvegarde en %s, installation en %s : mettez d'abord à jour (nokker update --version %s)";;
    'not enough disk space in %s: %s MB free, about %s MB needed (nothing was backed up)') f="pas assez de place disque dans %s : %s Mo libres, environ %s Mo nécessaires (rien n'a été sauvegardé)";;
    'backup refused: %s is empty or cannot be read back') f="sauvegarde refusée : %s est vide ou ne se relit pas";;
    'restore: confirm with --yes') f="restauration : confirmez avec --yes";;
    'Replace the data of %s with the backup of %s? [y/N] ') f="Remplacer les données de %s par la sauvegarde du %s ? [o/N] ";;
    'aborted') f="abandon";;
    'stopping Lokkal') f="arrêt de Lokkal";;
    'files') f="fichiers";;
    'databases (postgres volume recreated)') f="bases (volume postgres recréé)";;
    'OpenBao vault') f="coffre OpenBao";;
    'diagnostic traces of model calls are never put in a backup: %s left out') f="traces de diagnostic des appels au modèle, jamais mises dans une sauvegarde : %s laissées de côté";;
    'diagnostic traces of model calls (never in a backup): %s kept from this machine, %s removed because their conversation is not in this backup') f="traces de diagnostic des appels au modèle (jamais dans une sauvegarde) : %s gardées de cette machine, %s retirées car leur conversation n'est pas dans cette sauvegarde";;
    'diagnostic traces of model calls: the current database cannot be read, so the traces it holds will not be kept') f="traces de diagnostic des appels au modèle : la base actuelle ne se lit pas, les traces qu'elle contient ne seront pas gardées";;
    'diagnostic traces of model calls: %s could not be put back; they are in %s (delete this file if you do not need them)') f="traces de diagnostic des appels au modèle : %s n'ont pas pu être remises ; elles sont dans %s (supprimez ce fichier si vous n'en avez pas besoin)";;
    'restarting') f="redémarrage";;
    'restore done (%s, %s): check with nokker doctor') f="restauration terminée (%s, %s) — vérifiez avec : nokker doctor";;
    *) printf '%s' "$1"; return 1;;
  esac
  printf '%s' "$f"
}
# <<< fr_text
msg()  { _f=$1; shift; [ "$L" = fr ] && _f=$(fr_text "$_f" || true); printf -- "$_f" "$@"; }   # msg FORMAT [VALEURS…]
say()  { printf '\033[1m›\033[0m %s\n' "$(msg "$@")"; }
warn() { printf '\033[33m!\033[0m %s\n' "$(msg "$@")" >&2; }
die()  { printf '\033[31m✗\033[0m %s\n' "$(msg "$@")" >&2; exit 1; }
need() { command -v "$1" >/dev/null 2>&1; }
tty_ok() { ( : < /dev/tty ) 2>/dev/null; }   # -r /dev/tty ment sans terminal de contrôle (ssh -T, cron)
usage() {
  if [ "$L" = fr ]; then cat <<'EOF'
Sauvegarde et restauration complètes d'une installation Lokkal (~/.nokker).
  backup.sh backup  [--to <dossier>|s3://<bucket>/<préfixe>] [--keep N] [--encrypt] [--dir ~/.nokker]   (défaut ~/nokker-backups)
  backup.sh restore <archive>|s3://<bucket>/<clé>              [--yes] [--dir ~/.nokker]
  backup.sh list    [--to <dossier>|s3://<bucket>/<préfixe>]
  --lang en|fr      langue des messages (défaut : NOKKER_LANG, LC_ALL, LC_MESSAGES, LANG ; anglais sinon)
L'archive contient les secrets de l'installation (.env) : chiffrée avec --encrypt ou NOKKER_BACKUP_PASSPHRASE, toujours
vers S3. S3 (tout service compatible) : NOKKER_BACKUP_S3_ENDPOINT, NOKKER_BACKUP_S3_REGION, AWS_ACCESS_KEY_ID,
AWS_SECRET_ACCESS_KEY, lus dans l'environnement ou ~/.nokker/backup.env.
EOF
  else cat <<'EOF'
Full backup and restore of a Lokkal install (~/.nokker).
  backup.sh backup  [--to <folder>|s3://<bucket>/<prefix>] [--keep N] [--encrypt] [--dir ~/.nokker]   (default ~/nokker-backups)
  backup.sh restore <archive>|s3://<bucket>/<key>             [--yes] [--dir ~/.nokker]
  backup.sh list    [--to <folder>|s3://<bucket>/<prefix>]
  --lang en|fr      language of the messages (default: NOKKER_LANG, LC_ALL, LC_MESSAGES, LANG; English otherwise)
The archive holds the secrets of the install (.env): encrypted with --encrypt or NOKKER_BACKUP_PASSPHRASE, always for
S3. S3 (any compatible service): NOKKER_BACKUP_S3_ENDPOINT, NOKKER_BACKUP_S3_REGION, AWS_ACCESS_KEY_ID,
AWS_SECRET_ACCESS_KEY, read from the environment or ~/.nokker/backup.env.
EOF
  fi
}
case "$LANG_OPT" in '!'*) die '--lang: en or fr expected (got %s)' "${LANG_OPT#!}";; esac

CMD=${1:-}; [ $# -gt 0 ] && shift
DIR="${HOME}/.nokker"; TO="${HOME}/nokker-backups"   # hors de ~/.nokker : --uninstall --purge ne les efface pas
KEEP=0; YES=0; SRC=""; ENCRYPT=""
while [ $# -gt 0 ]; do
  case "$1" in
    --to) TO=${2:?}; shift 2;;
    --keep) KEEP=${2:?}; shift 2;;
    --dir) DIR=${2:?}; shift 2;;
    --encrypt) ENCRYPT=1; shift;;
    --yes|-y) YES=1; shift;;
    -h|--help) usage; exit 0;;
    -*) die 'unknown option: %s' "$1";;
    *) SRC=$1; shift;;
  esac
done
case "$KEEP" in ''|*[!0-9]*) die '--keep: a number is expected';; esac
winpath() { # chemin Windows (C:\… ou \\serveur\…) sous WSL → chemin Linux
  case "$1" in [A-Za-z]:[\\/]*|\\\\*) need wslpath && wslpath -u "$1" && return 0;; esac; printf '%s\n' "$1"; }
case "$TO" in s3://*) ;; *) TO=$(winpath "$TO");; esac
case "$SRC" in s3://*|'') ;; *) SRC=$(winpath "$SRC");; esac
[ -f "$DIR/backup.env" ] && { set -a; . "$DIR/backup.env"; set +a; }
installed() { # tout sauf `list` : l'installation est nécessaire
  [ -f "$DIR/.env" ] || die 'no Lokkal install in %s' "$DIR"
  PROJECT=$(getv COMPOSE_PROJECT_NAME); PROJECT=${PROJECT:-nokker}
  PGIMG=$(sed -n 's/^ *image: \(pgvector\/pgvector@sha256:[0-9a-f]*\)$/\1/p' "$DIR/docker-compose.yml" | head -1)
  [ -n "$PGIMG" ] || die 'postgres image not found in docker-compose.yml'
}
getv() { sed -n "s/^$1=//p" "$DIR/.env" | tail -1; }
dc() { docker compose -p "$PROJECT" --project-directory "$DIR" -f "$DIR/docker-compose.yml" --env-file "$DIR/.env" "$@"; }
vkey() { # clé de tri semver (préversions comprises) : X Y Z rc sous-rc
  printf '%s\n' "$1" | awk -F'[.-]' '{rc = ($4 == "rc") ? $5 : 999999; printf "%d %d %d %d %d\n", $1, $2, $3, rc, $6}'; }
newer() { [ "$1" != "$2" ] && [ "$(printf '%s %s\n%s %s\n' "$(vkey "$1")" "$1" "$(vkey "$2")" "$2" \
  | sort -n -k1,1 -k2,2 -k3,3 -k4,4 -k5,5 | tail -1 | cut -d' ' -f6)" = "$1" ]; }   # newer A B : A > B

passphrase() {
  [ -n "${NOKKER_BACKUP_PASSPHRASE:-}" ] && return 0
  tty_ok || die 'passphrase required: NOKKER_BACKUP_PASSPHRASE'
  msg 'Backup passphrase: ' > /dev/tty; stty -echo < /dev/tty; read -r NOKKER_BACKUP_PASSPHRASE < /dev/tty
  stty echo < /dev/tty; printf '\n' > /dev/tty; [ -n "$NOKKER_BACKUP_PASSPHRASE" ] || die 'empty passphrase'
  export NOKKER_BACKUP_PASSPHRASE
}
enc() { openssl enc -aes-256-cbc -pbkdf2 -iter 300000 -salt -pass env:NOKKER_BACKUP_PASSPHRASE -in "$1" -out "$2"; }
dec() { openssl enc -d -aes-256-cbc -pbkdf2 -iter 300000 -pass env:NOKKER_BACKUP_PASSPHRASE -in "$1" -out "$2" \
          || die 'cannot decrypt (passphrase?)'; }

# --- S3 ---------------------------------------------------------------------------------------------------------
s3() { # s3 <méthode> <bucket/clé> [curl…]
  _m=$1; _k=$2; shift 2   # noms à part : sh n'a pas de variables locales
  : "${NOKKER_BACKUP_S3_ENDPOINT:?NOKKER_BACKUP_S3_ENDPOINT absent}" "${AWS_ACCESS_KEY_ID:?}" "${AWS_SECRET_ACCESS_KEY:?}"
  curl -fsS -X "$_m" --aws-sigv4 "aws:amz:${NOKKER_BACKUP_S3_REGION:-us-east-1}:s3" \
    --user "$AWS_ACCESS_KEY_ID:$AWS_SECRET_ACCESS_KEY" "${NOKKER_BACKUP_S3_ENDPOINT%/}/$_k" "$@"
}
s3_list() { # s3_list <bucket/préfixe> → clés
  _b=${1%%/*}; _p=${1#"$_b"}; _p=${_p#/}
  s3 GET "$_b?list-type=2&prefix=$_p" | tr '<' '\n' | sed -n 's/^Key>//p'
}

# VAULT-BACKUP-BEGIN (extrait par tests/backup-vault.sh)
vault_cid() { # conteneur du coffre : NOKKER_VAULT_CONTAINER (coffre tenu hors de ce compose), sinon le service openbao
  _n=$(getv NOKKER_VAULT_CONTAINER)
  if [ -n "$_n" ]; then docker inspect -f '{{.Id}}' "$_n" 2>/dev/null || true; else dc ps -aq openbao 2>/dev/null | head -1; fi
}
vault_src() { # vault_src <conteneur> → « bind <dossier> » ou « volume <nom> » : ce qui est RÉELLEMENT monté sur /openbao/file
  docker inspect -f '{{range .Mounts}}{{if eq .Destination "/openbao/file"}}{{.Type}} {{if eq .Type "volume"}}{{.Name}}{{else}}{{.Source}}{{end}}{{end}}{{end}}' "$1"
}
backup_vault() { # backup_vault <archive>. Le dossier copié est lu sur le conteneur, jamais supposé : un coffre déplacé
  # (dossier de l'hôte, compose séparé) donnait une archive de l'ancien volume, sans aucune erreur (22.12.2026).
  _c=$(vault_cid)
  if [ -z "$_c" ]; then
    [ "$(getv NOKKER_SECRETS_PROVIDER)" = openbao ] || return 0
    die 'OpenBao vault: container not found; set NOKKER_VAULT_CONTAINER=<name> in .env (backup refused: it would not hold the vault)'
  fi
  say 'OpenBao vault (%s, vault stopped during the copy)' "$(vault_src "$_c")"
  _up=$(docker inspect -f '{{.State.Running}}' "$_c"); _ok=1
  [ "$_up" = true ] && { docker stop "$_c" >/dev/null || _ok=0; }
  [ "$_ok" = 1 ] && { docker run --rm --network none --user 0 --volumes-from "$_c:ro" --entrypoint tar "$PGIMG" -C /openbao/file -cf - . > "$1" || _ok=0; }
  # Relancé même si la copie a échoué : une sauvegarde ne laisse jamais le coffre arrêté.
  [ "$_up" = true ] && { docker start "$_c" >/dev/null || warn 'OpenBao vault: %s did not restart, start it by hand' "$_c"; }
  # L'archive est RELUE : au moins un fichier non vide. Un code de retour nul ne prouve pas que le coffre est dedans.
  [ "$_ok" = 1 ] && tar -tvf "$1" 2>/dev/null | awk '$1 ~ /^-/ && $3 > 0 {n++} END {exit !n}' \
    || die 'OpenBao vault: the copy is empty or unreadable, backup refused'
}
# VAULT-BACKUP-END

# TRACES-BEGIN (testé par deploy/lokkal/tests/restore-traces.sh)
# trace_calls (docs/TRACES.md) : prompts et réponses gardés pour le diagnostic. Une sauvegarde n'en contient JAMAIS. Une restauration recrée
# la base : sans soin, elle viderait donc la table sans le dire. Les lignes de CETTE machine sont mises de côté (dossier temporaire 0700, effacé
# à la fin), puis remises si leur tour existe dans la base restaurée ; les autres partent avec leur conversation. Les deux nombres sont dits.
TR_COLS="tenant_id, thread_id, turn_index, call_index, account_id, kernel_sha, target, prompt, tools, completion, meta, recorded_at"
tr_psql() { dc exec -T postgres psql -X -q -v ON_ERROR_STOP=1 -U postgres -d nokker -At "$@"; }
tr_count() { # nombre de lignes ; vide si la base ne répond pas ; 0 sans table
  _n=$(tr_psql -c "select to_regclass('public.trace_calls') is not null" </dev/null 2>/dev/null | tr -d ' \r') || _n=""
  case "$_n" in t) tr_psql -c 'select count(*) from trace_calls' </dev/null 2>/dev/null | tr -d ' \r';; f) echo 0;; esac
}
TR_N=0
traces_aside() { # Lokkal arrêté : la base seule est rallumée et lue, avant d'être remplacée
  dc up -d --wait postgres >/dev/null 2>&1 || true
  TR_KO=0; TR_N=$(tr_count); case "$TR_N" in ''|*[!0-9]*) TR_N=0; TR_KO=1;; esac
  if [ "$TR_N" -gt 0 ]; then
    tr_psql -c "copy (select $TR_COLS from trace_calls order by id) to stdout" </dev/null > "$W/traces.copy" 2>/dev/null \
      && [ "$(wc -l < "$W/traces.copy" | tr -d ' ')" = "$TR_N" ] || { TR_KO=1; TR_N=0; }
  fi
  [ "$TR_KO" = 0 ] || warn 'diagnostic traces of model calls: the current database cannot be read, so the traces it holds will not be kept'
}
traces_back() {
  [ "$TR_N" -gt 0 ] || return 0
  _in="where exists (select 1 from turns u where u.thread_id = t9.thread_id and u.turn_index = t9.turn_index)"
  _k=$({ printf '%s\n' "begin; create temp table t9 as select $TR_COLS from trace_calls with no data;" "copy t9 ($TR_COLS) from stdin;"
         cat "$W/traces.copy"; printf '%s\n' '\.' \
           "insert into trace_calls ($TR_COLS) select $TR_COLS from t9 $_in order by recorded_at on conflict do nothing;" \
           "select count(*) from t9 $_in;" 'commit;'
       } | tr_psql 2>/dev/null | tr -d ' \r' | tail -1) || _k=""
  case "$_k" in
    ''|*[!0-9]*) _f="$DIR/trace_calls-$(date -u +%Y%m%dT%H%M%SZ).copy"; cp "$W/traces.copy" "$_f"; chmod 600 "$_f"
      warn 'diagnostic traces of model calls: %s could not be put back; they are in %s (delete this file if you do not need them)' "$TR_N" "$_f";;
    *) say 'diagnostic traces of model calls (never in a backup): %s kept from this machine, %s removed because their conversation is not in this backup' "$_k" "$((TR_N - _k))";;
  esac
}
# TRACES-END

# --- backup -----------------------------------------------------------------------------------------------------
free_mb() { # place libre (Mo) du système de fichiers qui porte $1 (ou son plus proche dossier existant)
  _p=$1; while [ ! -d "$_p" ] && [ "$_p" != / ] && [ "$_p" != . ]; do _p=$(dirname "$_p"); done
  df -Pk "$_p" 2>/dev/null | awk 'NR == 2 {print int($4 / 1024)}'
}
space_check() { # refus net AVANT de commencer plutôt qu'un disque plein : 4 fois la taille des données + 100 Mo
  _db=$(dc exec -T postgres psql -U postgres -Atc 'select coalesce(sum(pg_database_size(datname)), 0) from pg_database' 2>/dev/null | tr -d ' \r' | tail -1)
  case "$_db" in ''|*[!0-9]*) _db=0;; esac
  _fk=$(du -sk "$DIR/state" "$DIR/vault" "$DIR/config" "$DIR/home" 2>/dev/null | awk '{s += $1} END {print s + 0}')
  _need=$(( ( _db / 1048576 + _fk / 1024 ) * 4 + 100 ))
  for _w in "${TMPDIR:-/tmp}" "$([ "$remote" = 1 ] || printf '%s' "$TO")"; do
    [ -n "$_w" ] || continue
    _free=$(free_mb "$_w"); case "$_free" in ''|*[!0-9]*) continue;; esac
    [ "$_free" -ge "$_need" ] || die 'not enough disk space in %s: %s MB free, about %s MB needed (nothing was backed up)' "$_w" "$_free" "$_need"
  done
}
verify_dumps() { # chaque dump est relu par pg_restore --list, les fichiers par tar : un code de retour nul ne prouve rien
  for _d in nokker corthexis; do
    [ -s "$B/db/$_d.dump" ] && dc exec -T postgres pg_restore --list < "$B/db/$_d.dump" >/dev/null 2>&1 \
      || die 'backup refused: %s is empty or cannot be read back' "$_d"
  done
  [ -s "$B/files.tar" ] && tar -tf "$B/files.tar" >/dev/null 2>&1 || die 'backup refused: %s is empty or cannot be read back' files
}
do_backup() {
  case "$TO" in s3://*) remote=1;; *) remote=0;; esac
  if [ "$remote" = 1 ] || [ -n "$ENCRYPT" ] || [ -n "${NOKKER_BACKUP_PASSPHRASE:-}" ]; then
    need openssl || die 'openssl is required to encrypt the backup'; passphrase; ENCRYPT=1
  fi
  need curl || [ "$remote" = 0 ] || die 'curl is required for S3'
  dc ps --status running --services 2>/dev/null | grep -qx postgres || die 'postgres is not running (nokker doctor --fix)'
  space_check
  TS=$(date -u +%Y%m%dT%H%M%SZ); W=$(mktemp -d); trap 'rm -rf "$W"' EXIT; umask 077
  B="$W/nokker-backup-$TS"; mkdir -p "$B/db"
  ver=$(sed -n 's/^NOKKER_VERSION=//p' "$DIR/VERSION" 2>/dev/null || getv NOKKER_VERSION)
  printf '{"format": 1, "created": "%s", "version": "%s", "project": "%s", "profiles": "%s"}\n' \
    "$TS" "$ver" "$PROJECT" "$(getv COMPOSE_PROFILES)" > "$B/meta.json"
  say 'databases (pg_dump)'
  # trace_calls : jamais sauvegardées (bloc TRACES ci-dessus).
  for db in nokker corthexis; do dc exec -T postgres pg_dump -U postgres -Fc --exclude-table-data=trace_calls "$db" > "$B/db/$db.dump"; done
  _n=$(tr_count); case "$_n" in ''|0|*[!0-9]*) ;; *) say 'diagnostic traces of model calls are never put in a backup: %s left out' "$_n";; esac
  dc exec -T postgres pg_dumpall -U postgres --globals-only --no-role-passwords > "$B/db/globals.sql"
  say 'files (.env, config, state, vault)'
  tar -C "$DIR" -cf "$B/files.tar" .env config state vault $( [ -f "$DIR/backup.env" ] && echo backup.env ) $( [ -d "$DIR/home" ] && echo home )
  backup_vault "$B/vault-volume.tar"
  verify_dumps
  ( cd "$B" && sha256sum meta.json files.tar db/* $( [ -f vault-volume.tar ] && echo vault-volume.tar ) > SHA256SUMS ) 2>/dev/null \
    || ( cd "$B" && shasum -a 256 meta.json files.tar db/* $( [ -f vault-volume.tar ] && echo vault-volume.tar ) > SHA256SUMS )
  tar -C "$W" -cf "$W/out.tar" "nokker-backup-$TS"
  name="nokker-backup-$TS.tar"; out="$W/out.tar"
  if [ "$ENCRYPT" = 1 ]; then enc "$W/out.tar" "$W/out.tar.enc"; out="$W/out.tar.enc"; name="$name.enc"; fi
  size=$(wc -c < "$out" | tr -d ' ')
  case "$TO" in
    s3://*) s3 PUT "${TO#s3://}/$name" -T "$out" -o /dev/null; dest="$TO/$name"
       if [ "$KEEP" -gt 0 ]; then
         b=${TO#s3://}; b=${b%%/*}
         s3_list "${TO#s3://}" | grep 'nokker-backup-' | sort -r | tail -n +"$((KEEP + 1))" \
           | while read -r k; do s3 DELETE "$b/$k" -o /dev/null && say 'retention: deleted s3://%s/%s' "$b" "$k"; done
       fi;;
    *) mkdir -p "$TO"; chmod 700 "$TO"; cp "$out" "$TO/$name"; chmod 600 "$TO/$name"; dest="$TO/$name"
       cmp -s "$out" "$dest" || die 'backup refused: %s is empty or cannot be read back' "$dest"
       [ "$ENCRYPT" = 1 ] || warn 'backup NOT encrypted (it holds the secrets of the install): do not copy it elsewhere as it is'
       if [ "$KEEP" -gt 0 ]; then
         ls -1 "$TO"/nokker-backup-*.tar* 2>/dev/null | sort -r | tail -n +"$((KEEP + 1))" | while read -r f; do rm -f "$f"; done
       fi;;
  esac
  say 'backup: %s (%s bytes)' "$dest" "$size"
  [ -z "${NOKKER_BACKUP_RESULT_FILE:-}" ] || printf '%s\n' "$dest" > "$NOKKER_BACKUP_RESULT_FILE"   # chemin pour install.sh --update
}

# --- restore ----------------------------------------------------------------------------------------------------
do_restore() {
  [ -n "$SRC" ] || die 'which archive to restore? (backup.sh list)'
  W=$(mktemp -d); trap 'rm -rf "$W"' EXIT; umask 077
  case "$SRC" in
    s3://*) s3 GET "${SRC#s3://}" -o "$W/in"; base=${SRC##*/};;
    *) [ -f "$SRC" ] || die 'not found: %s' "$SRC"; cp "$SRC" "$W/in"; base=${SRC##*/};;
  esac
  case "$base" in *.enc) need openssl || die 'openssl is required'; passphrase; dec "$W/in" "$W/in.tar";; *) mv "$W/in" "$W/in.tar";; esac
  tar -C "$W" -xf "$W/in.tar"; B=$(ls -d "$W"/nokker-backup-* 2>/dev/null | head -1); [ -d "$B" ] || die 'invalid archive'
  ( cd "$B" && if need sha256sum; then sha256sum -c --quiet SHA256SUMS; else shasum -a 256 -c -q SHA256SUMS; fi ) \
    || die 'wrong checksums: damaged archive'
  bver=$(sed -n 's/.*"version": "\([^"]*\)".*/\1/p' "$B/meta.json")
  iver=$(sed -n 's/^NOKKER_VERSION=//p' "$DIR/VERSION" 2>/dev/null || true)
  # Les migrations ne vont que vers l'avant : une sauvegarde plus récente que le noyau installé ne se restaure pas.
  if [ -n "$bver" ] && [ -n "$iver" ] && newer "$bver" "$iver"; then
    die 'backup in %s, install in %s: update first (nokker update --version %s)' "$bver" "$iver" "$bver"
  fi
  if [ "$YES" != 1 ]; then
    tty_ok || die 'restore: confirm with --yes'
    msg 'Replace the data of %s with the backup of %s? [y/N] ' "$DIR" "$(sed -n 's/.*"created": "\([^"]*\)".*/\1/p' "$B/meta.json")" > /dev/tty
    read -r a < /dev/tty; case "$a" in o|O|oui|Oui|y|Y|yes|Yes) ;; *) die 'aborted';; esac
  fi
  # Services optionnels arrêtés exprès (Bureau…) : restent arrêtés après la restauration (même règle qu'install.sh --update)
  KEEP=$(dc ps -a --format '{{.Service}} {{.State}}' 2>/dev/null | while read -r svc st; do
    case " desktop sites-chrome home-bridge local-llm payagent paychrome testshop " in *" $svc "*)
      case "$st" in exited|created|dead) printf '%s ' "$svc";; esac;; esac; done)
  say 'stopping Lokkal'; dc stop >/dev/null 2>&1 || true
  traces_aside
  say 'files'; rm -rf "${DIR:?}/state" "${DIR:?}/config" "${DIR:?}/vault" "${DIR:?}/home"; tar -C "$DIR" -xpf "$B/files.tar"   # -p : droits d'origine (config/ lisible par les services, malgré umask 077)
  chmod 600 "$DIR/.env"; chmod 755 "$DIR/config"; chmod 644 "$DIR"/config/*
  say 'databases (postgres volume recreated)'
  dc rm -fsv postgres >/dev/null 2>&1 || true; docker volume rm "${PROJECT}_postgres" >/dev/null 2>&1 || true
  dc up -d --wait postgres >/dev/null
  dc run --rm -T roles >/dev/null
  for db in nokker corthexis; do
    dc exec -T postgres pg_restore -U postgres -d "$db" --clean --if-exists --exit-on-error < "$B/db/$db.dump"
  done
  traces_back
  _c=$(vault_cid); _s=""; [ -z "$_c" ] || _s=$(vault_src "$_c")
  if [ -f "$B/vault-volume.tar" ] && { [ "$(getv NOKKER_VAULT_EXTERNAL)" = 1 ] || case "$_s" in ''|"volume ${PROJECT}_vault") false;; esac; }; then
    # Coffre tenu ailleurs (dossier de l'hôte, compose séparé) : peut servir à d'autres et avoir sa propre clé. On ne l'écrase pas.
    mkdir -p "$DIR/vault-restore"; cp "$B/vault-volume.tar" "$DIR/vault-restore/"; chmod 700 "$DIR/vault-restore"
    warn 'OpenBao vault held outside the standard volume: NOT replaced; the saved copy is in %s' "$DIR/vault-restore/vault-volume.tar"
  elif [ -f "$B/vault-volume.tar" ]; then
    say 'OpenBao vault'
    docker volume rm "${PROJECT}_vault" >/dev/null 2>&1 || true; docker volume create "${PROJECT}_vault" >/dev/null
    docker run --rm -i --network none -v "${PROJECT}_vault:/v" --entrypoint tar "$PGIMG" -C /v -xf - < "$B/vault-volume.tar"
  fi
  say 'restarting'
  if [ -n "$KEEP" ]; then
    svcs=""; for s in $(dc config --services); do case " $KEEP " in *" $s "*) ;; *) svcs="$svcs $s";; esac; done
    # shellcheck disable=SC2086
    { dc up -d --wait $svcs >/dev/null 2>&1 || dc up -d $svcs; } && dc create $KEEP >/dev/null 2>&1
  else dc up -d --wait >/dev/null 2>&1 || dc up -d; fi
  say 'restore done (%s, %s): check with nokker doctor' "$bver" "$(sed -n 's/.*"created": "\([^"]*\)".*/\1/p' "$B/meta.json")"
}

do_list() {
  case "$TO" in
    s3://*) b=${TO#s3://}; b=${b%%/*}; s3_list "${TO#s3://}" | grep 'nokker-backup-' | sort -r | sed "s|^|s3://$b/|";;
    *) ls -1 "$TO"/nokker-backup-*.tar* 2>/dev/null | sort -r || true;;
  esac
}

case "$CMD" in
  backup) installed; do_backup;;
  restore) installed; do_restore;;
  list) do_list;;
  *) usage; exit 2;;
esac
