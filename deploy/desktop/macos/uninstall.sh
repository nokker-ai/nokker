#!/bin/bash
# Retire le nœud Bureau d'un Mac : service, application, autorisation Accessibilité, état et secrets (clé et jeton du nœud). Démontage M1.
set -uo pipefail
SUPPORT="$HOME/Library/Application Support/nokker-desktop"
PLIST="$HOME/Library/LaunchAgents/ch.nokker.desktop.plist"
launchctl bootout "gui/$(id -u)" "$PLIST" 2>/dev/null
# L'autorisation se retire AVANT de supprimer l'application : tccutil résout le bundle id par l'application installée (mesuré sur un Mac le
# 16.12 : après la suppression, « No such bundle identifier », rien n'est retiré). `All` couvre aussi l'accès aux données d'autres applis.
TCC_OK=1
tccutil reset All ch.nokker.desktop >/dev/null 2>&1 || TCC_OK=0
rm -f "$PLIST" "$HOME/Library/Logs/nokker-desktop.log"
rm -rf "$HOME/Applications/Nokker Desktop.app" "$SUPPORT"
# Preuve : plus aucun reste.
for P in "$PLIST" "$SUPPORT" "$HOME/Applications/Nokker Desktop.app"; do [ -e "$P" ] && { echo "reste : $P" >&2; exit 1; }; done
[ "$TCC_OK" = 1 ] || { echo "Service, application et état retirés, MAIS l'autorisation n'a pas pu l'être (tccutil reset All ch.nokker.desktop a échoué) : retire « Nokker Desktop » à la main dans Réglages Système › Confidentialité et sécurité." >&2; exit 2; }
echo "Nokker Desktop retiré (service, application, autorisations, état, clé et jeton du nœud)."
