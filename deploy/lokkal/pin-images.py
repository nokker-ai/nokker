#!/usr/bin/env python3
"""Épingle par EMPREINTE toutes les images du paquet Lokkal aucune étiquette mobile ne reste.

  pin-images.py pin   <images.lock> <docker-compose.yml> [install.sh]   réécrit les fichiers DU PAQUET (jamais ceux du dépôt)
  pin-images.py check <docker-compose.yml> [install.sh]                 vérifie qu'aucune image n'est référencée par étiquette

images.lock : une ligne « <dépôt sans étiquette> sha256:<64 hex> » par image (# = commentaire), ex.
  ghcr.io/nokker-ai/nokker        sha256:…   (INDEX de l'image, celui que `docker buildx imagetools inspect` donne)
Le dépôt s'écrit comme dans le compose, par défaut inclus (`${NOKKER_IMAGE:-ghcr.io/nokker-ai/nokker}` → ghcr.io/nokker-ai/nokker).
Exemption unique : une `image:` suivie de `pull_policy: never` (images pay-agent/pay-chrome, construites en local) n'est ni épinglée ni refusée, mais LISTÉE.
Le compose garde ses variables de surcharge (`${NOKKER_IMAGE:-dépôt@sha256:…}`) ; un `-lokkal` n'est plus un suffixe d'étiquette :
l'image noyau Lokkal EST l'empreinte de l'index Lokkal. Les images déjà épinglées (pgvector, llama.cpp, ollama, sites-chrome) ne bougent pas.
Codes : 0 ok, 1 étiquette mobile restante / lock incomplet, 2 usage."""
import re, sys

HEX = r"sha256:[0-9a-f]{64}"
REPO = r"[a-z0-9][a-z0-9./_-]*"
# compose
P_VERSION_OUT = re.compile(r"\$\{(\w+):-(%s)\}:\$\{NOKKER_VERSION(?::\?[^}]*)?\}(?:-lokkal)?" % REPO)      # ${V:-R}:${NOKKER_VERSION}[-lokkal]
P_VERSION_IN = re.compile(r"\$\{(\w+):-(%s):\$\{NOKKER_VERSION\}\}" % REPO)                  # ${V:-R:${NOKKER_VERSION}}
P_TAG_IN = re.compile(r"\$\{(\w*_IMAGES?):-(%s):([A-Za-z0-9][A-Za-z0-9._-]*)\}" % REPO)      # ${V_IMAGE:-R:2.4.1}
# install.sh
P_SH_SB = re.compile(r"\$\{SB_IMAGE:-(%s):\$\(getv NOKKER_VERSION\)\}" % REPO)
P_SH_DI = re.compile(r"\$\{DI:-(%s)\}:\$\(getv NOKKER_VERSION\)" % REPO)

def load_lock(path):
    lock = {}
    for n, raw in enumerate(open(path), 1):
        line = raw.split("#", 1)[0].strip()
        if not line: continue
        parts = line.split()
        if len(parts) != 2 or not re.fullmatch(HEX, parts[1]) or not re.fullmatch(REPO, parts[0]):
            sys.exit("images.lock ligne %d mal formée: %r" % (n, raw.rstrip()))
        if parts[0] in lock: sys.exit("images.lock: %s en double" % parts[0])
        lock[parts[0]] = parts[1]
    return lock

def local_lines(lines):
    """Index des lignes `image:` suivies de `pull_policy: never` : images construites en LOCAL par la personne (profil pay), jamais tirées
    d'un registre : une empreinte n'y aurait aucun sens (le tirage est interdit). Exemption EXPLICITE, listée par `check`."""
    out = set()
    for i, ln in enumerate(lines):
        if re.match(r"\s*image:\s", ln) and i + 1 < len(lines) and lines[i + 1].strip() == "pull_policy: never": out.add(i)
    return out

