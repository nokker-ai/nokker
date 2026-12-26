"""Ce qui change d'un système à l'autre pour le nœud `desktop` (M1, docs/DESKTOP-DIRECT.md §5) : clé d'épinglage du binaire amont,
variables d'environnement passées au CLI, inactivité de la personne, dossier d'exécution, combinaison de collage, lecture des
processus du terminal. L'implémentation Linux est le code qui était dans `node.py`, déplacé tel quel (même comportement, mêmes tests).
La politique (listes d'applis, grammaire des touches) reste dans `policy.py` : le noyau n'a pas besoin de connaître le système du nœud."""
from __future__ import annotations

import os
import subprocess
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class ProcInfo:
    """Un processus fils d'un terminal : de quoi savoir s'il attend une commande."""
    pid: int
    comm: str            # nom donné par le programme lui-même (falsifiable : jamais seul, voir `exe`)
    pgrp: int
    tpgid: int           # groupe de premier plan du pty ; égal à pgrp quand le processus tient le premier plan
    exe: str | None      # chemin RÉEL du binaire (None : illisible)


@dataclass(frozen=True)
class HostOS:
    name: str                                            # "linux" | "macos"
    pin_os: str                                          # préfixe de la clé du lock : linux-x86_64, darwin-aarch64
    env_keys: tuple[str, ...]                            # variables transmises au CLI amont (le reste est coupé)
    paste_combo: str                                     # collage par le presse-papiers (repli physique)
    idle: Callable[[], float | None]                     # secondes sans activité de la personne ; None = illisible (refus)
    runtime_dir: Callable[[], Path]                      # état éphémère du nœud (privé, effacé)
    children: Callable[[int, Path], list[ProcInfo]]      # fils à terminal du processus d'une fenêtre de terminal ; lève OSError/ValueError
    proc_name: Callable[[int, Path], str | None]         # nom du processus pid (affichage seulement)
    # Identité d'une appli (liste des applis de l'amont, pid, nom affiché) → clé des tables ; "" = non vérifiée = refusée.
    # None : la clé est le nom normalisé (Linux). macOS : bundle id contrôlé par le chemin de l'exécutable (jamais le nom ni le titre).
    identify: Callable[[Callable[[], list[dict]], int, str], str] | None = None
    # Combinaison INTERDITE sur ce système (en plus de la grammaire commune) : None = permise. `cmd` n'existe pas sous Linux.
    key_refused: Callable[[str], bool] = lambda combo: "cmd" in combo.split("+")[:-1]
    # L'écran est-il verrouillé ? True/False ; None = illisible (refus). Sans objet sous Linux (None non appelé : `locked` absent).
    locked: Callable[[], bool | None] | None = None

    def pin_key(self, machine: str) -> str:
        m = machine.lower()
        return f"{self.pin_os}-{'x86_64' if m in ('x86_64', 'amd64') else 'aarch64' if m in ('arm64', 'aarch64') else m}"


# ───────────────────────────────────── Linux ─────────────────────────────────────
def _idle_xss() -> float | None:
    """Inactivité X par l'extension MIT-SCREEN-SAVER (libXss), sans binaire à installer : None si illisible."""
    import ctypes
    import ctypes.util

    try:
        x11, xss = ctypes.CDLL(ctypes.util.find_library("X11") or "libX11.so.6"), \
            ctypes.CDLL(ctypes.util.find_library("Xss") or "libXss.so.1")
    except OSError:
        return None

    class Info(ctypes.Structure):
        _fields_ = [("window", ctypes.c_ulong), ("state", ctypes.c_int), ("kind", ctypes.c_int),
                    ("til_or_since", ctypes.c_ulong), ("idle", ctypes.c_ulong), ("eventMask", ctypes.c_ulong)]
    x11.XOpenDisplay.restype = ctypes.c_void_p
    x11.XDefaultRootWindow.restype = ctypes.c_ulong
    xss.XScreenSaverAllocInfo.restype = ctypes.POINTER(Info)
    dpy = x11.XOpenDisplay(None)
    if not dpy:
        return None
    try:
        info = xss.XScreenSaverAllocInfo()
        ok = xss.XScreenSaverQueryInfo(ctypes.c_void_p(dpy), ctypes.c_ulong(x11.XDefaultRootWindow(ctypes.c_void_p(dpy))), info)
        return info.contents.idle / 1000.0 if ok else None
    finally:
        x11.XCloseDisplay(ctypes.c_void_p(dpy))


