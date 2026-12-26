"""Test PERMANENT : la config.yaml qu'écrit l'installeur courant doit rester lisible par les versions PUBLIÉES précédentes (le retour garde ce fichier
et démarre l'ancien noyau : une clé inconnue du chargeur = « unexpected keyword argument », le noyau ne démarre pas, constaté sur 9.45, 9.48, 9.48.1).
Cas : installation neuve, mise à jour d'une config 9.45 gardée, choix oui, choix non. Contrôle : toute clé de premier niveau est un champ de
NokkerConfig de CHAQUE version précédente, et toute clé imbriquée dans `local` existait dans leur gabarit (ou est dans la liste vérifiée à la main).

Les clés de chaque version précédente sont dans tests/fixtures/lokkal/published-config-keys.json (extraites de leur config.py ; 9.45 = f4f6c2ca,
9.46-relais = 124301e5, 9.48 = 7d8b7c16, 9.48.1 = 77fa11ac). Les sha sont ceux des IMAGES publiées (label org.opencontainers.image.revision ; l'image 9.45
n'a pas de label, 9.46-relais non plus) et le config.py de chaque image a été COMPARÉ (md5) à celui du commit retenu, le 25.12.2026.
À chaque nouvelle version publiée : y ajouter son entrée."""
import json
import sys
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
LOKKAL = ROOT / "deploy/lokkal"
PUBLISHED = json.loads((ROOT / "tests/fixtures/lokkal/published-config-keys.json").read_text(encoding="utf-8"))
OLD_TEMPLATE = ROOT / "tests/fixtures/lokkal/config-avant-services-web.yaml"   # gabarit de la 9.45 (f4f6c2ca)
# Clés imbriquées nouvelles dont le chargement par la 9.45 a été VÉRIFIÉ à la main (25.12.2026, load_config de f4f6c2ca sur le gabarit courant).
VERIFIED_NESTED = {"local.code.egress_secrets"}


def _flat(d, p=""):
    out = set()
    for k, v in (d or {}).items():
        out.add(p + k)
        if isinstance(v, dict) and p.count(".") < 2:
            out |= _flat(v, p + k + ".")
    return out


# TOUTES les étapes de install.sh qui peuvent écrire config.yaml, dans l'ordre du fichier (install_config, puis les ensure_*, puis le choix et la fermeture).
# Une nouvelle fonction qui écrit config.yaml sans être listée ici est attrapée par test_every_step_that_writes_config_yaml_is_played.
STEPS = ["remember_web_state", "install_config", "ensure_require_sandbox", "ensure_small_27b", "ensure_idle_ttl", "ensure_approval_wait", "ensure_reply_lang",
         "choose_web_external", "decide_web_read", "pin_return_safe_config"]
# Écritures de config.yaml qui ne font que REMETTRE une copie déjà jouée (pas de contenu nouveau) : exemptées, une par une, avec la raison.
EXEMPT = {"rs_restore_if_refused": "remet la copie faite par ensure_require_sandbox juste avant (état déjà joué par ce test) quand le noyau refuse la clé"}
HELPERS = ["setv", "getv", "web_search_state", "sandbox_flag", "real_dir", "roots_overlap", "small_model"]


def _installer_output(tmp_path, base: Path, choice: str, shell: str = "sh", kept: bool = True) -> Path:
    """Joue, sur une copie, la CHAÎNE ENTIÈRE des étapes de l'installeur qui touchent config.yaml (fonctions extraites de install.sh, jamais recopiées) ;
    rend le config.yaml FINAL. kept=True : la config de départ est celle d'une version antérieure modifiée/gardée (install_config la garde)."""
    inst = (LOKKAL / "install.sh").read_text(encoding="utf-8").splitlines(keepends=True)

    def block(name):
        i = next(n for n, line in enumerate(inst) if line.startswith(name + "() {"))
        j = next(n for n in range(i, len(inst)) if inst[n] == "}\n")
        return "".join(inst[i:j + 1])

    consts = "".join(line for line in inst if line.startswith(("SMALL_OLD=", "SMALL_NEW=")))
    fns = consts + "".join(block(f) for f in HELPERS + [x for x in STEPS if x not in ("install_config",)] + ["install_config"])
    d = tmp_path / f"{base.stem}-{choice}-{'kept' if kept else 'plain'}"
    (d / "config").mkdir(parents=True)
    (d / "state").mkdir()
    (d / ".env").write_text("NOKKER_VERSION=0.1.0-rc.9.45\n", encoding="utf-8")
    pkg = d / "tmp/nokker/config"
    pkg.mkdir(parents=True)
    shutil.copy(LOKKAL / "core-config.yaml", pkg / "config.yaml")           # la config LIVRÉE par la version courante
    shutil.copy(LOKKAL / "config-history.sha256", d / "tmp/nokker/config-history.sha256")
    shutil.copy(base, d / "config/config.yaml")                              # celle de la personne (ou de l'installation neuve : le gabarit)
    if not kept:                                                             # non modifiée : identique à la version livrée précédente
        (d / ".dist/config").mkdir(parents=True)
        shutil.copy(base, d / ".dist/config/config.yaml")
    (d / "fns.sh").write_text(fns, encoding="utf-8")
    calls = "; ".join(STEPS)
    script = ('DIR=$0; TMP=$0/tmp; WEBEXT=$1; YES=0; WORKSPACE=$0/ws; PROJECT=t; RS_BAK=""; mkdir -p "$WORKSPACE"; msg() { _f=$1; shift; printf -- "$_f" "$@"; }; '
              'say() { :; }; warn() { :; }; die() { echo "DIE $*" >&2; exit 1; }; compose() { :; }; '
              '. "$DIR/fns.sh"; ' + calls)
    r = subprocess.run([shell, "-c", script, str(d), choice], capture_output=True, text=True, stdin=subprocess.DEVNULL)
    assert r.returncode == 0, r.stderr
    return d / "config/config.yaml"