def pin_text(text, lock, used, missing, ext):
    def dig(repo):
        if repo not in lock: missing.add(repo); return None
        used.add(repo); return lock[repo]
    def sub_var(m):
        d = dig(m.group(2)); return m.group(0) if d is None else "${%s:-%s@%s}" % (m.group(1), m.group(2), d)
    def sub_sh(m):
        d = dig(m.group(1)); return m.group(0) if d is None else m.group(0).replace(m.group(1), m.group(1) + "@" + d, 1)
    if ext == "yml":
        lines = text.split("\n"); skip = local_lines(lines)
        def sub_tag(m):
            d = dig(m.group(2)); return m.group(0) if d is None else "${%s:-%s@%s}" % (m.group(1), m.group(2), d)
        for i, ln in enumerate(lines):
            if i in skip: continue
            for p in (P_VERSION_IN, P_VERSION_OUT):
                ln = p.sub(sub_var, ln)
            lines[i] = P_TAG_IN.sub(sub_tag, ln)
        text = "\n".join(lines)
    else:
        def sub_sb(m):
            d = dig(m.group(1)); return m.group(0) if d is None else "${SB_IMAGE:-%s@%s}" % (m.group(1), d)
        def sub_di(m):
            d = dig(m.group(1)); return m.group(0) if d is None else "${DI:-%s@%s}" % (m.group(1), d)
        text = P_SH_SB.sub(sub_sb, text); text = P_SH_DI.sub(sub_di, text)
    return text

OK_IMAGE = [re.compile(r"^\$\{\w+:-%s@%s\}$" % (REPO, HEX)), re.compile(r"^%s@%s$" % (REPO, HEX)),
            re.compile(r"^\$\{\w+:-%s\}@\$\{\w+:-%s\}$" % (REPO, HEX))]   # le dernier : sites-chrome (digest dans le .env)

def check_yml(text):
    bad = []; lines = text.splitlines(); skip = local_lines(lines)
    for n, line in enumerate(lines, 1):
        s = line.strip()
        if n - 1 in skip: continue
        if s.startswith("#"): continue
        m = re.match(r"image:\s*(\S+)\s*(?:#.*)?$", s)
        if m and not any(p.match(m.group(1)) for p in OK_IMAGE): bad.append((n, s))
        m = re.match(r"\w*_IMAGES?:\s*(\S+)\s*$", s)
        if m and not any(p.match(m.group(1)) for p in OK_IMAGE): bad.append((n, s))
        if "NOKKER_VERSION" in s and re.search(r"(image|_IMAGES?)\b", s): bad.append((n, s))
    return sorted(set(bad))

def check_sh(text):
    bad = []
    for n, line in enumerate(text.splitlines(), 1):
        if re.search(r"(SB_IMAGE|DI)=.*getv NOKKER_VERSION", line) and "ghcr.io/nokker-ai" in line: bad.append((n, line.strip()))
    return bad

def main(a):
    if len(a) >= 3 and a[0] == "pin":
        lock = load_lock(a[1]); used, missing = set(), set()
        for f in a[2:]:
            ext = "yml" if f.endswith((".yml", ".yaml")) else "sh"
            t = open(f).read(); new = pin_text(t, lock, used, missing, ext)
            if new != t: open(f, "w").write(new)
        if missing:
            print("images.lock incomplet, empreinte absente pour :", *sorted(missing), sep="\n  ", file=sys.stderr); return 1
        unused = sorted(set(lock) - used)
        if unused:
            print("images.lock : dépôts sans usage dans les fichiers (faute de frappe ?) :", *unused, sep="\n  ", file=sys.stderr); return 1
        a = ["check"] + a[2:]
    if len(a) >= 2 and a[0] == "check":
        bad = []
        for f in a[1:]:
            t = open(f).read()
            for n, s in (check_yml(t) if f.endswith((".yml", ".yaml")) else check_sh(t)): bad.append("%s:%d: %s" % (f, n, s))
        if bad:
            print("étiquette mobile restante :", *bad, sep="\n  ", file=sys.stderr); return 1
        for f in a[1:]:
            if f.endswith((".yml", ".yaml")):
                ls = open(f).read().splitlines()
                for i in sorted(local_lines(ls)): print("exempt (pull_policy: never, image locale) : %s:%d %s" % (f, i + 1, ls[i].strip()))
        print("ok : aucune étiquette mobile (%d fichier(s))" % (len(a) - 1)); return 0
    print(__doc__, file=sys.stderr); return 2

sys.exit(main(sys.argv[1:]))
