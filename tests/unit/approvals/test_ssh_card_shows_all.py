"""La carte d'une commande ou d'une copie ssh montre TOUT : l'hôte, la commande entière, les chemins entiers, sans coupure muette, et les caractères
trompeurs (saut de ligne, tabulation, contrôle, zéro-largeur, bidirectionnel) écrits visiblement. Cible, `full_text` (détails), raison de la carte
du plancher et titre déposé disent la même chose ; aucune règle durable ni « pour la session » n'est proposée pour une carte ssh."""
from __future__ import annotations

import pytest

from nokker.approvals.target import LOCAL_COMMAND_MAX, MAX_LEN, card_target, command_too_long, full_text, target_stats, visible
from nokker.core.turn import Decision
from nokker.local.approvals import suggested_rules
from nokker.qa.permissions import Mode
from tests.unit.tools.test_ssh_card_always import _decide_tool, _src, upstream  # noqa: F401 — fixture automatique des deux chemins de détection

HEAD = "cd /srv/application && ls -la && echo nettoyage && rm -r /srv/application/releases/"
END = "ancienne-FIN7315"
C204 = HEAD + "x" * (204 - len(HEAD) - len(END)) + END
C5000 = "echo debut; " + "a" * (5000 - len("echo debut; ") - len("; echo FIN-5000")) + "; echo FIN-5000"
assert len(C204) == 204 and len(C5000) == 5000


@pytest.mark.parametrize("command,end", [(C204, END), (C5000, "FIN-5000")])
def test_target_full_text_and_card_reason_carry_the_whole_command(tmp_path, upstream, command, end):  # noqa: F811
    args = {"host": "leurre-dev", "command": command}
    target = card_target("ssh_run", args)
    assert target == f"leurre-dev : {command}" and target.endswith(end)  # jamais coupée, jamais « … »
    assert target_stats("ssh_run", args) == (len(target), False)  # pas « coupée »
    text, chars = full_text("ssh_run", args)
    assert text.endswith(end) and "leurre-dev" in text and chars == len(text)
    for host in ("leurre-dev", "leurre-prod", "srv1.essai.example"):  # nom court, prod, domaine
        v = _decide_tool(_src(tmp_path), Mode.AUTO, "ssh_run", {"host": host, "command": command})
        assert v.decision is Decision.HITL and v.reason.endswith((end, end + ")")), host
        assert command in v.reason, host


def test_a_command_longer_than_the_screen_limit_is_refused_not_cut():
    assert not command_too_long("ssh_run", {"host": "h", "command": "x" * LOCAL_COMMAND_MAX})
    assert command_too_long("ssh_run", {"host": "h", "command": "x" * (LOCAL_COMMAND_MAX + 1)})
    assert MAX_LEN < len(C204) + 20  # cette longueur dépasse bien le plafond des autres cibles


def test_ssh_copy_shows_host_remote_and_local_paths_whole(tmp_path):
    remote = "/var/lib/application/" + "d" * 300 + "/secrets-FIN.env"
    local = "sauvegardes/" + "e" * 300 + "/copie-FIN.env"
    args = {"host": "leurre-prod", "remote_path": remote, "local_path": local}
    assert card_target("ssh_copy", args) == f"leurre-prod : {remote} → {local}"
    text, _ = full_text("ssh_copy", args)
    assert remote in text and local in text and text.startswith("leurre-prod")
    assert card_target("ssh_copy", {"host": "h", "remote_path": "/etc/hostname"}) == "h : /etc/hostname"
    v = _decide_tool(_src(tmp_path), Mode.AUTO, "ssh_copy", args)
    assert remote in v.reason and local in v.reason


DECEPTIVE = [
    ("ls\n; rm -r /srv/x", "⟨\\n⟩"), ("ls\t-la", "⟨\\t⟩"), ("ls\r; id", "⟨\\r⟩"), ("echo ok\u202e; rm -r x", "⟨U+202E⟩"),
    ("echo \u2066ok\u2069", "⟨U+2066⟩"), ("echo a\u200bb", "⟨U+200B⟩"), ("echo \x1b[2K ok", "⟨U+001B⟩"), ("echo a\u2028b", "⟨U+2028⟩"),
    ("echo a\u00adb", "⟨U+00AD⟩"), ("echo a\x00b", "⟨U+0000⟩"),
]


