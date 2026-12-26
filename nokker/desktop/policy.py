"""Politique du Bureau (docs/DESKTOP.md §3), pure et sans dépendance : applis permises et refusées, classement d'une
action (écrire / envoyer / supprimer), grammaire des touches, champs secrets, mode physique.

Le noyau s'en sert pour la carte (effet de l'appel, AVANT le dépôt dans la file) ; le nœud la rejoue sur l'élément
VIVANT (le nom lu par `expect` doit correspondre, et une touche Entrée sur un bouton d'envoi est refusée)."""
from __future__ import annotations

import re
import unicodedata

from nokker.core.turn import Effect

MODES = ("virtual", "session")
# `ask` (B2b) : en session, le physique n'est permis que pour un pas validé (« Vas-y »), jamais pour une action sans pas.
PHYSICAL = ("never", "allow", "ask")
PHYSICAL_DEFAULT = {"virtual": "allow", "session": "ask"}

# ── applis ──
# Jamais pilotées, quelle que soit la liste de la personne : lanceurs de commandes, mots de passe et clés, réglages,
# verrouillage ; le web passe par sites-chrome ; Nokker lui-même. Les TERMINAUX ne sont plus refusés (décision du
# 16.12.2026) : ils doivent figurer dans la liste de la personne, et chaque saisie ou touche y demande une carte (§3.1).
DENIED_APPS = frozenset({
    # lanceurs de commandes
    "gnome-shell", "krunner", "rofi", "dmenu", "albert", "ulauncher", "xdg-open",
    # mots de passe et clés
    "seahorse", "keepassxc", "keepass", "keepass2", "bitwarden", "1password", "enpass", "kwalletmanager",
    "kwalletmanager5", "gnome-keyring", "secrets", "gnome-passwordsafe", "pass", "qtpass",
    # réglages, administration, verrouillage
    "gnome-control-center", "systemsettings", "systemsettings5", "xfce4-settings-manager", "unity-control-center",
    "gnome-tweaks", "dconf-editor", "gnome-disks", "gparted", "synaptic", "gnome-software", "discover",
    "software-properties-gtk", "pkexec", "polkit-gnome-authentication-agent-1", "gnome-screensaver",
    "xscreensaver", "light-locker", "i3lock", "swaylock", "xfce4-screensaver", "cinnamon-screensaver",
    # navigateurs (le web reste dans sites-chrome et les lanes du navigateur)
    "firefox", "firefox-esr", "chromium", "chromium-browser", "google-chrome", "google-chrome-stable", "chrome",
    "brave", "brave-browser", "microsoft-edge", "opera", "vivaldi", "epiphany", "falkon", "midori", "librewolf",
    "tor-browser",
    # Nokker
    "nokker", "nokker-desktop", "ch.nokker.desktop",
    # ── macOS : identité = BUNDLE ID vérifié par le nœud (jamais le nom ni le titre) ──
    # fenêtres système qui demandent un accord ou une élévation
    "com.apple.usernotificationcenter", "com.apple.coreservices.uiagent", "com.apple.universalaccessauthwarn", "com.apple.tccd",
    "com.apple.securityagent", "com.apple.loginwindow", "com.apple.systempreferences", "com.apple.systemuiserver",
    "com.apple.controlcenter", "com.apple.notificationcenterui", "com.apple.spotlight", "com.apple.dock", "com.apple.coreservices.appleevents",
    # mots de passe et clés
    "com.apple.keychainaccess", "com.apple.passwords", "com.1password.1password", "com.1password.1password7", "com.agilebits.onepassword7",
    "com.agilebits.onepassword-osx", "com.bitwarden.desktop", "org.keepassxc.keepassxc", "com.lastpass.lastpass", "com.dashlane.dashlanephonefinal",
    "com.enpass.enpass", "com.apple.wallet", "com.apple.passbook",
    # administration, installation, exécution de scripts
    "com.apple.activitymonitor", "com.apple.diskutility", "com.apple.installer", "com.apple.softwareupdate", "com.apple.migrateassistant",
    "com.apple.console", "com.apple.maps", "com.apple.scripteditor2", "com.apple.automator", "com.apple.shortcuts", "com.apple.bootcampassistant",
    "com.apple.systeminformation", "com.apple.audio.audiomidisetup", "com.apple.configurator.ui",
    # navigateurs (le web reste dans sites-chrome et les lanes du navigateur)
    "com.apple.safari", "com.google.chrome", "com.google.chrome.canary", "org.mozilla.firefox", "com.microsoft.edgemac", "com.brave.browser",
    "com.operasoftware.opera", "com.vivaldi.vivaldi", "company.thebrowser.browser", "org.chromium.chromium", "org.torproject.torbrowser",
})
# macOS : tout bundle com.apple.* qui n'est pas dans cette liste d'applis au premier plan CONNUES est refusé (agents, démons, panneaux).
APPLE_FOREGROUND_OK = frozenset({
    "com.apple.textedit", "com.apple.notes", "com.apple.finder", "com.apple.calculator", "com.apple.preview", "com.apple.mail",
    "com.apple.mobilesms", "com.apple.ical", "com.apple.reminders", "com.apple.stickies", "com.apple.addressbook",
    "com.apple.dictionary", "com.apple.freeform", "com.apple.terminal", "com.apple.photos", "com.apple.music", "com.apple.tv",
    "com.apple.voicememos", "com.apple.quicktimeplayerx", "com.apple.iwork.pages", "com.apple.iwork.numbers", "com.apple.iwork.keynote",
})
# Terminaux : pilotables seulement s'ils sont dans la liste de la personne ; toute action y est une carte forte.
TERMINAL_APPS = frozenset({
    "gnome-terminal", "gnome-terminal-server", "kgx", "gnome-console", "konsole", "xterm", "uxterm", "rxvt",
    "urxvt", "alacritty", "kitty", "terminator", "tilix", "xfce4-terminal", "lxterminal", "mate-terminal",
    "qterminal", "wezterm", "foot", "guake", "yakuake", "st", "sakura", "terminology", "cool-retro-term", "ptyxis",
    "blackbox",
    # macOS (bundle ids)
    "com.apple.terminal", "com.googlecode.iterm2", "com.mitchellh.ghostty", "dev.warp.warp-stable", "net.kovidgoyal.kitty",
    "org.alacritty", "io.alacritty", "com.github.wez.wezterm", "co.zeit.hyper", "com.termius-dmg.mac", "org.tabby",
})