def xprintidle() -> float | None:
    """Secondes depuis la dernière entrée clavier/souris sur l'écran X : le binaire `xprintidle` s'il existe, sinon libXss ;
    None si illisible (pas d'écran) : le geste physique est alors refusé, jamais tenté à l'aveugle."""
    try:
        out = subprocess.run(["xprintidle"], capture_output=True, text=True, timeout=3, check=False)
        if out.returncode == 0:
            return int(out.stdout.strip()) / 1000.0
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    try:
        return _idle_xss()
    except Exception:  # noqa: BLE001 — jamais d'exception d'une sonde : « illisible » = refus
        return None


def _linux_runtime_dir() -> Path:
    base = os.environ.get("XDG_RUNTIME_DIR") or tempfile.gettempdir()
    return Path(base) / "nokker-desktop"


def _linux_children(proc_root: Path, pid: int) -> list[ProcInfo]:
    """Fils du processus `pid` qui ont un terminal (les assistants sans terminal sont ignorés), lus dans /proc."""
    out: list[ProcInfo] = []
    for entry in proc_root.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            raw = (entry / "stat").read_text()
        except OSError:
            continue
        comm = raw[raw.index("(") + 1: raw.rindex(")")]
        f = raw[raw.rindex(")") + 2:].split()
        if int(f[1]) != pid or int(f[4]) == 0:  # pas un fils, ou sans terminal
            continue
        try:
            exe: str | None = os.path.realpath(os.readlink(entry / "exe")).removesuffix(" (deleted)")
        except OSError:
            exe = None
        out.append(ProcInfo(pid=int(entry.name), comm=comm, pgrp=int(f[2]), tpgid=int(f[5]), exe=exe))
    return out


def _linux_proc_name(proc_root: Path, pid: int) -> str | None:
    try:
        raw = (proc_root / str(pid) / "stat").read_text()
        return raw[raw.index("(") + 1: raw.rindex(")")]
    except (OSError, ValueError):
        return None


LINUX = HostOS(
    name="linux", pin_os="linux",
    env_keys=("PATH", "DISPLAY", "WAYLAND_DISPLAY", "XAUTHORITY", "DBUS_SESSION_BUS_ADDRESS", "XDG_RUNTIME_DIR",
              "HOME", "LANG", "LC_ALL", "AT_SPI_BUS_ADDRESS"),
    paste_combo="ctrl+v",
    idle=lambda: xprintidle(),
    runtime_dir=_linux_runtime_dir,
    children=lambda pid, root: _linux_children(root, pid),
    proc_name=lambda pid, root: _linux_proc_name(root, pid),
)




# ───────────────────────────────────── macOS (M1, NON vérifié sur un Mac avant le spike) ─────────────────────────────────────
MAC_APP_ROOTS = ("/Applications/", "/System/Applications/", "/System/Library/CoreServices/")


def _mac_exe_of(pid: int) -> str | None:
    """Chemin réel de l'exécutable du processus (libproc `proc_pidpath`) : ce que le processus EST, pas ce qu'il se nomme."""
    import ctypes
    import ctypes.util

    try:
        lib = ctypes.CDLL(ctypes.util.find_library("proc") or "/usr/lib/libproc.dylib")
        buf = ctypes.create_string_buffer(4096)
        n = lib.proc_pidpath(ctypes.c_int(pid), buf, ctypes.c_uint32(len(buf)))
        return buf.value.decode("utf-8") if n > 0 else None
    except (OSError, AttributeError, UnicodeDecodeError):
        return None


def _mac_bundle_id(app_dir: str) -> str | None:
    import plistlib

    try:
        with open(os.path.join(app_dir, "Contents", "Info.plist"), "rb") as f:
            v = plistlib.load(f).get("CFBundleIdentifier")
        return v if isinstance(v, str) else None
    except (OSError, ValueError, plistlib.InvalidFileException):
        return None


def mac_identify(list_apps: Callable[[], list[dict]], pid: int, name: str, *, exe_of: Callable[[int], str | None] | None = None,
                 bundle_id_of: Callable[[str], str | None] | None = None, roots: tuple[str, ...] | None = None) -> str:
    """Bundle id (minuscules) de l'appli qui tient `pid`, ou "" si on ne peut pas le PROUVER : l'amont dit un bundle id pour ce pid,
    le chemin réel de l'exécutable est dans une `.app` d'un dossier système ou `Applications` de la personne, et l'Info.plist de cette
    `.app` porte le MÊME bundle id. Le nom affiché et le titre de la fenêtre ne comptent jamais (falsifiables)."""
    exe_of, bundle_id_of = exe_of or _mac_exe_of, bundle_id_of or _mac_bundle_id
    roots = roots if roots is not None else (*MAC_APP_ROOTS, os.path.join(os.path.expanduser("~"), "Applications") + "/")
    row = next((a for a in list_apps() if isinstance(a, dict) and a.get("pid") == pid), None)
    claimed = str((row or {}).get("bundle_id") or "").strip()
    exe = exe_of(pid) if pid > 0 else None
    if not claimed or not exe or not exe.startswith(roots) or ".app/" not in exe:
        return ""
    app_dir = exe[: exe.index(".app/") + 4]
    real = bundle_id_of(app_dir)
    if not real or real.lower() != claimed.lower():
        return ""
    key = claimed.lower()
    from nokker.desktop.policy import norm_app

    # Les tables comparent des noms NORMALISÉS (`.desktop`, `.exe`, `.bin` et un numéro de version final sont retirés) : un bundle id que
    # cette normalisation change (`com.apple.textedit.exe`, `…textedit.2`) prendrait la place de l'appli sans ce suffixe. Refusé.
    return key if norm_app(key) == key else ""