@pytest.mark.parametrize("command,mark", DECEPTIVE)
def test_deceptive_characters_are_written_in_target_and_full_text(tmp_path, command, mark):
    args = {"host": "leurre-dev", "command": command}
    target = card_target("ssh_run", args)
    assert mark in target and not any(ch in target for ch in "\n\r\t\u202e\u2066\u200b\u2028\x1b\x00\u00ad")
    text, _ = full_text("ssh_run", args)
    body = text.split("\n", 1)[1]  # la première ligne est l'hôte ; la commande suit, sur UNE ligne
    assert mark in body and not any(ch in body for ch in "\n\r\t\u202e\u2066\u200b\u2028\x1b\x00\u00ad")
    copy = card_target("ssh_copy", {"host": "h", "remote_path": "/tmp/a" + command[2:6] + "b"})
    assert copy is not None and not any(ch in copy for ch in "\n\r\t\u202e\u2066\u200b\u2028\x1b\x00\u00ad")
    v = _decide_tool(_src(tmp_path), Mode.AUTO, "ssh_run", args)
    assert mark in v.reason


def test_visible_leaves_ordinary_text_alone():
    assert visible("journalctl -u app -n 20 --no-pager | grep 'é à ü' # \\n littéral") == "journalctl -u app -n 20 --no-pager | grep 'é à ü' # \\n littéral"
    assert visible("a\nb") == "a⟨\\n⟩b"


def test_no_durable_or_session_rule_is_offered_for_an_ssh_card():
    for tool, args in (("ssh_run", {"host": "leurre-dev", "command": "uptime"}), ("ssh_copy", {"host": "leurre-dev", "remote_path": "/etc/hostname"})):
        for strength, rule in ((None, "permissions:ssh"), ("strong", "effect:destructive"), ("strong", "ops:prod"), ("strong", "provenance:exec"),
                               (None, "provenance:exec")):
            assert suggested_rules(tool, args, strength, rule) == [], (tool, strength, rule)


def test_other_surfaces_never_cut_silently_nor_decide_a_cut_command():
    from types import SimpleNamespace

    from nokker.approvals.notify import _shown
    from nokker.channels.common import CARD_REASON_MAX, card_for
    from nokker.local.remote_approvals import MAX_REASON, unreadable_remotely

    ident = lambda t: t  # noqa: E731
    long = "leurre-dev : " + "x" * 5000 + "FIN"
    card = card_for(SimpleNamespace(tool_name="ssh_run", reason=long, strength="standard", id="a1", thread_id="t"), "fr", "https://app.example", ident)
    assert f"(+{len(long) - CARD_REASON_MAX})" in card.text and "FIN" not in card.text  # coupé, mais le nombre caché est écrit ; la décision est derrière le lien
    assert _shown("court") == "court" and _shown(long).endswith(f"(+{len(long) - 3000})")
    ssh = lambda reason, tool="ssh_run": SimpleNamespace(tool_name=tool, reason=reason, arguments={})  # noqa: E731
    assert not unreadable_remotely(ssh("h : " + "x" * 100), ident)
    assert unreadable_remotely(ssh("h : " + "x" * MAX_REASON), ident) and unreadable_remotely(ssh("h : " + "x" * MAX_REASON, "ssh_copy"), ident)
    assert not unreadable_remotely(ssh("h : " + "x" * MAX_REASON, "terminal"), ident)


def test_masking_hides_the_secret_and_nothing_that_acts():
    from nokker.approvals.target import redact_arguments  # noqa: F401 — même chemin de caviardage que la cible
    from nokker.qa.secrets import redact

    token = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
    command = f"cd /srv/application && rm -r /srv/application/releases/ancienne-FIN && curl -H 'Authorization: Bearer {token}' https://api.example/x"
    out = redact(command, None, weak=False, tool_keywords=True).text
    assert token not in out
    for acting in ("cd /srv/application", "rm -r /srv/application/releases/ancienne-FIN", "curl -H", "https://api.example/x"):
        assert acting in out, acting
    target = card_target("ssh_run", {"host": "leurre-dev", "command": command})
    assert token not in target and "rm -r /srv/application/releases/ancienne-FIN" in target and target.startswith("leurre-dev : cd ")
    assert token not in full_text("ssh_run", {"host": "leurre-dev", "command": command})[0]