def is_terminal(app: object) -> bool:
    a = norm_app(app)
    if a in TERMINAL_APPS or a.split("-", 1)[0] in {"org.gnome.terminal", "org.kde.konsole"}:
        return True
    return a.endswith(("-terminal", "terminal")) or a.startswith(("org.gnome.console", "org.gnome.ptyxis"))


def norm_app(name: object) -> str:
    """Nom d'appli comparable : minuscules, sans espaces ni suffixe `.desktop`, sans numéro de version final
    (`python3.12` et `python3` sont la même appli, cas relevé au spike)."""
    s = str(name or "").strip().lower()
    for suffix in (".desktop", ".exe", ".bin"):
        if s.endswith(suffix):
            s = s[: -len(suffix)]
    s = re.sub(r"\s+", "-", s)
    m = re.match(r"^(.*?[a-z]+[0-9]*)\.[0-9]+(?:\.[0-9]+)*$", s)
    return m.group(1) if m else s


def app_verdict(app: object, allowed: tuple[str, ...] | list[str] | frozenset[str],
                terminal: bool = False) -> str | None:
    """None si l'appli est permise ; sinon le code du refus : `app_denied` (liste permanente), `terminal_denied`
    (un terminal, drapeau `local.desktop.terminal` éteint : refusé comme avant la décision du 16.12) ou `app_not_allowed`.
    FERMÉ par défaut (`terminal=False`) : un appelant qui oublie le paramètre ne rend jamais un terminal pilotable. À
    l'inverse `act_class(..., terminal=True)` reste ouvert par défaut : classer un terminal « carte forte » est le côté
    prudent, jamais un droit de plus."""
    a = norm_app(app)
    if not a or a in DENIED_APPS or (a.startswith("com.apple.") and a not in APPLE_FOREGROUND_OK):
        return "app_denied"
    if not terminal and is_terminal(a):
        return "terminal_denied"
    return None if a in {norm_app(x) for x in allowed} else "app_not_allowed"


