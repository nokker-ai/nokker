#!/bin/sh
# backup.sh : la sauvegarde ne contient AUCUNE ligne de trace_calls (prompts et réponses, docs/TRACES.md), mais garde la table
# (structure) et toutes les autres données.
#   sh deploy/lokkal/tests/backup-traces.sh      (docker et une image postgres ; PG_IMAGE pour en choisir une)
# La commande de dump est LUE dans backup.sh (jamais recopiée), puis jouée dans un Postgres jetable sans réseau ni volume.
set -eu
HERE=$(cd "$(dirname "$0")/.." && pwd)
PG_IMAGE=${PG_IMAGE:-pgvector/pgvector:pg17}
NAME=nokker-test-backup-traces-$$
MARQUEUR=prompt-secret-de-trace-$$

LIGNE=$(grep -E 'exec -T postgres pg_dump ' "$HERE/backup.sh") || { echo "FAIL pg_dump introuvable dans backup.sh"; exit 1; }
OPTS=$(printf '%s\n' "$LIGNE" | sed -n 's/.*exec -T postgres pg_dump \(.*\) "\$db".*/\1/p')
[ -n "$OPTS" ] || { echo "FAIL options de pg_dump illisibles : $LIGNE"; exit 1; }

docker run -d --rm --network none --tmpfs /var/lib/postgresql/data --name "$NAME" -e POSTGRES_HOST_AUTH_METHOD=trust "$PG_IMAGE" >/dev/null
trap 'docker stop -t 1 "$NAME" >/dev/null 2>&1 || true' EXIT
i=0
until docker exec "$NAME" psql -h 127.0.0.1 -U postgres -Atc 'select 1' >/dev/null 2>&1; do
  i=$((i + 1)); [ $i -lt 60 ] || { echo "FAIL postgres jetable injoignable"; exit 1; }; sleep 1
done
docker exec -i "$NAME" psql -q -v ON_ERROR_STOP=1 -U postgres <<SQL
create database nokker; create database corthexis;
\c nokker
create table trace_calls(id bigserial primary key, prompt jsonb);
create table turns(id bigserial primary key, texte text);
insert into trace_calls(prompt) values ('{"p": "$MARQUEUR"}');
insert into turns(texte) values ('ligne-a-garder');
\c corthexis
create table notes(id bigserial primary key, texte text);
insert into notes(texte) values ('note-a-garder');
SQL

lister() { docker exec "$NAME" sh -c "pg_dump $OPTS $1 | pg_restore --list"; }
contenu() { docker exec "$NAME" sh -c "pg_dump $OPTS $1 | pg_restore -f -"; }
FAIL=0
verifie() { if [ "$2" = "$3" ]; then echo "ok   $1"; else echo "FAIL $1 (attendu $3, vu $2)"; FAIL=1; fi; }
compte() { grep -c "$1" || true; }

verifie "aucune donnée de trace_calls dans le dump" "$(lister nokker | compte 'TABLE DATA public trace_calls')" 0
verifie "aucun prompt de trace en clair" "$(contenu nokker | compte "$MARQUEUR")" 0
verifie "la table trace_calls reste créée à la restauration" "$(lister nokker | compte ' TABLE public trace_calls')" 1
verifie "les tours restent sauvegardés" "$(contenu nokker | compte 'ligne-a-garder')" 1
verifie "la base corthexis (sans trace_calls) se sauvegarde encore" "$(contenu corthexis | compte 'note-a-garder')" 1
[ $FAIL = 0 ] && echo "OK backup-traces"
exit $FAIL