def _surface_messages(monkeypatch, reason):
    """Le VRAI code de chaque surface, transport factice : (Telegram, Slack, WhatsApp) → messages qui partiraient."""
    import json
    from types import SimpleNamespace
    from urllib import request as urllib_request

    from nokker.approvals import notify as approvals_notify
    from nokker.channels.common import card_for
    from nokker.channels.slack import SlackApi
    from nokker.channels.whatsapp import WhatsAppApi

    approval = SimpleNamespace(id="ap_1", tool_name="ssh_run", rule="permissions:ssh", strength="standard", reason=reason, advice=None,
                               thread_id="t")
    tg: list[dict] = []

    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return b"{}"

    monkeypatch.setattr(urllib_request, "urlopen", lambda req, timeout=0: tg.append(json.loads(req.data)) or _Resp())
    approvals_notify.TelegramNotifier(bot_token="0:test", mini_app_url="https://t.me/x/app", chat_ids=("1",)).notify(approval)
    card = card_for(approval, "fr", "https://app.example", lambda t: t)
    slack: list[dict] = []
    wa: list[dict] = []
    SlackApi(token=lambda: "xoxb-t", transport=lambda m, u, h, b: slack.append(json.loads(b)) or (200, {}, b'{"ok": true}')).post_card("U1", card)
    WhatsAppApi(phone_number_id="1", token=lambda: "t", transport=lambda m, u, h, b: wa.append(json.loads(b)) or (200, {}, b"{}")
                ).send_cta("33600000000", card.text, card.label, card.url)
    return tg, slack, wa


@pytest.mark.parametrize("command,end", [(C204, END), (C5000, "FIN-5000")])
def test_messaging_surfaces_never_show_a_cut_command_with_a_way_to_accept(monkeypatch, command, end):
    reason = f"leurre-dev : {command}"
    tg, slack, wa = _surface_messages(monkeypatch, reason)
    # Telegram : le message annonce ; le seul bouton ouvre la Mini App (qui montre les arguments entiers) ; coupé = nombre de signes cachés écrit
    (m,) = tg
    assert [b["text"] for row in m["reply_markup"]["inline_keyboard"] for b in row] == ["Ouvrir la carte"]
    assert all("callback_data" not in b for row in m["reply_markup"]["inline_keyboard"] for b in row)
    assert len(m["text"]) <= 4096 and (end in m["text"] or f"(+{len(reason) - 3000})" in m["text"])
    # Slack et WhatsApp : un seul bouton-LIEN vers l'app, jamais d'« approuver » ; commande coupée = nombre de signes caché écrit
    (s,) = slack
    buttons = [e for blk in s["blocks"] if blk["type"] == "actions" for e in blk["elements"]]
    assert len(buttons) == 1 and "url" in buttons[0] and buttons[0]["action_id"] == "nokker_open_card"
    (w,) = wa
    assert w["interactive"]["type"] == "cta_url" and "buttons" not in str(w["interactive"]["action"]).replace("cta_url", "")
    for text in (s["blocks"][0]["text"]["text"], w["interactive"]["body"]["text"]):
        assert end in text or "… (+" in text  # jamais coupé en silence


def test_nokker_ai_never_receives_an_ssh_card_whose_text_does_not_fit(monkeypatch):
    from types import SimpleNamespace

    from nokker.local.remote_approvals import MAX_REASON, RemoteApprovals

    def card(i, tool, reason, arguments=None):
        return SimpleNamespace(id=i, tool_name=tool, reason=reason, strength="standard", rule="permissions:ssh", advice=None,
                               arguments=arguments or {})

    cards = [card("fits", "ssh_run", "h : uptime"), card("long-run", "ssh_run", "h : " + "x" * MAX_REASON),
             card("long-copy", "ssh_copy", "h : /" + "y" * MAX_REASON), card("other", "terminal", "z" * (MAX_REASON + 50)),
             card("face-long", "ssh_run", "h : court", {"host": "h", "command": "y" * 130})]
    worker = RemoteApprovals(base_url="http://127.0.0.1:1", origin="http://127.0.0.1:1", token=lambda: "t", account=lambda: "acct",
                             approvals=SimpleNamespace(pending=lambda: cards), apply=lambda a: None, standard=True)
    sent: list[str] = []
    monkeypatch.setattr(worker, "_deposit", lambda token, a: sent.append(a.id) or True)
    monkeypatch.setattr(worker, "_http", lambda: None)
    worker.sync_once()
    assert sent == ["fits", "other"]