# ── classement d'une action ──
def _fold(text: object) -> str:
    s = unicodedata.normalize("NFKD", str(text or "")).casefold()
    s = "".join(c for c in s if not unicodedata.combining(c))
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


# Mots entiers, après pliage (minuscules, sans accents) : FR, EN, DE. Une cible dont le nom en contient un change de
# classe ; ni une autorisation « pour cette tâche » ni un mode ne couvrent ces classes.
SEND_WORDS = frozenset({
    "envoyer", "envoie", "envoi", "send", "senden", "absenden", "abschicken", "versenden", "verschicken",
    "publier", "publish", "post", "poster", "posten", "veroffentlichen", "submit", "soumettre", "einreichen",
    "transferer", "transfer", "uberweisen", "partager", "share", "teilen", "signer", "sign",
    "unterschreiben", "unterzeichnen", "tweet", "reply", "repondre", "antworten", "forward", "transferer",
    "weiterleiten", "invite", "inviter", "einladen",
})
# Paiement : classe à part (Effect.SPEND), jamais couverte par un accord de tâche. Ce vocabulaire ne sert qu'à DÉTECTER
# (filet) : dans le doute on classe en paiement, jamais l'inverse. Mots entiers après pliage ; « order » et « commander »
# peuvent désigner autre chose (trier, ordre) : le faux positif coûte une carte, le faux négatif coûte de l'argent.
PAY_WORDS = frozenset({
    "payer", "paye", "paiement", "pay", "payment", "paid", "bezahlen", "bezahle", "zahlen", "zahlung", "bezahlung",
    "acheter", "achat", "achetez", "buy", "purchase", "kaufen", "kauf", "erwerben", "commander", "commande", "order",
    "bestellen", "bestellung", "checkout", "caisse", "kasse", "abonner", "subscribe", "abonnieren", "souscrire",
    "donate", "spenden", "recharger", "topup", "reglement", "wire", "virement", "virer", "ueberweisung",
})
PAY_PHRASES = ("place order", "buy now", "pay now", "jetzt kaufen", "jetzt bezahlen", "zahlungspflichtig",
               "confirmer l achat", "confirm purchase", "top up", "add funds", "ajouter des fonds", "carte bancaire",
               "credit card", "kreditkarte", "mettre a niveau", "upgrade now", "start free trial", "essai gratuit")
DESTROY_WORDS = frozenset({
    "supprimer", "suppression", "delete", "loschen", "entfernen", "remove", "retirer", "effacer", "erase",
    "vider", "empty", "leeren", "corbeille", "trash", "papierkorb", "discard", "verwerfen", "jeter", "rejeter",
    "abandonner", "ecraser", "overwrite", "uberschreiben", "remplacer", "replace", "ersetzen", "formater", "format",
    "formatieren", "desinstaller", "uninstall", "deinstallieren", "purge", "purger", "wipe", "reset",
    "reinitialiser", "zurucksetzen", "destroy", "detruire",
})
# Locutions qui détruisent sans mot ci-dessus : « ne pas enregistrer » ferme sans garder les modifications.
DESTROY_PHRASES = ("ne pas enregistrer", "don t save", "dont save", "do not save", "nicht speichern",
                   "close without saving", "fermer sans enregistrer", "ohne speichern")
CLICKABLE_ROLES = frozenset({"button", "push button", "toggle button", "menu item", "menuitem", "check menu item",
                             "radio menu item", "link", "split button", "menu button", "tab", "page tab"})


def target_class(role: object, name: object) -> Effect:
    """Effet d'un CLIC sur (rôle, nom) : SEND_EXTERNAL, DESTRUCTIVE ou WRITE. Un élément cliquable sans nom lisible
    est classé au plus haut (envoi) : on ne sait pas ce qu'il fait."""
    folded = _fold(name)
    words = set(folded.split())
    if any(p in folded for p in DESTROY_PHRASES) or words & DESTROY_WORDS:
        return Effect.DESTRUCTIVE
    if words & PAY_WORDS or any(p in folded for p in PAY_PHRASES):
        return Effect.SPEND
    if words & SEND_WORDS:
        return Effect.SEND_EXTERNAL
    if not folded and str(role or "").strip().lower() in CLICKABLE_ROLES:
        return Effect.SEND_EXTERNAL
    return Effect.WRITE


