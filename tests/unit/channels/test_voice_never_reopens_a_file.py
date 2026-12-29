"""La note vocale est lue par le décodeur ISOLÉ (autre conteneur) ; le noyau ne décode rien et ne passe au modèle qu'un tableau de nombres, jamais un chemin ni un
flux de fichier. Une base sans ces garanties ne passe pas."""
import ast
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[3]
CHANNELS = ROOT / "nokker" / "channels"


def _tree(name: str) -> ast.Module:
    return ast.parse((CHANNELS / name).read_text(encoding="utf-8"))


def _transcribe() -> ast.FunctionDef:
    cls = next(n for n in _tree("common.py").body if isinstance(n, ast.ClassDef) and n.name == "FasterWhisperTranscriber")
    return next(n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == "transcribe")


def test_the_decoder_module_is_there_and_exposes_the_decoder():
    text = (CHANNELS / "audio.py").read_text(encoding="utf-8")
    assert "def decode_voice" in text and "ALLOWED_FORMATS" in text and "ALLOWED_CODECS" in text


def test_the_kernel_never_decodes_a_note_itself():
    """Aucun module du noyau, hors le décodeur isolé, n'importe ou n'appelle `decode_voice` (ni PyAV)."""
    offenders = []
    for path in sorted((ROOT / "nokker").rglob("*.py")):
        rel = path.relative_to(ROOT / "nokker").as_posix()
        if rel in ("channels/audio.py", "channels/voice_decoder.py"):
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            names = [a.name for a in node.names] if isinstance(node, ast.Import | ast.ImportFrom) else []
            module = getattr(node, "module", "") or ""
            if "decode_voice" in names or module == "av" or "av" in names or module.startswith("av."):
                offenders.append(f"{rel}:{node.lineno}")
            if isinstance(node, ast.Call) and getattr(node.func, "id", getattr(node.func, "attr", "")) == "decode_voice":
                offenders.append(f"{rel}:{node.lineno}")
    assert not offenders, offenders


def test_the_transcriber_asks_the_isolated_decoder_and_hands_the_model_the_array_only():
    fn = _transcribe()
    calls = [n for n in ast.walk(fn) if isinstance(n, ast.Call)]
    assert any(isinstance(c.func, ast.Name) and c.func.id == "decode_remote" for c in calls)
    model_calls = [c for c in calls if isinstance(c.func, ast.Attribute) and c.func.attr == "transcribe"]
    assert len(model_calls) == 1
    arg = model_calls[0].args[0]
    assert isinstance(arg, ast.Name) and arg.id == "audio"  # la sortie du décodeur isolé, pas `data`, un chemin ou un flux
    names = {n.id for n in ast.walk(fn) if isinstance(n, ast.Name)}
    assert not names & {"open", "BytesIO", "NamedTemporaryFile", "mkstemp", "Path", "tempfile"}
    attrs = {n.attr for n in ast.walk(fn) if isinstance(n, ast.Attribute)}
    assert not attrs & {"BytesIO", "NamedTemporaryFile", "mkstemp", "write_bytes", "open"}


def test_the_client_has_no_fallback_and_one_fixed_socket_path():
    text = (CHANNELS / "voice_client.py").read_text(encoding="utf-8")
    assert "decode_voice" not in text and "environ" not in text and "getenv" not in text
    assert 'w.SOCKET_PATH' in text and 'SOCKET_PATH = "/run/voice/decoder.sock"' in (CHANNELS / "voice_wire.py").read_text(encoding="utf-8")


def _compose() -> dict:
    return yaml.safe_load((ROOT / "deploy/lokkal/docker-compose.yml").read_text(encoding="utf-8"))