HIDDEN_FAMILIES = {
    "controle": "echo a\x1bb", "nul": "echo a\x00b", "retour-chariot": "echo a\rb", "zero-largeur": "echo a\u200bb", "joint": "echo a\u200db",
    "trait-union-mou": "echo a\u00adb", "bom": "echo a\ufeffb", "rlo": "echo a\u202eb", "lro": "echo a\u202db", "lre": "echo a\u202ab",
    "rle": "echo a\u202bb", "pdf": "echo a\u202cb", "lri": "echo a\u2066b", "rli": "echo a\u2067b", "fsi": "echo a\u2068b", "pdi": "echo a\u2069b",
    "ligne-2028": "echo a\u2028b", "paragraphe-2029": "echo a\u2029b", "zone-privee": "echo a\ue000b", "non-attribue": "echo a\u0378b",
    "insecable": "echo a\u00a0b", "fine-insecable": "echo a\u202fb", "ideographique": "echo a\u3000b", "cadratin": "echo a\u2003b",
}
ACCENTED = ["echo é ü ç ß æ ñ ø å œ", "ls /srv/données/été", "echo 日本語 中文 한국어", "cat /home/zoë/naïve.txt", "echo Ünïcödé-ñame"]


@pytest.mark.parametrize("family", sorted(HIDDEN_FAMILIES))
def test_a_hidden_or_reversing_character_is_refused_outright_never_carded(tmp_path, upstream, family):  # noqa: F811
    for host in ("leurre-dev", "leurre-prod"):
        for mode in (Mode.AUTO, Mode.DEFAULT):
            v = _decide_tool(_src(tmp_path), mode, "ssh_run", {"host": host, "command": HIDDEN_FAMILIES[family]})
            assert v.decision is Decision.DENY and v.rule == "ops:hidden_chars", (family, host, mode, v.rule)
        v = _decide_tool(_src(tmp_path), Mode.AUTO, "ssh_copy", {"host": host, "remote_path": "/tmp/" + HIDDEN_FAMILIES[family][6:]})
        assert v.decision is Decision.DENY and v.rule == "ops:hidden_chars", (family, host)
        v = _decide_tool(_src(tmp_path), Mode.AUTO, "ssh_copy", {"host": host, "remote_path": "/tmp/ok", "local_path": "x" + HIDDEN_FAMILIES[family][6:]})
        assert v.decision is Decision.DENY and v.rule == "ops:hidden_chars", (family, host)


@pytest.mark.parametrize("command", ACCENTED)
def test_ordinary_accented_and_cjk_text_still_gets_its_normal_card(tmp_path, upstream, command):  # noqa: F811
    v = _decide_tool(_src(tmp_path), Mode.AUTO, "ssh_run", {"host": "leurre-dev", "command": command})
    assert v.decision is Decision.HITL and v.rule != "ops:hidden_chars", (command, v.rule)
    v = _decide_tool(_src(tmp_path), Mode.AUTO, "ssh_copy", {"host": "leurre-dev", "remote_path": "/srv/" + command[5:]})
    assert v.decision is Decision.HITL and v.rule != "ops:hidden_chars"


@pytest.mark.parametrize("command,mark", [("ls\n-la", "⟨\\n⟩"), ("ls\t-la", "⟨\\t⟩")])
def test_newline_and_tab_stay_allowed_and_are_written(tmp_path, upstream, command, mark):  # noqa: F811
    v = _decide_tool(_src(tmp_path), Mode.AUTO, "ssh_run", {"host": "leurre-dev", "command": command})
    assert v.decision is Decision.HITL and mark in v.reason


def test_the_refusal_names_the_command_in_escaped_form(tmp_path, upstream):  # noqa: F811
    v = _decide_tool(_src(tmp_path), Mode.AUTO, "ssh_run", {"host": "leurre-dev", "command": "echo ok\u202e; id"})
    assert v.decision is Decision.DENY and "⟨U+202E⟩" in v.reason and "\u202e" not in v.reason