# ── touches ──
_MODS = ("cmd", "ctrl", "shift", "alt")  # cmd : macOS seulement (le nœud Linux la refuse) ; l'ordre fixe la forme normalisée
_MOD_ALIASES = {"control": "ctrl", "ctl": "ctrl", "maj": "shift", "option": "alt", "opt": "alt", "command": "cmd"}
_NAMED = frozenset({
    "return", "enter", "tab", "escape", "esc", "backspace", "delete", "del", "space", "home", "end", "pageup",
    "pagedown", "up", "down", "left", "right", "insert", "menu", *(f"f{i}" for i in range(1, 13)),
})
_KEY_ALIASES = {"esc": "escape", "del": "delete", "enter": "return"}
# Toujours interdits : système, bureau, changement de console, exécution.
_FORBIDDEN = frozenset({"alt+f2", "alt+f4", "alt+tab", "alt+shift+tab", "ctrl+escape", "alt+f1", "alt+space",
                        # macOS : quitter, forcer à quitter, fermer la session, verrouiller, Spotlight, changer d'appli, vider la corbeille
                        "cmd+q", "cmd+shift+q", "cmd+shift+alt+q", "cmd+ctrl+q", "cmd+alt+escape", "cmd+space", "cmd+tab", "cmd+shift+tab",
                        "cmd+shift+delete", "cmd+shift+backspace", "cmd+shift+alt+delete", "cmd+shift+alt+backspace"})


def parse_keys(keys: object) -> str | None:
    """Combinaison normalisée (`ctrl+shift+s`) ou None si elle sort de la grammaire fermée : modificateurs ctrl,
    shift, alt (chacun une fois, dans cet ordre), puis UNE touche nommée ou UN caractère imprimable. Interdits :
    super/meta/hyper, ctrl+alt+…, et les raccourcis du système (`_FORBIDDEN`)."""
    raw = str(keys or "").strip()
    if not raw or len(raw) > 40:
        return None
    parts = [p.strip() for p in raw.split("+")] if raw != "+" else ["+"]
    if raw.endswith("++"):  # « ctrl++ » : la touche est « + »
        parts = [p.strip() for p in raw[:-2].split("+")] + ["+"]
    if any(not p for p in parts):
        return None
    *mods, key = parts
    norm_mods = []
    for m in mods:
        m = _MOD_ALIASES.get(m.lower(), m.lower())
        if m not in _MODS or m in norm_mods:
            return None
        norm_mods.append(m)
    if "ctrl" in norm_mods and "alt" in norm_mods:
        return None
    k = key.lower() if len(key) > 1 else key
    k = _KEY_ALIASES.get(k, k)
    if len(k) > 1 and k not in _NAMED:
        return None
    if len(k) == 1 and (not k.isprintable() or k.isspace()):
        return None
    combo = "+".join([*sorted(norm_mods, key=_MODS.index), k.lower() if len(k) == 1 and norm_mods else k])
    return None if combo.lower() in _FORBIDDEN else combo


def keys_class(combo: str) -> Effect:
    """Effet d'une combinaison déjà normalisée : Suppr = destruction ; ctrl+Entrée = envoi (messageries, formulaires) ;
    le reste écrit. Une Entrée seule est revue sur le nœud (élément qui a le focus)."""
    parts = combo.split("+")
    key, mods = parts[-1].lower(), set(parts[:-1])
    if key == "delete" or (key == "backspace" and "cmd" in mods):  # macOS : cmd+Suppr = Mettre à la corbeille
        return Effect.DESTRUCTIVE
    if key == "return" and ("ctrl" in mods or "alt" in mods or "cmd" in mods):
        return Effect.SEND_EXTERNAL
    return Effect.WRITE


