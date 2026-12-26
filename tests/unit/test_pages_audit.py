"""`python -m nokker.pages.audit` : comptage en lecture seule des pages qui portent un script ; des nombres, jamais un nom."""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys

from nokker.pages.audit import audit
from nokker.pages.sanitize import page_traits
from nokker.pages.store import PageStore

PLAIN = b"<!doctype html><title>Secret-Titre</title><body><p>texte</p></body>"
SCRIPT = b"<body><p>Secret-Contenu</p><script>1</script></body>"
ON = b"<body><p onclick=x()>Secret-Contenu</p></body>"
FORM = b"<body><form><input name=q></form></body>"
EMBED = b"<body><iframe src=x></iframe><svg></svg></body>"


def _tree(root):
    return {str(p.relative_to(root)): (hashlib.sha256(p.read_bytes()).hexdigest(), p.stat().st_mtime_ns)
            for p in sorted(root.rglob("*")) if p.is_file()}


def _store(tmp_path):
    s = PageStore(tmp_path / "pages")
    made = {k: s.create("th_a", f"{k}.html", f"Secret-Nom-{k}", body) for k, body in
            (("plain", PLAIN), ("script", SCRIPT), ("on", ON), ("form", FORM), ("embed", EMBED), ("pub", SCRIPT), ("lost", SCRIPT))}
    s.publish(made["pub"].page_id, 1, made["pub"].sha256)
    s.snapshot(made["pub"].page_id, PLAIN)  # la dernière version est propre, la publiée garde son script
    (tmp_path / "pages" / made["lost"].page_id / "v1.html").unlink()  # fichier manquant
    return s, made


def test_traits_are_booleans_only_and_unreadable_means_all_true():
    assert page_traits(PLAIN) == {"script": False, "form": False, "embed": False}
    assert page_traits(SCRIPT)["script"] and page_traits(ON)["script"] and page_traits(FORM)["form"]
    assert page_traits(EMBED)["embed"] and not page_traits(EMBED)["script"]


def test_counts_both_views_and_leaks_no_name(tmp_path):
    s, made = _store(tmp_path)
    before = _tree(tmp_path / "pages")
    out = audit(tmp_path / "pages")
    assert out["private_view"] == {"pages": 7, "with_script": 3, "with_form": 1, "with_embed": 1, "unreadable": 1}
    # script : « script », « on » et « lost » (fichier manquant : échec fermé) ; la dernière version de « pub » est propre
    assert out["public_view"] == {"pages": 1, "with_script": 1, "with_form": 0, "with_embed": 0, "unreadable": 0}
    assert _tree(tmp_path / "pages") == before  # rien écrit, rien touché
    blob = json.dumps(out)
    for page in made.values():
        assert page.page_id not in blob and page.title not in blob
    assert "Secret" not in blob and all(isinstance(v, int) for view in out.values() for v in view.values())


def test_the_command_prints_one_json_line_of_numbers(tmp_path):
    _store(tmp_path)
    r = subprocess.run([sys.executable, "-m", "nokker.pages.audit", str(tmp_path / "pages")], capture_output=True, text=True,
                       cwd=os.getcwd(), env={**os.environ, "PYTHONPATH": os.getcwd()}, timeout=60)
    assert r.returncode == 0 and r.stderr == "" and r.stdout.count("\n") == 1
    assert json.loads(r.stdout) == audit(tmp_path / "pages") and "Secret" not in r.stdout and "pg_" not in r.stdout
    assert subprocess.run([sys.executable, "-m", "nokker.pages.audit"], capture_output=True, text=True,
                          env={**os.environ, "PYTHONPATH": os.getcwd()}, timeout=60).returncode == 2


def test_missing_root_or_corrupt_meta_never_raise(tmp_path):
    assert audit(tmp_path / "absent")["private_view"]["pages"] == 0
    s, made = _store(tmp_path)
    (tmp_path / "pages" / made["plain"].page_id / "meta.json").write_text("{pas du json")
    out = audit(tmp_path / "pages")
    assert out["private_view"]["pages"] == 7 and out["private_view"]["unreadable"] == 2


def test_the_mirror_query_is_read_only_numbers_only_and_names_no_identity_column():
    """La requête de comptage des copies miroir (à jouer sur une copie, jamais lancée ici) : lecture seule, nombres seulement."""
    import re
    from pathlib import Path

    sql = (Path(__file__).resolve().parents[2] / "nokker" / "pages" / "audit_mirror.sql").read_text(encoding="utf-8")
    code = "\n".join(line for line in sql.splitlines() if not line.lstrip().startswith("--"))
    assert code.lstrip().startswith("BEGIN READ ONLY;") and code.rstrip().endswith("ROLLBACK;")
    assert not re.search(r"\b(insert|update|delete|drop|alter|create|truncate|grant|copy|set\s+role|app\.tenant_id)\b",
                         code.replace("SET LOCAL statement_timeout", ""), re.IGNORECASE)
    final = code[code.index("SELECT count(*)"):]
    assert not re.search(r"\b(machine_id|page_id|tenant_id|title|sha256|html)\b", final.split("FROM f")[0].replace("public_sha256", ""))
    assert "GROUP BY" not in code.upper()  # un seul total, pas de détail par compte ni par machine