def _config_writer_lines():
    """TOUTES les lignes de install.sh qui écrivent config/config.yaml : redirections (> >>), tee, sed -i, cp, mv, install, python/awk avec sortie ;
    pour chacune, la fonction de premier niveau qui la contient (None = flot principal). Les alias du fichier (`$f`, `$_cf`, `$cur`, le chemin en clair)
    sont ceux que install.sh emploie ; un alias nouveau doit être ajouté ici (le test des alias le dit)."""
    import re

    lines = (LOKKAL / "install.sh").read_text(encoding="utf-8").splitlines()
    alias = r'("?\$\{?(?:f|_cf|cur|CFG|CONFIG)\}?"?|"?\$DIR/config/config\.yaml"?|"?\$\{?DIR\}?/config/(?:config\.yaml|\$n)"?)'
    writers, fn = [], None
    for i, line in enumerate(lines, 1):
        m = re.match(r"^([a-z_0-9]+)\(\) \{", line)
        if m:
            fn = m.group(1)
        code = line.split(" #", 1)[0]
        hit = (re.search(r">>?\s*" + alias + r"(?=\s|;|\)|$)", code)
               or re.search(r"\b(?:tee|install)\b[^|;&]*" + alias + r"(?=\s|;|$)", code)
               or re.search(r"\bsed\s+-i[^|;&]*(?:config\.yaml|\$f\b|\$_cf\b|\$cur\b)", code)
               or re.search(r"\b(?:cp|mv)\b[^|;&]*\s" + alias + r"\s*(?:;|&&|\|\||$|\))", code)
               or re.search(r"\bpython3?\b[^|;]*(?:config\.yaml|\$f\b)[^|;]*(?:open|write)", code))
        if hit:
            writers.append((i, fn, line.strip()))
        if line == "}":
            fn = None
    return writers


def test_every_line_of_install_sh_that_writes_config_yaml_is_in_a_played_step():
    """Liste TOUTES les lignes qui écrivent config.yaml (pas une liste à la main de fonctions) et exige que chacune soit dans une fonction de STEPS ;
    une écriture dans le flot principal (hors fonction) ou dans une fonction non jouée fait échouer."""
    writers = _config_writer_lines()
    assert len(writers) >= 8, writers  # le détecteur voit les écritures connues (install_config, les cinq ensure_*, la fermeture, le retrait)
    outside = [(i, fn, ln) for i, fn, ln in writers if fn not in STEPS and fn not in EXEMPT]
    assert not outside, f"écriture(s) de config.yaml hors des étapes jouées par ce test : {outside}"


def test_the_writer_detector_has_teeth(tmp_path, monkeypatch):
    """Mutants : une écriture dans une NOUVELLE fonction, dans le flot principal, par sed -i, par tee, par cp, par mv : chacun est vu hors STEPS."""
    import re

    real = (LOKKAL / "install.sh").read_text(encoding="utf-8")
    cases = {
        "nouvelle fonction": 'ensure_zzz() {\n  f="$DIR/config/config.yaml"\n  echo x >> "$f"\n}\nensure_zzz\n',
        "flot principal": 'echo "x: 1" >> "$DIR/config/config.yaml"\n',
        "sed -i": 'sed -i "s/a/b/" "$DIR/config/config.yaml"\n',
        "tee": 'echo x | tee "$DIR/config/config.yaml" >/dev/null\n',
        "cp": 'cp /tmp/x "$DIR/config/config.yaml"\n',
        "mv": 'mv /tmp/x "$DIR/config/config.yaml"\n',
    }
    for name, add in cases.items():
        fake = tmp_path / f"{re.sub(r'[^a-z]', '', name)}.sh"
        fake.write_text(real + "\n" + add, encoding="utf-8")
        monkeypatch.setattr(sys.modules[__name__], "LOKKAL", tmp_path / name.replace(" ", "_"))
        d = tmp_path / name.replace(" ", "_")
        d.mkdir()
        (d / "install.sh").write_text(real + "\n" + add, encoding="utf-8")
        outside = [w for w in _config_writer_lines() if w[1] not in STEPS and w[1] not in EXEMPT]
        assert outside, f"mutant non vu : {name}"
    monkeypatch.undo()