# Entrée (ou un saut de ligne) dans un champ de saisie ENVOIE dans une messagerie, un mail, un chat, un navigateur : classe ENVOI
# (sa carte) PAR DÉFAUT et pour toute appli inconnue. Exceptions en écriture ordinaire, liste FERMÉE relue par le nœud d'après la
# fenêtre et l'élément réellement au premier plan : calculatrice, dialogue de fichier, corps d'un éditeur de texte (PAS la recherche d'un
# gestionnaire de fichiers : Entrée y ouvre le premier résultat, qui peut lancer un exécutable). Le modèle ne peut qu'AJOUTER une carte (`send: true`), jamais en retirer une.
CALC_APPS = frozenset({"gnome-calculator", "galculator", "kcalc", "mate-calc", "xcalc", "qalculate-gtk", "calculator",
                       "com.apple.calculator"})  # macOS : ni éditeur ni dialogue de fichier tant que le spike n'a pas mesuré (Entrée = carte)
EDITOR_APPS = frozenset({"mousepad", "gnome-text-editor", "gedit", "kate", "kwrite", "pluma", "xed", "leafpad", "featherpad",
                         "libreoffice-writer", "writer"})
# Dialogue de fichier : LISTE BLANCHE d'applis (toute appli inconnue, messagerie ou navigateur, y compris celles qu'on ne connaît pas
# encore, reste en envoi). Éditeurs, suite bureautique, retouche, visionneuses.
FILE_DIALOG_APPS = EDITOR_APPS | frozenset({
    "libreoffice", "soffice", "libreoffice-calc", "libreoffice-impress", "libreoffice-draw", "libreoffice-math", "libreoffice-base",
    "calc", "impress", "draw", "gimp", "inkscape", "krita", "evince", "okular", "atril", "zathura", "eog", "ristretto", "gwenview",
    "xviewer", "shotwell", "file-roller", "ark", "xarchiver", "vlc", "totem", "celluloid"})
FILE_DIALOG_TITLES = frozenset({"save as", "save", "open", "open file", "open files", "open folder", "select folder", "save file",
                                "choose file", "choose a file", "select a file", "enregistrer sous", "enregistrer", "ouvrir",
                                "ouvrir un fichier", "ouvrir des fichiers", "choisir un fichier", "sélectionner un dossier"})


def line_break_in(text: object) -> bool:
    return isinstance(text, str) and any(c in text for c in _LINE_BREAKS)


def enter_context_ok(app: object, title: object, role: object, name: object, path: object = None) -> bool:
    """Entrée ou saut de ligne sans carte d'envoi : seulement dans un des 3 cas fermés ; sinon (messagerie, mail, chat, navigateur,
    rôle introuvable) c'est un ENVOI. `path` : chemin d'accessibilité de l'élément (liste de str) quand on le connaît."""
    a, t = norm_app(app), str(title or "").strip().casefold()
    r, n = str(role or "").lower(), str(name or "").casefold()
    names = [str(x) for x in path] if isinstance(path, (list, tuple)) else None
    if a in CALC_APPS:
        return True
    # Dialogue de fichier : le titre SEUL ne suffit jamais (celui d'une messagerie reprend le nom de la conversation, qu'un tiers
    # peut appeler « Enregistrer ») : il faut le chemin a11y CONNU d'un vrai dialogue, et une appli de la LISTE BLANCHE (`FILE_DIALOG_APPS`).
    if t in FILE_DIALOG_TITLES and names is not None and any(x.startswith("dialog:") for x in names) \
            and a in FILE_DIALOG_APPS:
        return True
    if a in EDITOR_APPS and r == "textfield" and not n and t not in FILE_DIALOG_TITLES:
        return names is None or ("scrollarea" in names and not any(x.startswith(("dialog", "toolbar")) for x in names))
    return False


