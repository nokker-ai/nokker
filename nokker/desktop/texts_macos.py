"""Textes propres à macOS (M1), à part de `texts.py` pour ne pas défaire l'empreinte déjà relue de celui-ci : un seul ajout, relu et gelé
par HPC (docs/DESKTOP-DIRECT.md §5). Le consentement est lu par la PERSONNE (carte d'inscription) ; les deux autres lignes sont vues du
modèle (état du bureau, refus). Aucune ne dit à la personne de faire quelque chose à son insu : Nokker n'ouvre jamais Réglages Système."""
from __future__ import annotations

CONSENT = ("Sur ce Mac, Nokker Desktop utilisera la permission « Accessibilité » de macOS. Cette permission lui donne la lecture et "
           "l'action sur TOUTES les applis de ce Mac ; c'est Nokker qui se limite aux applis que tu as permises. C'est toi qui "
           "l'accordes, à la main, dans Réglages Système › Confidentialité et sécurité › Accessibilité, à « Nokker Desktop » "
           "(jamais au Terminal) ; Nokker ne l'accorde jamais lui-même. Tu peux la retirer à tout moment.")
CONSENT_EN = ("On this Mac, Nokker Desktop will use the macOS \"Accessibility\" permission. This permission lets it read and act on ALL "
              "the apps on this Mac; Nokker itself keeps to the apps you have allowed. You grant it yourself, by hand, in System "
              "Settings › Privacy & Security › Accessibility, to \"Nokker Desktop\" (never to Terminal); Nokker never grants it "
              "itself. You can remove it at any time.")
# Phrase d'en-tête de la carte d'inscription (tous systèmes), en français et en anglais.
ENROLL_NOTE = "Nokker pourra piloter les applis permises de ce bureau."
ENROLL_NOTE_EN = "Nokker will be able to drive the allowed apps on this desktop."

# Raison d'état (status) : après une mise à jour de Nokker Desktop, macOS peut garder l'ancienne autorisation pour l'ancienne signature.
REASON_WORDS = {
    "a11y_denied_macos": "accessibilité non accordée à « Nokker Desktop » (Réglages Système › Confidentialité et sécurité › "
                         "Accessibilité) ; après une mise à jour de Nokker Desktop, l'autorisation peut être périmée : la personne "
                         "doit la retirer puis la remettre elle-même ; n'ouvre pas Réglages Système et n'y clique pas à sa place",
}
WHY = {
    "screen_locked": "l'écran de la personne est verrouillé : rien n'a été fait ; ne réessaie pas, dis-le-lui",
}

ALL_MACOS_TEXTS = {"CONSENT": CONSENT, "CONSENT_EN": CONSENT_EN, "ENROLL_NOTE": ENROLL_NOTE, "ENROLL_NOTE_EN": ENROLL_NOTE_EN,
                   "REASON_WORDS": REASON_WORDS, "WHY": WHY}