def _mac_idle() -> float | None:
    """Secondes sans activité : CGEventSourceSecondsSinceLastEventType, sinon HIDIdleTime d'ioreg ; None si illisible."""
    import ctypes
    import ctypes.util

    try:
        cg = ctypes.CDLL(ctypes.util.find_library("ApplicationServices") or "ApplicationServices")
        cg.CGEventSourceSecondsSinceLastEventType.restype = ctypes.c_double
        cg.CGEventSourceSecondsSinceLastEventType.argtypes = [ctypes.c_int32, ctypes.c_uint32]
        v = float(cg.CGEventSourceSecondsSinceLastEventType(0, 0xFFFFFFFF))  # état combiné de la session, tout type d'événement
        if v >= 0:
            return v
    except (OSError, AttributeError):
        pass
    try:
        out = subprocess.run(["ioreg", "-c", "IOHIDSystem"], capture_output=True, text=True, timeout=3, check=False).stdout
        import re
        m = re.search(r'"HIDIdleTime"\s*=\s*(\d+)', out)
        return int(m.group(1)) / 1e9 if m else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def _mac_locked() -> bool | None:
    """Écran verrouillé (`IOConsoleLocked` d'ioreg) ; None si illisible."""
    try:
        out = subprocess.run(["ioreg", "-n", "Root", "-d1"], capture_output=True, text=True, timeout=3, check=False)
        if out.returncode != 0:
            return None
        import re
        m = re.search(r'"IOConsoleLocked"\s*=\s*(Yes|No)', out.stdout)
        return m.group(1) == "Yes" if m else False
    except (OSError, subprocess.SubprocessError):
        return None


def _mac_runtime_dir() -> Path:
    return Path(os.environ.get("TMPDIR") or tempfile.gettempdir()) / "nokker-desktop"


def parse_ps(text: str) -> list[ProcInfo]:
    """Sortie de `ps -axww -o pid=,ppid=,pgid=,tpgid=,tty=,comm=` (une ligne par processus ; comm = chemin de l'exécutable)."""
    out: list[ProcInfo] = []
    for line in text.splitlines():
        f = line.split(None, 5)
        if len(f) < 6:
            continue
        pid, _ppid, pgrp, tpgid, tty, comm = f
        if tty in ("??", "-"):  # sans terminal
            continue
        out.append(ProcInfo(pid=int(pid), comm=os.path.basename(comm), pgrp=int(pgrp), tpgid=int(tpgid),
                            exe=comm if comm.startswith("/") else None))
    return out


def _mac_children(pid: int, _root: Path) -> list[ProcInfo]:
    r = subprocess.run(["ps", "-axww", "-o", "pid=,ppid=,pgid=,tpgid=,tty=,comm="], capture_output=True, text=True, timeout=5, check=True)
    ppid_of = {}
    for line in r.stdout.splitlines():
        f = line.split(None, 2)
        if len(f) >= 2:
            ppid_of[int(f[0])] = int(f[1])
    return [k for k in parse_ps(r.stdout) if ppid_of.get(k.pid) == pid]


def _mac_proc_name(pid: int, _root: Path) -> str | None:
    try:
        r = subprocess.run(["ps", "-p", str(pid), "-o", "comm="], capture_output=True, text=True, timeout=3, check=False)
        return os.path.basename(r.stdout.strip()) or None
    except (OSError, subprocess.SubprocessError):
        return None


MACOS = HostOS(
    name="macos", pin_os="darwin",
    env_keys=("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "USER", "__CF_USER_TEXT_ENCODING"),
    paste_combo="cmd+v",
    idle=_mac_idle,
    runtime_dir=_mac_runtime_dir,
    children=_mac_children,
    proc_name=_mac_proc_name,
    identify=lambda list_apps, pid, name: mac_identify(list_apps, pid, name),
    key_refused=lambda combo: False,
    locked=_mac_locked,
)


def current() -> HostOS:
    """Le système sur lequel tourne le nœud."""
    import sys

    return MACOS if sys.platform == "darwin" else LINUX