def test_the_decoder_container_is_isolated_in_the_shipped_compose():
    doc = _compose()
    svc = doc["services"]["voice-decoder"]
    assert svc["network_mode"] == "none" and svc["read_only"] is True and svc["cap_drop"] == ["ALL"]
    assert "no-new-privileges:true" in svc["security_opt"] and not any("seccomp" in o or "unconfined" in o for o in svc["security_opt"])
    assert "environment" not in svc and "env_file" not in svc and "networks" not in svc
    assert "pid" not in svc and "privileged" not in svc and "cap_add" not in svc and "ports" not in svc
    assert svc["user"].split(":")[0] not in ("0", "root") and "NOKKER_UID" not in svc["user"]
    assert svc["volumes"] == ["voice-sock:/run/voice"]  # le seul volume : la socket
    assert svc["mem_limit"] and svc["pids_limit"] and svc["cpus"]
    assert svc["entrypoint"][-2:] == ["nokker.channels.voice_decoder", "serve"]


def test_the_kernel_shares_only_the_socket_volume_and_a_group_with_the_decoder():
    doc = _compose()
    core = doc["services"]["core"]
    assert "voice-sock:/run/voice" in core["volumes"] and "10011" in [str(g) for g in core["group_add"]]
    users = {name: svc for name, svc in doc["services"].items() if any(str(v).startswith("voice-sock:") for v in svc.get("volumes", []))}
    assert set(users) == {"core", "voice-init", "voice-decoder"}


def test_an_unavailable_decoder_is_answered_with_voice_unavailable_before_the_generic_refusal():
    tree = _tree("common.py")
    handlers = [h for n in ast.walk(tree) if isinstance(n, ast.Try) for h in n.handlers
                if isinstance(h.type, ast.Name) and h.type.id in ("VoiceLimit", "VoiceUnavailable", "VoiceError")]
    order = [h.type.id for h in handlers]
    assert order.index("VoiceUnavailable") < order.index("VoiceError")  # la sous-classe d'abord, sinon « note vide » serait dit
    unavailable = next(h for h in handlers if h.type.id == "VoiceUnavailable")
    assert 'voice_unavailable' in ast.unparse(unavailable) and 'voice_off' not in ast.unparse(unavailable)  # « pas activées » serait faux


def test_an_update_starts_the_decoder_with_the_other_base_services():
    """`install.sh --update` remplace docker-compose.yml par celui du paquet puis relance tout sauf les services optionnels arrêtés exprès :
    le décodeur et son initialisation n'en font pas partie, ils démarrent donc à la mise à jour."""
    import re

    text = (ROOT / "deploy/lokkal/install.sh").read_text(encoding="utf-8")
    optional = re.search(r'^OPTIONAL_SERVICES="([^"]*)"', text, re.M).group(1).split()
    assert not {"voice-decoder", "voice-init"} & set(optional)
    assert 'for f in docker-compose.yml' in text and "--remove-orphans" in text
    services = _compose()["services"]
    assert "profiles" not in services["voice-decoder"] and "profiles" not in services["voice-init"]


def test_the_image_proof_script_is_shipped_and_names_what_it_proves():
    script = (ROOT / "tests/image/voice-isolation.sh").read_text(encoding="utf-8")
    for needle in ("voice-decoder", "/proc", "1.1.1.1", "10010", "voice_real_inputs.py", "VoiceUnavailable", "run_isolated", "compose stop voice-decoder"):
        assert needle in script, needle
    assert (ROOT / "tests/image/voice_real_inputs.py").exists()


def test_the_vorbis_note_is_a_fixed_file_with_its_fingerprint():
    """Le wheel de PyAV n'a pas d'encodeur vorbis : la note du banc d'image est un fichier fixe, dont l'empreinte est écrite dans le banc."""
    import hashlib
    import re

    bench = (ROOT / "tests/image/voice_real_inputs.py").read_text(encoding="utf-8")
    want = re.search(r'VORBIS_SHA256 = "([0-9a-f]{64})"', bench).group(1)
    data = (ROOT / "tests/fixtures/voice/vorbis-sine-1s.ogg").read_bytes()
    assert data[:4] == b"OggS" and hashlib.sha256(data).hexdigest() == want
    assert "libvorbis" not in bench and "/f:ro" in (ROOT / "tests/image/voice-isolation.sh").read_text(encoding="utf-8")
