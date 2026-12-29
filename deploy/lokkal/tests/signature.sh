#!/bin/sh
# install.sh, signature du paquet : bonne, fausse, ou clés publiques introuvables sont trois cas différents (le 403 de Google ne fait plus passer
# une bonne signature pour fausse).
#   sh deploy/lokkal/tests/signature.sh                                    (faux cosign : tri des réponses)
#   COSIGN=/chemin/cosign PIECE=/chemin/paquet.tar.gz sh …/signature.sh    (en plus : vrai cosign, réseau coupé ; PIECE.sigstore.json à côté)
# sig_check et sig_keys sont EXTRAITES de install.sh (marqueurs SIG-BEGIN/END), jamais recopiées.
set -u
HERE=$(cd "$(dirname "$0")/.." && pwd); T=$(mktemp -d); trap 'rm -rf "$T"' EXIT
FAIL=0; N=0
verifie() { N=$((N + 1)); [ "$2" = "$3" ] || { FAIL=$((FAIL + 1)); printf 'FAIL %s (attendu %s, vu %s)\n' "$1" "$3" "$2"; }; }
sed -n '/^# SIG-BEGIN/,/^# SIG-END/p' "$HERE/install.sh" > "$T/sig.sh"; [ -s "$T/sig.sh" ] || { echo "FAIL bloc SIG introuvable"; exit 1; }
ID_RE='^https://github\.com/nokker-ai/nokker/\.github/workflows/lokkal-images\.yml@refs/tags/lokkal-v'
. "$T/sig.sh"
code() { _c=0; sig_check "$@" || _c=$?; echo "$_c"; }

# 1. faux cosign : LOCAL et NET = « ok » ou le message d'erreur rendu ; chaque appel est noté
mkdir -p "$T/bin"; cat > "$T/bin/cosign" <<'EOF'
#!/bin/sh
case " $* " in *" --offline "*) w=local; r=$LOCAL; [ -s "$SIGSTORE_ROOT_FILE" ] && [ -s "$SIGSTORE_REKOR_PUBLIC_KEY" ] && [ -s "$SIGSTORE_CT_LOG_PUBLIC_KEY_FILE" ] || r="cle manquante";; *) w=net; r=$NET;; esac
echo "$w" >> "$JOURNAL"; [ "$r" = ok ] && exit 0; echo "Error: $r" >&2; exit 1
EOF
chmod +x "$T/bin/cosign"; JOURNAL="$T/j"; export JOURNAL LOCAL NET; P0=$PATH; PATH="$T/bin:$PATH"; : > "$T/p"; echo '{}' > "$T/p.sig"
E403='getting Rekor public keys: updating local metadata and targets: error updating to TUF remote mirror: tuf: failed to download 10.root.json: unexpected HTTP status 403'
cas() { LOCAL=$2; NET=$3; : > "$JOURNAL"; verifie "$1" "$(code "$T/p" "$T/p.sig")" "$4"; verifie "$1 : appels" "$(tr '\n' ' ' < "$JOURNAL")" "$5"; }
cas "clés fournies suffisantes, aucun appel réseau" ok "jamais lu" 0 "local "
cas "clés renouvelées, réseau bon" "certificate signed by unknown authority" ok 0 "local net "
cas "clés renouvelées, 403" "certificate signed by unknown authority" "$E403" 3 "local net "
cas "403 d'un mandataire, sans le mot tuf, et clés fournies insuffisantes" "failed to verify certificate: no matching CT log public key" "getting Fulcio roots: Get https://exemple.test/root.json: Forbidden" 3 "local net "
cas "403 nu : 403 Forbidden" "certificate signed by unknown authority" "403 Forbidden" 3 "local net "
cas "403 nu : unexpected HTTP status 403" "certificate signed by unknown authority" "unexpected HTTP status 403" 3 "local net "
cas "réponse 503" "certificate signed by unknown authority" "retrieving trusted root; unexpected status code: 503" 3 "local net "
cas "vieux cosign sans --offline, hors ligne" "unknown flag: --offline" "dial tcp: lookup tuf-repo-cdn.sigstore.dev: no such host" 3 "local net "
cas "contenu changé ET 403 : fausse" 'error verifying bundle: matching bundle to payload: bundle="a", payload="b"' "$E403" 1 "local net "
cas "autre signataire ET 403 : fausse" "none of the expected identities matched what was in the certificate" "$E403" 1 "local net "
cas "refus sans rapport avec le réseau : fausse" "certificate signed by unknown authority" "certificate signed by unknown authority" 1 "local net "
printf '#!/bin/sh\nexit 126\n' > "$T/bin/cosign"; verifie "cosign qui ne s'exécute pas" "$(code "$T/p" "$T/p.sig")" 1
# les trois cas arrivent bien à l'écran, et seuls « vérifiée » et « pas de cosign » laissent poser la commande nokker
grep -q "^  3) die 'package signature: cosign could not get the public keys" "$HERE/install.sh"; verifie "message du cas 3" $? 0
grep -qF '[ $_s = 0 ] || [ $_s = 2 ]; }; then' "$HERE/install.sh"; verifie "commande nokker : 0 ou 2 seulement" $? 0

# 2. vrai cosign, réseau coupé (mandataire fermé)
if [ -n "${COSIGN:-}" ] && [ -n "${PIECE:-}" ]; then
  printf '#!/bin/sh\nexec "%s" "$@"\n' "$COSIGN" > "$T/bin/cosign"
  HOME="$T/home"; HTTPS_PROXY=http://127.0.0.1:9; HTTP_PROXY=$HTTPS_PROXY; export HOME HTTPS_PROXY HTTP_PROXY; mkdir -p "$HOME"
  verifie "vrai cosign : bonne signature" "$(code "$PIECE" "$PIECE.sigstore.json")" 0
  { cat "$PIECE"; echo x; } > "$T/abime"; verifie "vrai cosign : paquet changé" "$(code "$T/abime" "$PIECE.sigstore.json")" 1
  ID_RE='^https://github\.com/autre/'; verifie "vrai cosign : autre signataire" "$(code "$PIECE" "$PIECE.sigstore.json")" 1
else echo "vrai cosign : non joué (COSIGN et PIECE)"; fi
[ $FAIL = 0 ] && echo "signature.sh : $N contrôles OK" || echo "signature.sh : $FAIL échec(s) sur $N"
[ $FAIL = 0 ]
