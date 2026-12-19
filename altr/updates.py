"""Actualizaciones: consulta el último release en GitHub y, si hay uno nuevo, corre el instalador.

El instalador (install.ps1 en Windows, install.sh en Linux) ya sabe cerrar AltR, reemplazar la
instalación y dejar la configuración como está; acá sólo se compara la versión, se baja el script
(de la rama main) y se lo lanza aparte. Nada de esto usa Qt: el controlador de la ventana de
Configuración y la bandeja lo llaman desde hilos de trabajo.
"""
from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

from . import __version__
from .config import app_dir

log = logging.getLogger("altr")

REPO = "FeroxShark/alt-r"
API_URL = f"https://api.github.com/repos/{REPO}/releases/latest"
INSTALL_URL = f"https://raw.githubusercontent.com/{REPO}/main/install.ps1"
INSTALL_SH_URL = f"https://raw.githubusercontent.com/{REPO}/main/install.sh"
RELEASES_URL = f"https://github.com/{REPO}/releases"
CHECK_EVERY = 24 * 3600       # chequeo silencioso al arrancar: una vez por día
TIMEOUT = 10

_LINUX_WRAPPER = (
    'log_file="$1"; script="$2"; '
    'if ! bash "$script" >"$log_file" 2>&1; then '
    'rc=$?; '
    'if command -v notify-send >/dev/null 2>&1; then '
    'notify-send "AltR" "Falló la actualización (código $rc). Mirá $log_file."; '
    'fi; '
    'exit "$rc"; '
    'fi'
)


class UpdateError(RuntimeError):
    """Mensaje pensado para mostrárselo al usuario."""


def parse_version(text: str) -> tuple[int, ...] | None:
    """'v0.2.1' -> (0, 2, 1). None si no parece una versión."""
    m = re.match(r"^\s*v?(\d+(?:\.\d+){0,3})", str(text or ""))
    return tuple(int(p) for p in m.group(1).split(".")) if m else None


def is_newer(candidate: str, current: str = __version__) -> bool:
    a, b = parse_version(candidate), parse_version(current)
    if a is None or b is None:
        return False
    n = max(len(a), len(b))
    return a + (0,) * (n - len(a)) > b + (0,) * (n - len(b))


