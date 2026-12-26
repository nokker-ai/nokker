"""Manifeste de l'Atelier : refus nets, droits, empreintes (nokker/atelier/spec.py)."""
from __future__ import annotations

import copy

import pytest

from nokker.atelier import spec as S

GOOD = {
    "name": "Veille prix trottinette", "purpose": "Relève chaque jour le prix d'une trottinette sur trois boutiques.",
    "schedule": {"cron": "0 7 * * *", "tz": "Europe/Zurich"},
    "domains": ["www.digitec.ch", "www.galaxus.ch", "*.melectronics.ch"], "mounts": [],
    "notify": {"channel": "app", "when": "change"},
    "budget": {"runs_per_day": 4, "seconds_per_run": 60, "memory_mb": 256, "bytes_out_mb": 5, "model_calls_per_day": 2},
}


def man(**over):
    d = copy.deepcopy(GOOD)
    d.update(over)
    return d


def test_a_good_manifest_is_accepted_and_normalized():
    m = S.validate_manifest(man(domains=["WWW.Digitec.ch.", "www.digitec.ch"]))
    assert m.domains == ("www.digitec.ch",) and m.entry == "main.py" and m.runtime == "python"
    assert m.to_json()["schedule"] == {"cron": "0 7 * * *", "tz": "Europe/Zurich"}


@pytest.mark.parametrize("key", sorted(S.EXIT_KEYS))
def test_leaving_the_sandbox_is_refused_by_name(key):
    with pytest.raises(S.AtelierError) as e:
        S.validate_manifest(man(**{key: True}))
    assert e.value.code == "sandbox_exit"


@pytest.mark.parametrize("dom,code", [
    ("127.0.0.1", "domain_ip"), ("10.0.0.5", "domain_ip"), ("localhost", "domain_private"), ("nas.local", "domain_private"),
    ("box.internal", "domain_private"), ("machine.ts.net", "domain_private"), ("http://x.ch", "domain_invalid"),
    ("x.ch/path", "domain_invalid"), ("user@x.ch", "domain_invalid"), ("x.ch:8080", "domain_invalid"),
    ("*.com", "domain_too_wide"), ("*.co.uk", "domain_too_wide"), ("*", "domain_invalid"), ("", "domain_invalid"),
    ("-x.ch", "domain_invalid"), ("[::1]", "domain_ip"),
])
def test_bad_domains(dom, code):
    with pytest.raises(S.AtelierError) as e:
        S.validate_manifest(man(domains=[dom]))
    assert e.value.code == code, dom


def test_domains_are_mandatory_and_bounded():
    bad = copy.deepcopy(GOOD)
    del bad["domains"]
    with pytest.raises(S.AtelierError) as e:
        S.validate_manifest(bad)
    assert e.value.code == "domain_missing"
    assert S.validate_manifest(man(domains=[])).domains == ()  # aucun réseau : permis
    with pytest.raises(S.AtelierError) as e:
        S.validate_manifest(man(domains=[f"s{i}.exemple.ch" for i in range(S.MAX_DOMAINS + 1)]))
    assert e.value.code == "domain_too_many"


@pytest.mark.parametrize("cron", ["* * * * *", "*/5 * * * *", "0,10,20 * * * *", "*/14 * * * *", "0 * * * *x"])
def test_schedule_too_frequent_or_unreadable(cron):
    with pytest.raises(S.AtelierError) as e:
        S.validate_manifest(man(schedule={"cron": cron, "tz": "Europe/Zurich"}))
    assert e.value.code in ("schedule_too_frequent", "schedule_invalid")


@pytest.mark.parametrize("cron", ["0 7 * * *", "*/15 * * * *", "0 */2 * * 1-5", "30 8,20 * * *"])
def test_schedules_that_pass(cron):
    assert S.validate_manifest(man(schedule={"cron": cron, "tz": "Europe/Zurich"})).schedule["cron"] == cron


def test_unknown_timezone_is_refused():
    with pytest.raises(S.AtelierError) as e:
        S.validate_manifest(man(schedule={"cron": "0 7 * * *", "tz": "Mars/Olympus"}))
    assert e.value.code == "schedule_invalid"


@pytest.mark.parametrize("bad", [None, {}, {"runs_per_day": 4}, {**GOOD["budget"], "runs_per_day": 0},
                                 {**GOOD["budget"], "runs_per_day": True}, {**GOOD["budget"], "seconds_per_run": -1}])
def test_budget_is_mandatory_everywhere(bad):
    with pytest.raises(S.AtelierError) as e:
        S.validate_manifest(man(budget=bad))
    assert e.value.code == "budget_missing"


def test_budget_caps():
    with pytest.raises(S.AtelierError) as e:
        S.validate_manifest(man(budget={**GOOD["budget"], "runs_per_day": 97}))
    assert e.value.code == "budget_too_high"