def _older_config(tmp_path) -> Path:
    """Une config d'avant les clés ajoutées par les ensure_* (langue des réponses, délais, bac exigé) et avec le petit palier 35B : les ensure_* ÉCRIVENT."""
    import re

    inst = (LOKKAL / "install.sh").read_text(encoding="utf-8")
    old = re.search(r"^SMALL_OLD=([^;\s]+)", inst, re.M).group(1).strip("'\"")
    out, skip = [], False
    for line in OLD_TEMPLATE.read_text(encoding="utf-8").splitlines(keepends=True):
        if re.match(r"^(reply_language|reply_language_tail):|^  approval_wait_s:|^    require_sandbox:|^    idle_ttl_s:", line):
            skip = True
            continue
        if skip and re.match(r"^\s{20,}#", line):
            continue
        skip = False
        if re.match(r"^    model: \S+\s+# 35B retiré", line):
            line = f"    model: {old}\n"
        out.append(line)
    p = tmp_path / "older.yaml"
    p.write_text("".join(out), encoding="utf-8")
    return p


CASES = [("fresh", LOKKAL / "core-config.yaml", False), ("update-from-9.45-kept", OLD_TEMPLATE, True), ("update-from-9.45-plain", OLD_TEMPLATE, False)]


@pytest.mark.parametrize("choice", ["oui", "non"])
@pytest.mark.parametrize("label,base,kept", CASES, ids=[c[0] for c in CASES])
def test_the_config_written_by_the_installer_loads_with_every_previous_published_version(tmp_path, label, base, kept, choice):
    produced = _installer_output(tmp_path, base, choice, kept=kept)
    data = yaml.safe_load(produced.read_text(encoding="utf-8"))
    flat = _flat(data)
    for name, ver in PUBLISHED.items():
        unknown_top = sorted(k for k in data if k not in ver["fields"])
        assert not unknown_top, f"clé(s) inconnue(s) de {name} : {unknown_top} (le noyau {name} ne démarrerait pas après un retour)"
        unknown_nested = sorted(p for p in flat if "." in p and p not in set(ver["template_paths"]) and p not in VERIFIED_NESTED)
        assert not unknown_nested, f"clé(s) imbriquée(s) absente(s) du gabarit {name}, non vérifiée(s) : {unknown_nested}"
    # fermée pour le retour, avec les deux clés que les versions précédentes connaissent
    assert data["web_search_enabled"] is False and data["previews_enabled"] is False
    assert "web_external_engines" not in data
    # et le chargeur COURANT la lit aussi, et rien d'externe n'est allumé par le fichier
    from nokker.config import load_config

    cfg = load_config(str(produced))
    assert cfg.local is not None and cfg.previews_enabled is False


@pytest.mark.parametrize("choice", ["oui", "non"])
def test_the_ensure_steps_really_write_on_an_older_config_and_the_result_still_loads(tmp_path, choice):
    older = _older_config(tmp_path)
    produced = _installer_output(tmp_path, older, choice, kept=True)
    text = produced.read_text(encoding="utf-8")
    before = older.read_text(encoding="utf-8")
    # les ensure_* ont VRAIMENT agi (sans quoi le contrôle ne prouverait rien)
    for key in ("reply_language: true", "approval_wait_s: 10", "require_sandbox: true", "idle_ttl_s: 1800"):
        assert key not in before and key in text, key
    assert "35b" in before and "35b" not in text.split("tiers:")[1].split("judge")[0]  # ensure_small_27b a réécrit le petit palier
    data = yaml.safe_load(text)
    for name, ver in PUBLISHED.items():
        assert not sorted(k for k in data if k not in ver["fields"]), name
    assert data["web_search_enabled"] is False and data["previews_enabled"] is False and "web_external_engines" not in data


def test_the_check_has_teeth_a_new_key_fails(tmp_path):
    """Mutation : une clé de premier niveau nouvelle (web_external_engines, ou n'importe quelle clé inconnue) fait échouer le contrôle."""
    base = tmp_path / "mut.yaml"
    base.write_text(OLD_TEMPLATE.read_text(encoding="utf-8") + "web_external_engines: true\ncle_inventee: 1\n", encoding="utf-8")
    produced = _installer_output(tmp_path, base, "non")
    data = yaml.safe_load(produced.read_text(encoding="utf-8"))
    unknown = sorted(k for k in data if k not in PUBLISHED["9.45"]["fields"])
    assert unknown == ["cle_inventee"]            # web_external_engines est retiré par l'installeur ; la clé inventée, non : le contrôle la voit


