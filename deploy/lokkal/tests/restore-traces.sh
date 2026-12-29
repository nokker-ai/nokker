#!/bin/sh
# backup.sh restore : les traces de diagnostic de la machine (trace_calls, jamais dans une sauvegarde) sont gardées si leur conversation est dans
# la sauvegarde, retirées sinon, et les deux nombres sont dits. Rien n'est vidé en silence.
#   sh deploy/lokkal/tests/restore-traces.sh      (docker et une image postgres ; PG_IMAGE pour en choisir une)
# Le bloc TRACES et le catalogue sont EXTRAITS de backup.sh, joués contre un Postgres jetable sans réseau ni volume.
set -eu
HERE=$(cd "$(dirname "$0")/.." && pwd); PG_IMAGE=${PG_IMAGE:-pgvector/pgvector:pg17}; NAME=nokker-test-restore-traces-$$
T=$(mktemp -d); trap 'docker stop -t 1 "$NAME" >/dev/null 2>&1 || true; rm -rf "$T"' EXIT
sed -n '/^# TRACES-BEGIN/,/^# TRACES-END/p' "$HERE/backup.sh" > "$T/tr.sh"; [ -s "$T/tr.sh" ] || { echo "FAIL bloc TRACES introuvable"; exit 1; }
docker run -d --rm --network none --tmpfs /var/lib/postgresql/data --name "$NAME" -e POSTGRES_HOST_AUTH_METHOD=trust "$PG_IMAGE" >/dev/null
i=0; until docker exec "$NAME" psql -h 127.0.0.1 -U postgres -Atc 'select 1' >/dev/null 2>&1; do i=$((i + 1)); [ $i -lt 60 ] || { echo "FAIL postgres jetable injoignable"; exit 1; }; sleep 1; done
KO=0   # 1 : base muette
dc() { case "$1" in up) return "$KO";; exec) [ "$KO" = 0 ] || return 1; shift 3; docker exec -i "$NAME" "$@";; esac; }   # exec -T postgres CMD…
say() { f=$1; shift; printf "SAY $f\n" "$@"; }; warn() { f=$1; shift; printf "WARN $f\n" "$@"; }
q() { docker exec "$NAME" psql -v ON_ERROR_STOP=1 -U postgres -d nokker -Atqc "$1"; }
base() { docker exec "$NAME" psql -q -U postgres -c 'drop database if exists nokker' -c 'create database nokker' >/dev/null 2>&1
  q "create table threads(thread_id text primary key); create table turns(thread_id text not null, turn_index int not null, primary key(thread_id, turn_index)); $1" >/dev/null; }
MIG=$(sed -n '/^CREATE TABLE IF NOT EXISTS trace_calls/,$p' "$HERE/../../nokker/store/migrations/045_trace_calls.sql")   # la vraie table, avec ses règles d'accès
lignes() { q "insert into trace_calls(tenant_id,thread_id,turn_index,call_index,prompt,tools,completion,meta,recorded_at) select 't','$1',g,0,jsonb_build_object('t',E'ligne\\n\\ttab \\\\ «é» '||g),'[]','{}','{}',now() - make_interval(mins => 100 - g) from generate_series($2,$3) g" >/dev/null; }
emp() { q "select md5(string_agg((to_jsonb(t) - 'id')::text, '|' order by thread_id, turn_index)) from trace_calls t where thread_id = 'garde'"; }
FAIL=0; verifie() { if [ "$2" = "$3" ]; then echo "ok   $1"; else echo "FAIL $1 (attendu « $3 », vu « $2 »)"; FAIL=1; fi; }
W="$T/w"; DIR="$T/inst"; mkdir -p "$W" "$DIR"; . "$T/tr.sh"
TOURS="insert into turns select 'garde', g from generate_series(1,40) g"

base "$TOURS"; q "$MIG" >/dev/null 2>&1; lignes garde 1 40; lignes parti 1 9; E=$(emp)
traces_aside > "$T/o"; verifie "mise de côté muette" "$(cat "$T/o")" ""
base "$TOURS"; q "$MIG" >/dev/null 2>&1; traces_back > "$T/o"
verifie "lignes gardées" "$(q 'select count(*) from trace_calls')" 40; verifie "contenu identique" "$(emp)" "$E"
verifie "les deux nombres sont dits" "$(cat "$T/o")" "SAY diagnostic traces of model calls (never in a backup): 40 kept from this machine, 9 removed because their conversation is not in this backup"
q "insert into trace_calls(tenant_id,thread_id,turn_index,call_index,prompt,tools,completion,meta) values ('t','garde',41,0,'{}','[]','{}','{}')" >/dev/null && verifie "la suite s'écrit encore" "$(q 'select count(*) from trace_calls')" 41
# archive d'avant l'exclusion (22.12.2026) : elle porte déjà des lignes ; aucun doublon, aucun échec
base "$TOURS"; q "$MIG" >/dev/null 2>&1; lignes garde 1 5; traces_back > "$T/o"; verifie "archive ancienne avec traces : pas de doublon" "$(q 'select count(*) from trace_calls')" 40
# table vide, puis table absente : rien à dire
base "$TOURS"; q "$MIG" >/dev/null 2>&1; { traces_aside; traces_back; } > "$T/o"; verifie "table vide : silence" "$(cat "$T/o")" ""
base "$TOURS"; { traces_aside; traces_back; } > "$T/o"; verifie "table absente : silence" "$(cat "$T/o")" ""
# base restaurée sans la table : les lignes sont gardées dans un fichier 0600, dit
base "$TOURS"; q "$MIG" >/dev/null 2>&1; lignes garde 1 40; traces_aside; base "$TOURS"; traces_back > "$T/o"
verifie "remise impossible : dit" "$(grep -c '^WARN diagnostic traces of model calls: 40 could not be put back; they are in ' "$T/o")" 1
f=$(ls "$DIR"/trace_calls-*.copy); verifie "remise impossible : fichier" "$(wc -l < "$f" | tr -d ' ') $(stat -c %a "$f")" "40 600"
# base actuelle illisible : dit AVANT de la remplacer, la restauration continue
KO=1; { traces_aside; traces_back; } > "$T/o"; verifie "base illisible : dit" "$(grep -c '^WARN diagnostic traces of model calls: the current database cannot be read' "$T/o")" 1
[ $FAIL = 0 ] && echo "OK restore-traces"
exit $FAIL