@pytest.mark.parametrize("path,code", [
    ("/", "mount_system"), ("/etc", "mount_system"), ("/etc/ssh", "mount_system"), ("~", "mount_invalid"),
    ("/home", "mount_system"), ("../x", "mount_invalid"), ("relatif/x", "mount_invalid"),
    ("~/.ssh", "mount_secret"), ("/home/u/.aws/creds", "mount_secret"), ("~/Documents/../.ssh", "mount_invalid"),
])
def test_mount_paths_are_still_checked_for_the_card_that_will_choose_them(path, code):
    with pytest.raises(S.AtelierError) as e:
        S.norm_mount(path)
    assert e.value.code == code, path
    assert S.norm_mount("~/Documents/prix") == "~/Documents/prix"


@pytest.mark.parametrize("mounts", [["~/Documents/prix"], ["/home/u/x"], "~/x", ["~/.ssh"]])
def test_a_manifest_from_the_model_cannot_choose_a_folder_of_the_person(mounts):
    """HPC : le texte dit « sans aucune donnée de la personne » ; un dossier ne se choisit que sur SA carte."""
    with pytest.raises(S.AtelierError) as e:
        S.validate_manifest(man(mounts=mounts))
    assert e.value.code == "mount_not_allowed" and "sa carte" in str(e.value)
    assert S.validate_manifest(man(mounts=[])).mounts == () and S.validate_manifest(GOOD).mounts == ()


def test_the_schedule_error_is_a_fixed_french_text():
    for bad in ("0 7 * *", "pas un cron", "99 7 * * *"):
        with pytest.raises(S.AtelierError) as e:
            S.validate_manifest(man(schedule={"cron": bad, "tz": "Europe/Zurich"}))
        assert str(e.value) == "horaire illisible : 5 champs cron attendus, par exemple 0 8 * * *" or e.value.code in (
            "schedule_too_frequent",)


def test_purpose_name_notify_are_mandatory():
    for field in ("purpose", "notify"):
        d = copy.deepcopy(GOOD)
        del d[field]
        with pytest.raises(S.AtelierError):
            S.validate_manifest(d)
    with pytest.raises(S.AtelierError):
        S.validate_manifest(man(name="../etc"))
    with pytest.raises(S.AtelierError) as e:
        S.validate_manifest(man(notify={"channel": "sms", "when": "change"}))
    assert e.value.code == "notify_missing"
    with pytest.raises(S.AtelierError) as e:
        S.validate_manifest(man(purpose="x" * 201))
    assert e.value.code == "purpose_missing"


def test_files_rules():
    assert S.validate_files({"main.py": "print(1)"}) == {"main.py": "print(1)"}
    for bad in ({}, {"util.py": "x"}, {"/etc/x.py": "x", "main.py": "x"}, {"../x.py": "x", "main.py": "x"},
                {"main.py": "x" * (S.MAX_CODE_BYTES + 1)}, {"main.py": b"x"}):
        with pytest.raises(S.AtelierError):
            S.validate_files(bad)


def test_rights_change_needs_a_new_card_a_code_repair_does_not():
    old = S.validate_manifest(GOOD)
    assert S.needs_new_card(old, S.validate_manifest(man(purpose="Autre phrase d'objet."))) == ["purpose"]  # ce que la carte annonce
    assert S.needs_new_card(old, S.validate_manifest(man(name="Autre nom"))) == ["name"]
    assert S.needs_new_card(old, S.validate_manifest(man(entry="autre.py"))) == ["entry"]
    assert S.needs_new_card(old, S.validate_manifest(GOOD)) == []
    assert S.needs_new_card(old, S.validate_manifest(man(domains=["www.digitec.ch"]))) == ["domains"]
    assert S.needs_new_card(old, S.validate_manifest(man(schedule={"cron": "0 8 * * *", "tz": "Europe/Zurich"}))) == ["schedule"]
    assert S.needs_new_card(old, S.validate_manifest(man(notify={"channel": "telegram", "when": "change"}))) == ["notify"]
    import dataclasses
    assert S.needs_new_card(old, dataclasses.replace(old, mounts=("~/Documents/prix",))) == ["mounts"]  # choisis sur la carte
    assert S.needs_new_card(old, S.validate_manifest(man(budget={**GOOD["budget"], "memory_mb": 512}))) == ["budget"]


def test_approval_is_bound_to_the_code_and_the_rights():
    m = S.validate_manifest(GOOD)
    a = S.approval_digest(S.code_sha({"main.py": "print(1)"}), m)
    assert a == S.approval_digest(S.code_sha({"main.py": "print(1)"}), m)  # stable
    assert a != S.approval_digest(S.code_sha({"main.py": "print(2)"}), m)  # un octet de code
    assert a != S.approval_digest(S.code_sha({"main.py": "print(1)"}), S.validate_manifest(man(domains=[])))  # un droit
    assert S.code_sha({"a.py": "x", "b.py": "y"}) == S.code_sha({"b.py": "y", "a.py": "x"})  # ordre sans effet
    assert S.code_sha({"ab.py": "c"}) != S.code_sha({"a.py": "bc"})  # pas de collision de concaténation