def test_the_published_versions_really_refuse_the_key_we_no_longer_write():
    """Le piège constaté : la clé existe dans le code courant, pas dans les champs des versions précédentes."""
    from nokker.config import NokkerConfig

    assert "web_external_engines" in NokkerConfig.__dataclass_fields__
    for name, ver in PUBLISHED.items():
        assert "web_external_engines" not in ver["fields"], name


def _read_flag(produced: Path) -> str:
    env = (produced.parent.parent / ".env").read_text(encoding="utf-8")
    return next((line.split("=", 1)[1] for line in env.splitlines() if line.startswith("NOKKER_WEB_READ=")), "")


@pytest.mark.parametrize("kept", [True, False])
@pytest.mark.parametrize("value,expected", [("true", "1"), ("false", "0"), ("False", "0"), ("off", "0"), ("'false'", "1")])
def test_the_web_read_decision_comes_from_the_old_file_even_when_install_config_replaces_it(tmp_path, kept, value, expected):
    """config.yaml NON modifié est REMPLACÉ par le gabarit livré (web_search_enabled: false) : la décision se prend sur l'ANCIEN fichier, relevé avant."""
    import re

    base = tmp_path / "old.yaml"
    text = OLD_TEMPLATE.read_text(encoding="utf-8")
    assert re.search(r"^web_search_enabled:", text, re.M)
    base.write_text(re.sub(r"^web_search_enabled:.*$", f"web_search_enabled: {value}", text, flags=re.M), encoding="utf-8")
    produced = _installer_output(tmp_path, base, "non", kept=kept)
    assert _read_flag(produced) == expected, (kept, value)
    assert "web_search_enabled: false" in produced.read_text(encoding="utf-8")  # le fichier, lui, est toujours fermé pour le retour


FORMS = [("false", True), ("False", True), ("no", True), ("Off", True), ("null", True), ("~", True), ("", True), ("0", True), ("0.0", True), ('""', True),
         ("true", False), ("yes", False), ("on", False), ("1", False), ("'false'", False), ('"off"', False), ("n", False), ("y", False)]


def _image_9_45():
    import shutil

    img = "ghcr.io/nokker-ai/nokker:0.1.0-rc.9.45-lokkal"
    if not shutil.which("docker") or subprocess.run(["docker", "image", "inspect", img], capture_output=True).returncode != 0:
        pytest.skip("image 9.45 absente")
    return img


@pytest.mark.parametrize("raw,closed", FORMS)
def test_every_form_is_read_as_the_published_9_45_reads_it(tmp_path, raw, closed):
    """Vérité de terrain : le load_config RÉEL de l'image 9.45 donne `not web_search_enabled` ; l'installeur doit en tirer la même conclusion."""
    img = _image_9_45()
    f = tmp_path / "c.yaml"
    f.write_text(f"tiers: {{}}\nweb_search_enabled: {raw}\n", encoding="utf-8")
    code = "from nokker.config import load_config; print(int(not load_config('/c.yaml').web_search_enabled))"
    r = subprocess.run(["docker", "run", "--rm", "--network", "none", "-v", f"{f}:/c.yaml:ro", "--entrypoint", "python", img, "-c", code],
                       capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stderr[-300:]
    assert (r.stdout.strip() == "1") is closed, f"la 9.45 : {r.stdout.strip()} pour « {raw} »"
    inst = (LOKKAL / "install.sh").read_text(encoding="utf-8").splitlines(keepends=True)
    i = next(n for n, line in enumerate(inst) if line.startswith("web_search_state() {"))
    j = next(n for n in range(i, len(inst)) if inst[n] == "}\n")
    script = "".join(inst[i:j + 1]) + f'web_search_state "{f}"'
    got = subprocess.run(["sh", "-c", script], capture_output=True, text=True, timeout=60).stdout.strip()
    assert got == ("closed" if closed else "open"), (raw, got)


def test_the_steps_are_called_by_install_sh_in_the_order_this_test_plays_them():
    """L'ordre compte : l'état du web se relève AVANT install_config (qui peut remplacer config.yaml par le gabarit). STEPS doit suivre l'ordre RÉEL des appels."""
    lines = (LOKKAL / "install.sh").read_text(encoding="utf-8").splitlines()
    pos = {}
    for i, line in enumerate(lines):
        if line in STEPS and line not in pos:
            pos[line] = i
    assert set(pos) == set(STEPS), set(STEPS) - set(pos)
    assert sorted(STEPS, key=pos.get) == STEPS, sorted(STEPS, key=pos.get)
