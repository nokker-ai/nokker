#!/bin/sh
# Prouve, DANS de vrais conteneurs, l'isolement du décodeur de notes vocales (docs/VOICE.md) :
#   sh tests/image/voice-isolation.sh <image> [<docker-compose.yml de Lokkal>]
# L'image est celle de la pile (-lokkal). Le script prend du compose livré les services `voice-init` et `voice-decoder` TELS QUELS, et pose à la
# place du noyau un conteneur de remplacement qui porte les réglages du noyau (utilisateur, groupe, volumes de la socket, capacités, racine en
# lecture seule) et une fausse clé secrète dans son environnement. Rien du noyau réel ni de ses données n'est démarré.
# Code de sortie 0 : tout est prouvé ; 1 : au moins un contrôle échoue. Rien n'est écrit hors d'un dossier temporaire et du projet compose jetable.
set -u
IMAGE=${1:?usage: voice-isolation.sh <image> [<docker-compose.yml>]}
HERE=$(cd "$(dirname "$0")" && pwd)
COMPOSE_SRC=${2:-$HERE/../../deploy/lokkal/docker-compose.yml}
[ -f "$COMPOSE_SRC" ] || { echo "compose introuvable : $COMPOSE_SRC" >&2; exit 2; }
TMP=$(mktemp -d)
PROJECT="voiceiso$$"
FAILS=0
CANARY="canari-$$-$(date +%s)"

compose() { docker compose -p "$PROJECT" -f "$TMP/compose.json" "$@"; }
cleanup() { compose down -v --remove-orphans >/dev/null 2>&1; rm -rf "$TMP"; }
trap cleanup EXIT INT TERM

ok()   { printf '  ok    %s\n' "$1"; }
fail() { printf '  ECHEC %s\n' "$1"; FAILS=$((FAILS + 1)); }
# check "<titre>" <service> <programme python> : le programme doit afficher OK en dernière ligne.
check() {
  _out=$(compose exec -T "$2" python3 -c "$3" 2>&1); _last=$(printf '%s\n' "$_out" | tail -n 1)
  if [ "$_last" = "OK" ]; then ok "$1"; else fail "$1 : $(printf '%s' "$_out" | tail -n 3 | tr '\n' ' ')"; fi
}

echo "== préparation : compose réduit tiré du compose livré"
docker run --rm -i --network none -e "CANARY=$CANARY" -e "IMAGE=$IMAGE" -e "TESTS=$HERE" -e "FIXTURES=$HERE/../fixtures/voice" -v "$COMPOSE_SRC:/in.yml:ro" --entrypoint python3 "$IMAGE" - >"$TMP/compose.json" <<'PY'
import json, os, yaml
doc = yaml.safe_load(open("/in.yml", encoding="utf-8"))
svc = doc["services"]
out = {"services": {}, "volumes": {"voice-sock": {}}}
for name in ("voice-init", "voice-decoder"):
    s = dict(svc[name]); s["image"] = os.environ["IMAGE"]; out["services"][name] = s
core = svc["core"]
mine = {"image": os.environ["IMAGE"], "entrypoint": ["python3", "-c", "import time; time.sleep(86400)"], "init": True,
        "user": "20001:20001", "group_add": core.get("group_add", []), "read_only": core.get("read_only", False),
        "cap_drop": core.get("cap_drop", ["ALL"]), "security_opt": core.get("security_opt", []), "tmpfs": ["/tmp"],
        "environment": {"NOKKER_LOCAL_SECRET_KEY": os.environ["CANARY"]},
        "volumes": [v for v in core.get("volumes", []) if str(v).startswith("voice-sock:")] + [os.environ["TESTS"] + ":/t:ro", os.environ["FIXTURES"] + ":/f:ro"]}
out["services"]["core"] = mine
print(json.dumps(out))
PY
[ -s "$TMP/compose.json" ] || { echo "compose réduit vide : abandon" >&2; exit 2; }
compose up -d --wait voice-decoder core >"$TMP/up.log" 2>&1 || { cat "$TMP/up.log" >&2; echo "démarrage impossible" >&2; exit 2; }
HOSTPID=$(docker inspect -f '{{.State.Pid}}' "$(compose ps -q core)")

echo "== depuis le décodeur (conteneur voice-decoder)"
check "utilisateur 10010, groupe 10011" voice-decoder 'import os; assert (os.getuid(), os.getgid()) == (10010, 10011), (os.getuid(), os.getgid()); print("OK")'
check "aucune variable de secret dans son environnement" voice-decoder 'import os, re; bad = [k for k in os.environ if re.search("SECRET|KEY|TOKEN|PASSWORD|DSN|CRED", k, re.I)]; assert not bad, bad; print("OK")'
check "l'environ du noyau est illisible (autre espace de processus, autre uid) : pid hôte $HOSTPID absent, aucun /proc/*/environ ne porte le canari" voice-decoder "
import os
pid = $HOSTPID
assert not os.path.exists(f'/proc/{pid}/environ'), 'visible'
for d in os.listdir('/proc'):
    if d.isdigit():
        try:
            raw = open(f'/proc/{d}/environ', 'rb').read()
        except OSError:
            continue
        assert b'$CANARY' not in raw, d