def _get(url: str, accept: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": f"AltR/{__version__}", "Accept": accept})
    with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
        return r.read()


def check_latest() -> dict:
    """Consulta la API de GitHub. Devuelve {version, tag, url, newer, current}. Levanta
    UpdateError con un texto entendible si no se pudo (sin internet, sin releases, límite de GitHub)."""
    try:
        data = json.loads(_get(API_URL, "application/vnd.github+json").decode("utf-8"))
    except urllib.error.HTTPError as e:
        if e.code == 404:
            raise UpdateError("Todavía no hay versiones publicadas.") from None
        if e.code in (403, 429):
            raise UpdateError("GitHub no deja consultar ahora (demasiados pedidos). Probá en un rato.") from None
        raise UpdateError(f"GitHub respondió {e.code}.") from None
    except (urllib.error.URLError, TimeoutError, OSError):
        raise UpdateError("No pude conectar con GitHub. ¿Hay internet?") from None
    except ValueError:
        raise UpdateError("GitHub respondió algo que no entiendo.") from None
    tag = str(data.get("tag_name") or "")
    ver = parse_version(tag)
    if ver is None:
        raise UpdateError("No pude leer la versión del último release.")
    version = ".".join(str(p) for p in ver)
    return {"version": version, "tag": tag, "url": data.get("html_url") or RELEASES_URL,
            "newer": is_newer(version), "current": __version__}


# ----------------------------------------------------------------- chequeo diario
def state_file() -> Path:
    return app_dir() / "updates.json"


def _read_state() -> dict:
    try:
        data = json.loads(state_file().read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def record_check(version: str | None, now: float | None = None) -> None:
    """Anota cuándo se chequeó y qué versión salió (None = el chequeo falló: se reintenta mañana
    igual, así una racha sin internet no martilla a GitHub)."""
    state = _read_state()
    state["checked"] = time.time() if now is None else now
    if version:
        state["latest"] = version
    try:
        state_file().parent.mkdir(parents=True, exist_ok=True)
        state_file().write_text(json.dumps(state), encoding="utf-8")
    except OSError:
        log.debug("no pude guardar updates.json", exc_info=True)


def due(now: float | None = None) -> bool:
    """¿Pasó más de un día desde el último chequeo?"""
    last = _read_state().get("checked", 0)
    now = time.time() if now is None else now
    return not isinstance(last, (int, float)) or now - last >= CHECK_EVERY or last > now


def known_newer() -> str:
    """La versión nueva que ya vio el último chequeo, o "" si no hay (o ya se instaló)."""
    latest = str(_read_state().get("latest") or "")
    return latest if latest and is_newer(latest) else ""


# ------------------------------------------------------------------ instalación
def _is_windows() -> bool:
    return os.name == "nt"


def _is_linux() -> bool:
    return not _is_windows() and os.name == "posix" and sys.platform.startswith("linux")


def _linux_install_dir() -> Path:
    base = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(base) / "altr"


def is_installed() -> bool:
    """True si AltR corre desde una instalación (no directo desde el código fuente)."""
    if _is_windows():
        return True
    if not _is_linux():
        return False
    # Si se está importando directo desde un checkout (hay pyproject.toml al lado), no está instalado
    if (Path(__file__).resolve().parent.parent / "pyproject.toml").is_file():
        return False
    prefix = Path(sys.prefix)
    if (prefix / ".altr-installed").is_file():
        return True
    try:
        return prefix.resolve().is_relative_to(_linux_install_dir().resolve())
    except OSError:
        return False


def can_update() -> bool:
    """True si en este sistema y modo de ejecución se puede actualizar desde la app."""
    if _is_windows():
        return True
    if _is_linux():
        return is_installed()
    return False


def update_log_path() -> Path:
    return app_dir() / "update.log"


def download_installer(dest_dir: Path | None = None) -> Path:
    """Baja install.ps1 (Windows) o install.sh (Linux) de la rama main y lo valida."""
    if _is_windows():
        url, filename, marker = INSTALL_URL, "install.ps1", "Install-AltR"
    elif _is_linux():
        url, filename, marker = INSTALL_SH_URL, "install.sh", "altr_install_main"
    else:
        raise UpdateError("Actualizar desde acá sólo funciona en Windows y Linux.")
    try:
        body = _get(url, "text/plain")
    except (urllib.error.URLError, TimeoutError, OSError):
        raise UpdateError("No pude bajar el instalador de GitHub. ¿Hay internet?") from None
    text = body.decode("utf-8", errors="replace")
    if marker not in text or len(text) < 500:
        raise UpdateError("El instalador que bajé no es el esperado; no lo ejecuto.")
    folder = Path(dest_dir) if dest_dir else Path(tempfile.mkdtemp(prefix="altr-update-"))
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / filename
    path.write_text(text, encoding="utf-8", newline="")
    if not _is_windows():
        try:
            path.chmod(0o700)
        except OSError:
            pass
    return path


def launch_installer(script: Path) -> None:
    """Corre el instalador aparte (cierra AltR, reemplaza la instalación y lo vuelve a abrir)."""
    if _is_windows():
        flags = getattr(subprocess, "CREATE_NEW_CONSOLE", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        cmd = ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script)]
        try:
            subprocess.Popen(cmd, creationflags=flags, close_fds=True)
        except OSError as e:
            raise UpdateError(f"No pude abrir PowerShell: {e}") from None
        return

    if _is_linux():
        if not is_installed():
            raise UpdateError("AltR está corriendo desde el código sin instalar; actualizalo desde el "
                              "repositorio o corriendo install.sh.")
        log_path = update_log_path()
        try:
            log_path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            raise UpdateError(f"No pude preparar el registro de actualización: {e}") from None
        cmd = ["bash", "-c", _LINUX_WRAPPER, "altr-update", str(log_path), str(script)]
        try:
            subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
                close_fds=True,
            )
        except OSError as e:
            raise UpdateError(f"No pude lanzar el instalador: {e}") from None
        return

    raise UpdateError("Actualizar desde acá sólo funciona en Windows y Linux.")


def update_now() -> None:
    if _is_linux() and not is_installed():
        raise UpdateError("AltR está corriendo desde el código sin instalar; actualizalo desde el "
                          "repositorio o corriendo install.sh.")
    launch_installer(download_installer())