def act_class(arguments: dict, terminal: bool = True) -> Effect:
    """Effet d'un appel `desktop_act` (pour `ToolSpec.effect_of`, donc pour la carte) : d'après l'action, la cible
    attendue (`expect_role`, `expect_name`) et les touches. Arguments illisibles : l'appelant retombe sur l'effet
    déclaré de l'outil (le plus prudent)."""
    action = str(arguments.get("action") or "")
    if terminal and is_terminal(arguments.get("app")) and action in ("click", "type", "set_value", "select", "check", "press"):
        return Effect.DESTRUCTIVE  # terminal : une carte forte à CHAQUE saisie ou touche, jamais couverte par une règle
    if action == "click":
        return target_class(arguments.get("expect_role"), arguments.get("expect_name"))
    if action == "press":
        combo = parse_keys(arguments.get("keys"))
        if combo is None:
            raise ValueError("touches illisibles")
        if arguments.get("send") is True and is_enter_key(str(arguments.get("keys") or "")):
            return Effect.SEND_EXTERNAL  # le modèle demande l'envoi : la carte d'envoi ; le nœud relit le reste
        return keys_class(combo)
    if action in ("type", "set_value", "select", "check"):
        if arguments.get("send") is True and line_break_in(arguments.get("text")):
            return Effect.SEND_EXTERNAL
        return Effect.WRITE
    raise ValueError(f"action inconnue : {action!r}")


DO_MAX_STEPS = 8
DO_OPS = ("launch", "wait", "focus", "click", "type", "set_value", "select", "check", "press")
_DO_STEP_KEYS = ("op", "window", "app", "role", "name", "text", "keys", "checked", "timeout_s")


_ENTER_KEYS = frozenset({"return", "enter", "kp_enter", "iso_enter", "numpadenter", "cr", "lf"})
_LINE_BREAKS = ("\n", "\r", "\u2028", "\u2029", "\u0085", "\x0b", "\x0c")


def is_enter_key(keys: str) -> bool:
    """Entrée, avec ou sans modificateur : dans un champ de saisie elle ENVOIE (messagerie) : jamais dans une suite."""
    parts = [k.strip().lower() for k in keys.replace("-", "+").split("+")]
    if any(k in _ENTER_KEYS for k in parts):
        return True
    # ctrl+m = CR, ctrl+j = LF : certaines applis les traitent comme Entrée
    return any(k in ("ctrl", "control", "ctl") for k in parts) and any(k in ("m", "j") for k in parts)


def do_steps(raw: object) -> tuple[list[dict], str | None]:
    """Normalise la suite d'un `desktop_do` et la classe AVANT tout envoi au nœud : (pas, code du refus ou None).
    Refus : forme illisible (`do_bad_step`), plus d'une appli (`do_mixed_apps`), un pas qui exige SA carte : terminal, envoi,
    suppression, paiement, touche sensible (`do_needs_own_card`). Tout le reste est une écriture ordinaire."""
    if not isinstance(raw, list) or not 1 <= len(raw) <= DO_MAX_STEPS or not all(isinstance(s, dict) for s in raw):
        return [], "do_bad_step"
    steps: list[dict] = []
    for s in raw:
        st = {k: s[k] for k in _DO_STEP_KEYS if k in s}
        op, app = st.get("op"), st.get("app")
        if op not in DO_OPS or not isinstance(app, str) or not norm_app(app):
            return [], "do_bad_step"
        for k in ("window", "role", "name", "text", "keys"):
            if k in st and not isinstance(st[k], str):
                return [], "do_bad_step"
        if "text" in st and len(st["text"]) > 4096:
            return [], "do_bad_step"
        txt = st.get("text")
        if isinstance(txt, str):
            if any(c in txt for c in _LINE_BREAKS):
                return steps, "do_needs_own_card"  # un saut de ligne dans un champ peut envoyer : sa propre carte
            if any(unicodedata.category(c) in ("Cc", "Cf") for c in txt):
                return [], "do_bad_step"  # bidi, largeur nulle… : la carte afficherait autre chose que ce qui est tapé
        if "checked" in st and not isinstance(st["checked"], bool):
            return [], "do_bad_step"
        if "timeout_s" in st and (isinstance(st["timeout_s"], bool) or not isinstance(st["timeout_s"], int)):
            return [], "do_bad_step"
        if op in ("click", "type", "set_value", "select", "check") and not st.get("role"):
            return [], "do_bad_step"
        if op in ("type", "set_value", "select") and not isinstance(st.get("text"), str):
            return [], "do_bad_step"
        if op == "check" and "checked" not in st:
            return [], "do_bad_step"
        if op == "press" and not st.get("keys"):
            return [], "do_bad_step"
        steps.append(st)
    if len({norm_app(s["app"]) for s in steps}) != 1:
        return [], "do_mixed_apps"
    for s in steps:
        if is_terminal(s["app"]):
            return steps, "do_needs_own_card"
        if s["op"] == "press" and is_enter_key(str(s.get("keys") or "")):
            return steps, "do_needs_own_card"
        if s["op"] in ("click", "type", "set_value", "select", "check", "press"):
            try:
                cls = act_class({"action": s["op"], "app": s["app"], "expect_role": s.get("role"),
                                 "expect_name": s.get("name"), "keys": s.get("keys")}, terminal=False)
            except ValueError:
                return steps, "do_bad_step"
            if cls is not Effect.WRITE:
                return steps, "do_needs_own_card"
    return steps, None


