#!/bin/sh
# Smoke RÉEL de la variante docker-compose.egress-nokker.yml : le service `egress` (image du noyau, lecture seule, secret
# `file:`) doit DÉMARRER et passer `healthy`, `egress-ca-pub` ne doit contenir que ca.crt. Exige docker compose et l'image
# du noyau en local (NOKKER_VERSION, défaut 0.1.0-rc.9.46-relais ; NOKKER_IMAGE pour un autre dépôt). Ne touche à aucune
# installation : projet jetable `egsmoke<pid>`, dossier d'état temporaire, tout est détruit à la fin (volumes compris).
#   sh deploy/lokkal/tests/egress-nokker-smoke.sh
set -u
HERE=$(cd "$(dirname "$0")/.." && pwd)
VER=${NOKKER_VERSION:-0.1.0-rc.9.46-relais}
TMP=$(mktemp -d); P="egsmoke$$"; FAIL=0
cleanup() { docker compose -p "$P" -f "$HERE/docker-compose.yml" -f "$HERE/docker-compose.egress-nokker.yml" --env-file "$TMP/.env" down -v >/dev/null 2>&1; rm -rf "$TMP"; }
trap cleanup EXIT
fail() { FAIL=$((FAIL + 1)); printf 'FAIL %s\n' "$*"; }
mkdir -p "$TMP/state/egress" "$TMP/config"; chmod 750 "$TMP/state/egress"
printf '{"v":1,"hosts":[]}' > "$TMP/state/egress/ssh-hosts.json"; chmod 640 "$TMP/state/egress/ssh-hosts.json"
KEY=$(head -c 24 /dev/urandom | base64 | tr '+/' '-_' | tr -d '=\n')
( umask 077; printf '%s' "$KEY" > "$TMP/state/egress-control.key" ) && chmod 400 "$TMP/state/egress-control.key"
cat > "$TMP/.env" <<ENV
NOKKER_VERSION=$VER
NOKKER_UID=$(id -u)
NOKKER_GID=$(id -g)
NOKKER_STATE_DIR=$TMP/state
NOKKER_EGRESS_CONTROL_KEY=$KEY
NOKKER_CONFIG_DIR=$TMP/config
NOKKER_INSTANCE=$P
NOKKER_HOST_WORKSPACE=$TMP/workspace
NOKKER_APP_PASSWORD=smoke-factice
NOKKER_OWNER_PASSWORD=smoke-factice
NOKKER_PG_ADMIN_PASSWORD=smoke-factice
NOKKER_APPROVALS_KEY=smoke-factice
NOKKER_LOCAL_SECRET_KEY=smoke-factice
ENV
C="docker compose -p $P -f $HERE/docker-compose.yml -f $HERE/docker-compose.egress-nokker.yml --env-file $TMP/.env"
$C up -d egress > "$TMP/up.log" 2>&1 || { fail "up egress : $(tail -3 "$TMP/up.log" | tr '\n' ' ')"; }
n=0; st=""
while [ $n -lt 30 ]; do
  st=$(docker inspect -f '{{.State.Status}}/{{if .State.Health}}{{.State.Health.Status}}{{end}}' "${P}-egress-1" 2>/dev/null || true)
  [ "$st" = "running/healthy" ] && break; sleep 2; n=$((n + 1))
done
[ "$st" = "running/healthy" ] || fail "egress n'est pas healthy (état : ${st:-absent}) : $(docker logs "${P}-egress-1" 2>&1 | tail -3 | tr '\n' ' ')"
# `egress-ca-pub` : seulement si l'image porte `CertAuthority.publish()` (une image plus ancienne ne publie rien : ignoré).
if docker exec "${P}-egress-1" python3 -c "import nokker.egress.ca as c, sys; sys.exit(0 if hasattr(c.CertAuthority, 'publish') else 1)" 2>/dev/null; then
  files=$(docker exec "${P}-egress-1" ls /var/lib/nokker-egress/ca-pub 2>/dev/null | tr '\n' ' ')
  [ "$files" = "ca.crt " ] || fail "egress-ca-pub contient : '$files' (attendu : ca.crt seul)"
else
  printf 'note : image sans CertAuthority.publish() : contenu de egress-ca-pub non vérifié\n'
fi
[ "$FAIL" -eq 0 ] && printf 'egress-nokker-smoke: ok (%s)\n' "$st" || { printf 'egress-nokker-smoke: %s FAIL\n' "$FAIL"; exit 1; }