print('OK')"
check "aucune interface réseau hors lo" voice-decoder 'import os; n = sorted(os.listdir("/sys/class/net")); assert n == ["lo"], n; print("OK")'
check "connexion TCP vers l'extérieur refusée" voice-decoder 'import socket
s = socket.socket(); s.settimeout(3)
try:
    s.connect(("1.1.1.1", 53)); raise SystemExit("connecté")
except OSError:
    print("OK")'
check "envoi UDP vers l'extérieur refusé" voice-decoder 'import socket
s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); s.settimeout(3)
try:
    s.sendto(b"x", ("1.1.1.1", 53)); raise SystemExit("envoyé")
except OSError:
    print("OK")'
check "le nom du noyau ne se résout pas, aucune connexion vers lui" voice-decoder 'import socket
try:
    socket.getaddrinfo("core", 8742); raise SystemExit("résolu")
except OSError:
    print("OK")'
check "écriture hors /tmp refusée, dans /tmp permise" voice-decoder '
for p in ("/etc/voice-probe", "/voice-probe", "/usr/voice-probe", "/opt/voice-probe"):
    try:
        open(p, "w"); raise SystemExit("écriture permise : " + p)
    except OSError:
        pass
open("/tmp/ok", "w").write("x"); print("OK")'
check "seuls /run/voice et /tmp sont des points de montage inscriptibles utiles : aucun montage du noyau" voice-decoder '
mounts = [l.split()[4] for l in open("/proc/self/mountinfo")]
assert not [m for m in mounts if m.startswith(("/opt/data", "/etc/nokker", "/run/nokker-vault", "/var/run/docker"))], mounts
assert "/run/voice" in mounts; print("OK")'

echo "== depuis le noyau (conteneur de remplacement)"
check "de /run, seule la socket est montée" core '
mounts = [l.split()[4] for l in open("/proc/self/mountinfo") if l.split()[4].startswith("/run")]
assert mounts == ["/run/voice"], mounts
import os; assert os.listdir("/run/voice") == ["decoder.sock"], os.listdir("/run/voice"); print("OK")'
check "le noyau n'est pas root et atteint la socket par son groupe" core 'import os, socket
assert os.getuid() == 20001 and 10011 in os.getgroups(), (os.getuid(), os.getgroups())
s = socket.socket(socket.AF_UNIX); s.connect("/run/voice/decoder.sock"); print("OK")'

echo "== de vraies notes et de vrais pièges passent par le service"
_out=$(compose exec -T core python3 /t/voice_real_inputs.py 2>&1); _rc=$?
printf '%s\n' "$_out" | sed 's/^/    /'
if [ "$_rc" -eq 0 ]; then ok "notes et pièges identiques à l'appel direct"; else fail "notes et pièges (code $_rc)"; fi

echo "== trame bloquée : le fils est tué au plafond, le service reste vivant"
check "décodage bloqué tué en moins de 8 s (plafond de 2 s), aucun fils resté" voice-decoder '
import os, time
from nokker.channels import voice_decoder as d, voice_wire as w
t = time.monotonic()
state, _ = d.run_isolated(b"x", "", lambda a, b: (time.sleep(600), (w.OK, b""))[1], limit=2.0)
assert state == w.TIMEOUT and time.monotonic() - t < 8, (state, time.monotonic() - t)
kids = [p for p in os.listdir("/proc") if p.isdigit() and open(f"/proc/{p}/stat").read().rsplit(")", 1)[1].split()[1] == str(os.getpid())]
assert not kids, kids; print("OK")'
check "le service répond encore après (même socket)" core 'from nokker.channels.voice_client import decode_remote
from nokker.channels.audio import VoiceError
try:
    decode_remote(b"pas une note", "")
except VoiceError:
    print("OK")'

echo "== service arrêté : notes refusées, aucun repli dans le noyau"
compose stop voice-decoder >/dev/null 2>&1
check "sans service, la transcription lève VoiceUnavailable (voice_off) et ne décode pas" core 'from nokker.channels.common import FasterWhisperTranscriber
from nokker.channels.audio import VoiceUnavailable
try:
    FasterWhisperTranscriber().transcribe(b"x" * 100, "audio/ogg"); raise SystemExit("lu sans service")
except VoiceUnavailable:
    print("OK")'

echo
if [ "$FAILS" -eq 0 ]; then echo "ISOLEMENT DU DÉCODEUR : PROUVÉ"; exit 0; fi
echo "ISOLEMENT DU DÉCODEUR : $FAILS ÉCHEC(S)"; exit 1