def desktop_subject(tool: str, arguments: dict) -> str | None:
    """Sujet d'une règle de permission pour un appel du bureau : `appli:classe`. L'appli est celle qu'annonce l'appel
    (`app` pour launch ; sinon la fenêtre est inconnue du noyau, d'où `*` : une règle par appli ne couvre alors que
    launch). Classe : write | send_external | destructive."""
    a = arguments or {}
    if tool == "desktop_do":  # une suite = UNE appli, des écritures ordinaires : la règle « pour cette tâche dans <appli> »
        steps, code = do_steps(a.get("steps"))
        return f"{norm_app(steps[0]['app'])}:write" if steps and code is None else None
    if tool == "desktop_open":
        app = norm_app(a.get("app")) if a.get("action") == "launch" else ""
        return f"{app or '*'}:write"
    try:
        cls = act_class(a)
    except ValueError:
        return None
    if is_terminal(a.get("app")) and a.get("action") != "launch":
        return f"{norm_app(a.get('app'))}:terminal"
    return f"{norm_app(a.get('app')) or '*'}:{cls.value}"


# ── champs secrets ──
SECRET_ROLES = frozenset({"password text", "passwordtext", "password"})
_SECRET_NAME = re.compile(r"(mot de passe|\bmdp\b|password|passwort|kennwort|passphrase|passcode|\bpin\b|\bcvc\b|"
                          r"\bcvv\b|code secret|code de s[ée]curit[ée]|security code|sicherheitscode|"
                          r"code de v[ée]rification|verification code|best[äa]tigungscode|\bsecret\b|\botp\b|"
                          r"\b2fa\b|\btan\b)", re.IGNORECASE)


def is_secret_field(role: object, name: object, states: object = ()) -> bool:
    """Champ secret : état `secure`, rôle de mot de passe, ou nom qui le dit (un `Gtk.Entry` masqué n'est pas `secure`
    et l'amont l'expose en clair : relevé au spike)."""
    st = {str(s).lower() for s in (states or ())}
    if "secure" in st or "protected" in st:
        return True
    if str(role or "").strip().lower() in SECRET_ROLES:
        return True
    return bool(_SECRET_NAME.search(unicodedata.normalize("NFKC", str(name or ""))))


def physical_mode(policy: object, mode: str) -> str:
    """`allow` ou `never` : la valeur réglée si elle est connue, sinon le défaut du mode (session : never)."""
    p = str(policy or "").strip().lower()
    if p == "ask" and mode != "session":
        return PHYSICAL_DEFAULT.get(mode, "never")  # `ask` n'a de sens qu'avec un pas : seulement en session
    return p if p in PHYSICAL else PHYSICAL_DEFAULT.get(mode, "never")


