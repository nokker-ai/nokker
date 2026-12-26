"""L4 (docs/DESKTOP-DIRECT.md §1) : aucun chemin du Bureau n'exige une image. Le modèle ship cible n'a pas de vision ; l'arbre
d'accessibilité suffit. Garde-fous : aucune opération « image » dans la table fermée, aucun argument de capture passé à
l'amont, aucun paramètre d'image dans les schémas des outils, aucun résultat qui ne soit du texte."""
from __future__ import annotations

import json
import re

from nokker.desktop import node as N
from nokker.desktop import texts as T
from nokker.desktop.service import DesktopToolSource, build_desktop

from .fake_ad import FakeAD

_IMAGE = re.compile(r"screenshot|screen-shot|capture|image|png|jpe?g|webp|base64|pixel|vision|ocr", re.IGNORECASE)


def test_the_closed_op_table_has_no_image_operation():
    assert not [op for op in N.OPS if _IMAGE.search(op)]


def test_tool_schemas_have_no_image_parameter_or_type(tmp_path):
    src = DesktopToolSource(build_desktop({"enabled": True, "apps": {"virtual": ["gnome-text-editor"]}}, tmp_path / "s"))
    assert src.specs() == []  # aucun nœud inscrit : rien à publier ; les schémas sont vérifiés directement ci-dessous
    from nokker.desktop import service as S

    for params in (S._look_params(), S._act_params(), S._open_params(), S._wait_params()):
        blob = json.dumps(params)
        assert not _IMAGE.search(blob.replace("capture", "")), blob  # « capture » n'apparaît dans aucun schéma
        assert "image" not in blob.lower()


def test_no_upstream_argument_asks_for_a_capture(tmp_path):
    """Chaque opération rejouée contre le faux amont : aucun argv ne porte d'option de capture d'écran."""
    from .test_desktop import JOB, POL, _executor, _snap

    fake = FakeAD()
    ex, _ = _executor(tmp_path, fake)
    snap = _snap(ex)
    ex.handle("desktop.list_windows", {"job": JOB}, POL)
    ex.handle("desktop.find", {"job": JOB, "window": "w-gtk4", "role": "button"}, POL)
    ex.handle("desktop.click", {"job": JOB, "window": "w-gtk4", "app": "python3", "snap_id": snap["snap_id"],
                                "ref": "e5", "expect_role": "button", "expect_name": "Connexion"}, POL)
    assert fake.calls
    for argv, _stdin, _home in fake.calls:
        assert not [a for a in argv if _IMAGE.search(a) and a not in ("--compact",)], argv


def test_model_texts_never_mention_images_as_a_requirement():
    for key, text in T.ALL_MODEL_TEXTS.items():
        if isinstance(text, str):
            assert not re.search(r"\b(?:screenshot|capture d'écran|image)\b", text, re.IGNORECASE), key


def test_tool_results_are_plain_text(tmp_path):
    """Un résultat de snapshot est un texte compact (jamais une image ni une donnée binaire encodée)."""
    from .test_desktop import _executor, _snap

    ex, _ = _executor(tmp_path)
    snap = _snap(ex)
    assert isinstance(snap["text"], str) and "\x00" not in snap["text"]
    assert not re.search(r"data:image|base64,", snap["text"])