# ── commandes à risque dans un terminal (avertissement en tête de la carte ; elle reste obligatoire pour TOUTE commande) ──
_RISKS = (
    ("rm_recursive", re.compile(r"(?:^|[\s;&|(])rm\s+(?:-[a-zA-Z]*[rR][a-zA-Z]*|--recursive)\b")),
    ("dd", re.compile(r"(?:^|[\s;&|(])dd\s+[^|;&]*\bof=")),
    ("mkfs", re.compile(r"(?:^|[\s;&|(])(?:mkfs(?:\.[a-z0-9]+)?|wipefs|fdisk|parted|mkswap)\b")),
    ("chmod_r", re.compile(r"(?:^|[\s;&|(])(?:chmod|chown|chgrp)\s+(?:-[a-zA-Z]*R[a-zA-Z]*|--recursive)\b")),
    ("pipe_sh", re.compile(r"\b(?:curl|wget|fetch)\b[^|;&]*\|\s*(?:sudo\s+)?(?:ba|z|da|k)?sh\b")),
    ("sudo", re.compile(r"(?:^|[\s;&|(])(?:sudo|doas|su|pkexec)(?:\s|$)")),
    ("redirect", re.compile(r"(?<![<>0-9&])>(?![>&=])\s*(?!/dev/null\b|/dev/stderr\b|/dev/stdout\b)[^\s|;&]")),
    ("shred", re.compile(r"(?:^|[\s;&|(])(?:shred|truncate|srm|unlink)\b")),
    ("fork_bomb", re.compile(r":\(\)\s*\{")),
    ("kill_all", re.compile(r"(?:^|[\s;&|(])(?:killall|pkill|kill\s+-9\s+-1)\b")),
    ("shutdown", re.compile(r"(?:^|[\s;&|(])(?:shutdown|reboot|poweroff|halt|init\s+[06])\b")),
    ("git_force", re.compile(r"\bgit\s+(?:push\s+[^|;&]*(?:--force|-f\b)|reset\s+--hard|clean\s+-[a-z]*f)")),
)


TERMINAL_MAX_LEN = 300  # une commande plus longue serait coupée sur la carte : refusée (jamais tronquée en silence)


def terminal_input_problem(arguments: dict) -> str | None:
    """Code du refus d'une action sur un TERMINAL, ou None. Une seule forme passe : `type` d'UNE ligne complète (tapée,
    puis Entrée, en un seul geste, après la carte) ; `press` seulement `ctrl+c`. Clic, valeur, case, choix et toute
    autre touche sont refusés. La ligne n'a ni retour à la ligne (plusieurs commandes sous une carte), ni caractère de
    contrôle ou de format (la carte afficherait autre chose que l'effet réel), ni plus de TERMINAL_MAX_LEN caractères."""
    a = arguments if isinstance(arguments, dict) else {}
    action = str(a.get("action") or "")
    if action == "press":
        return None if parse_keys(a.get("keys")) == "ctrl+c" else "terminal_input"
    if action != "type":
        return "terminal_input"
    text = a.get("text")
    if not isinstance(text, str) or not text.strip():
        return "terminal_input"
    if "\n" in text or "\r" in text or "\u2028" in text or "\u2029" in text or "\x85" in text:
        return "terminal_one_line"
    if any(unicodedata.category(c) in ("Cc", "Cf", "Cs", "Co", "Cn") or (c.isspace() and c != " ") for c in text):
        return "terminal_chars"  # tabulation (complétion), espace insécable ou autre : la carte les montrerait comme une espace
    if len(text) > TERMINAL_MAX_LEN:
        return "terminal_too_long"
    return None


def terminal_risks(text: object) -> tuple[str, ...]:
    """Codes des risques reconnus dans une saisie de terminal (filet, jamais une autorisation : la carte est due pour
    TOUTE commande). Ne rend rien pour un texte qui n'en porte pas."""
    t = str(text or "")
    return tuple(code for code, rx in _RISKS if rx.search(t))


__all__ = ["CLICKABLE_ROLES", "DENIED_APPS", "TERMINAL_APPS", "TERMINAL_MAX_LEN", "do_steps", "enter_context_ok", "is_enter_key", "line_break_in", "is_terminal", "terminal_input_problem", "terminal_risks", "MODES", "PHYSICAL", "PHYSICAL_DEFAULT", "act_class", "app_verdict",
           "desktop_subject",
           "is_secret_field", "keys_class", "norm_app", "parse_keys", "physical_mode", "target_class"]
