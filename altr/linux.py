"""Capa de Linux (Hyprland / Wayland): selección, atajos globales, consultas del compositor,
instancia única y arranque con la sesión.

Se puede importar en Windows sin fallar (las llamadas específicas de POSIX se protegen).
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Callable

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None  # type: ignore[assignment]

from .hotkeys import (
    HYPR_MOD_ALT,
    HYPR_MOD_CTRL,
    HYPR_MOD_SHIFT,
    HYPR_MOD_SUPER,
    HotkeyError,
    HyprlandHotkey,
    normalize_hyprland_key,
    to_hyprland,
)

log = logging.getLogger("altr")

_CLIP_TIMEOUT = 1.5
_HYPR_TIMEOUT = 2.0
_EVENT_PREFIX = "altr:"
_HYPR_MOD_BITS = (
    (HYPR_MOD_CTRL, "CTRL"),
    (HYPR_MOD_ALT, "ALT"),
    (HYPR_MOD_SHIFT, "SHIFT"),
    (HYPR_MOD_SUPER, "SUPER"),
)


# ----------------------------------------------------------- consultas Hyprland
def _runtime_dir() -> Path:
    rd = os.environ.get("XDG_RUNTIME_DIR")
    if rd:
        return Path(rd)
    if hasattr(os, "getuid"):
        cand = Path(f"/run/user/{os.getuid()}")
        if cand.is_dir():
            return cand
    return Path(tempfile.gettempdir())


def _socket1_path() -> Path | None:
    sig = os.environ.get("HYPRLAND_INSTANCE_SIGNATURE", "").strip()
    if not sig:
        return None
    return _runtime_dir() / "hypr" / sig / ".socket.sock"


def _hypr_socket_query(cmd: str, timeout: float = _HYPR_TIMEOUT) -> str | None:
    """Consulta directa a `.socket.sock` de Hyprland (evita lanzar `hyprctl`)."""
    if not hasattr(socket, "AF_UNIX"):
        return None
    path = _socket1_path()
    if path is None or not path.exists():
        return None
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        s.settimeout(timeout)
        s.connect(str(path))
        s.sendall(cmd.encode("utf-8"))
        chunks: list[bytes] = []
        while True:
            data = s.recv(65536)
            if not data:
                break
            chunks.append(data)
        return b"".join(chunks).decode("utf-8", errors="replace")
    except OSError:
        return None
    finally:
        try:
            s.close()
        except OSError:
            pass


def _hyprctl(*args: str, timeout: float = _HYPR_TIMEOUT) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(
            ["hyprctl", *args],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError):
        return None


def _hyprctl_json(*args: str, timeout: float = _HYPR_TIMEOUT):
    raw = _hypr_socket_query("j/" + " ".join(args), timeout=timeout)
    if raw is not None:
        try:
            return json.loads(raw)
        except (ValueError, TypeError):
            pass
    r = _hyprctl("-j", *args, timeout=timeout)
    if r is None or r.returncode != 0:
        return None
    try:
        return json.loads(r.stdout)
    except (ValueError, TypeError):
        return None


def on_hyprland() -> bool:
    """True si estamos en Linux dentro de una sesión de Hyprland."""
    try:
        if os.name != "posix" or not sys.platform.startswith("linux"):
            return False
        return bool(os.environ.get("HYPRLAND_INSTANCE_SIGNATURE", "").strip())
    except Exception:
        return False


def cursor_pos() -> tuple[int, int] | None:
    """Posición global lógica (x, y) del cursor en Hyprland, o None si falla."""
    try:
        data = _hyprctl_json("cursorpos")
        if not isinstance(data, dict):
            return None
        return int(round(float(data["x"]))), int(round(float(data["y"])))
    except Exception:
        return None


def focused_monitor() -> str | None:
    """Nombre del monitor con foco (igual a QScreen.name()), o None si falla."""
    try:
        mons = _hyprctl_json("monitors")
        if not isinstance(mons, list):
            return None
        for m in mons:
            if isinstance(m, dict) and m.get("focused") and not m.get("disabled"):
                name = m.get("name")
                if name:
                    return str(name)
        return None
    except Exception:
        return None


def work_area(name: str) -> tuple[int, int, int, int] | None:
    """Área de trabajo lógica (x, y, ancho, alto) del monitor `name` sin las barras reservadas.

    Contempla escala y rotación (transform impar intercambia ancho y alto). None si falla.
    """
    try:
        mons = _hyprctl_json("monitors")
        if not isinstance(mons, list):
            return None
        mon = next(
            (m for m in mons if isinstance(m, dict) and m.get("name") == name and not m.get("disabled")),
            None,
        )
        if mon is None:
            return None
        scale = float(mon.get("scale") or 1.0)
        if scale <= 0:
            scale = 1.0
        w = float(mon["width"]) / scale
        h = float(mon["height"]) / scale
        if int(mon.get("transform", 0)) % 2 == 1:
            w, h = h, w
        res = mon.get("reserved") or [0, 0, 0, 0]
        if not isinstance(res, list) or len(res) < 4:
            res = [0, 0, 0, 0]
        left, top, right, bottom = (int(round(float(v))) for v in res[:4])
        x = int(round(float(mon["x"]))) + left
        y = int(round(float(mon["y"]))) + top
        ww = max(0, int(round(w)) - left - right)
        wh = max(0, int(round(h)) - top - bottom)
        return (x, y, ww, wh)
    except Exception:
        return None


# --------------------------------------------------- selección y portapapeles
def _pick_text_mime(types: list[str]) -> str | None:
    """Elige un tipo MIME de texto plano entre los ofrecidos, o None si no hay texto."""
    clean = [t.strip() for t in types if t.strip()]
    lowered = {t.lower(): t for t in clean}
    for pref in ("text/plain;charset=utf-8", "utf8_string", "text/plain"):
        if pref in lowered:
            return lowered[pref]
    for t in clean:
        if t.lower().startswith("text/plain;"):
            return t
    for pref in ("string", "text"):
        if pref in lowered:
            return lowered[pref]
    return None


def _wl_paste(primary: bool, timeout: float = _CLIP_TIMEOUT, raise_missing: bool = False) -> str | None:
    base = ["wl-paste"] + (["--primary"] if primary else [])
    try:
        r_types = subprocess.run(
            base + ["--list-types"],
            capture_output=True,
            timeout=timeout,
        )
    except FileNotFoundError:
        if raise_missing:
            raise RuntimeError("Falta wl-paste (instalá wl-clipboard).") from None
        log.warning("wl-paste no está instalado")
        return None
    except (subprocess.SubprocessError, OSError):
        return None
    if r_types.returncode != 0:
        return None
    mime = _pick_text_mime(r_types.stdout.decode("utf-8", errors="replace").splitlines())
    if not mime:
        return None
    try:
        r_data = subprocess.run(
            base + ["--no-newline", "--type", mime],
            capture_output=True,
            timeout=timeout,
        )
    except (subprocess.SubprocessError, OSError):
        return None
    if r_data.returncode != 0:
        return None
    return r_data.stdout.decode("utf-8", errors="replace")


def get_clipboard_text() -> str | None:
    """Texto del portapapeles de Wayland, o None si está vacío o no es texto."""
    return _wl_paste(primary=False, raise_missing=False)


def capture_selection(restore: bool = True, fallback: bool = True,
                      clipboard_only_apps: list[str] | tuple = ()) -> str:
    """Lee la selección primaria de Wayland; si está vacía y `fallback`, el portapapeles.

    No simula Ctrl+C ni modifica el portapapeles (`restore` y `clipboard_only_apps` se
    aceptan por compatibilidad con la firma de Windows).
    """
    del restore, clipboard_only_apps
    sel = _wl_paste(primary=True, raise_missing=True)
    if sel and sel.strip():
        return sel
    if fallback:
        return _wl_paste(primary=False, raise_missing=False) or ""
    return ""


# ------------------------------------------------------------ atajos globales
def _lua_quote(s: str) -> str:
    esc = (
        s.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
        .replace("\r", "\\r")
        .replace("\0", "\\0")
    )
    return f'"{esc}"'


def _socket2_path() -> Path | None:
    sig = os.environ.get("HYPRLAND_INSTANCE_SIGNATURE", "").strip()
    if not sig:
        return None
    return _runtime_dir() / "hypr" / sig / ".socket2.sock"


def _spec_from_bind(bind: dict) -> HyprlandHotkey | None:
    """Reconstruye el combo de un atajo tal como lo devuelve `hyprctl -j binds`."""
    if bind.get("submap") or bind.get("mouse"):
        return None
    key = str(bind.get("key") or "").strip()
    if not key:
        return None
    try:
        mask = int(bind.get("modmask", 0))
    except (TypeError, ValueError):
        return None
    mods = tuple(name for bit, name in _HYPR_MOD_BITS if mask & bit)
    return HyprlandHotkey(mods, key, mask)


def _is_our_bind(bind: dict) -> bool:
    desc = str(bind.get("description") or "")
    disp = str(bind.get("dispatcher") or "")
    arg = str(bind.get("arg") or "")
    return desc.startswith(_EVENT_PREFIX) or (disp == "event" and arg.startswith(_EVENT_PREFIX))


def _bind_matches(bind: dict, spec: HyprlandHotkey) -> bool:
    if bind.get("submap") or bind.get("mouse"):
        return False
    try:
        mask = int(bind.get("modmask", 0))
    except (TypeError, ValueError):
        return False
    return mask == spec.modmask and normalize_hyprland_key(str(bind.get("key", ""))) == spec.norm_key


def _find_conflict(binds: list[dict], spec: HyprlandHotkey) -> dict | None:
    for b in binds:
        if isinstance(b, dict) and _bind_matches(b, spec) and not _is_our_bind(b):
            return b
    return None


def _has_our_bind(binds: list[dict], spec: HyprlandHotkey) -> bool:
    return any(isinstance(b, dict) and _bind_matches(b, spec) and _is_our_bind(b) for b in binds)


def _ok_reply(r: subprocess.CompletedProcess[str] | None) -> bool:
    return r is not None and r.returncode == 0 and r.stdout.strip() == "ok"


def _hypr_bind(spec: HyprlandHotkey, tag: str, preferred_mode: str | None) -> tuple[bool, str | None, str]:
    lua = (
        f"hl.bind({_lua_quote(spec.lua_combo)}, "
        f"hl.dsp.event({_lua_quote(tag)}), "
        f"{{ description = {_lua_quote(tag)} }})"
    )
    conf = f"{spec.conf_mods}, {spec.key}, event, {tag}"

    order = ("conf", "lua") if preferred_mode == "conf" else ("lua", "conf")
    useful_err = ""
    fallback_err = ""
    for mode in order:
        r = _hyprctl("eval", lua) if mode == "lua" else _hyprctl("keyword", "bind", conf)
        if _ok_reply(r):
            return True, mode, ""
        if r is not None:
            msg = (r.stdout or r.stderr or "").strip()
            if msg:
                if "unknown request" not in msg.lower():
                    if not useful_err:
                        useful_err = msg
                elif not fallback_err:
                    fallback_err = msg
    return False, None, useful_err or fallback_err or "no pude hablar con hyprctl"


def _hypr_unbind(spec: HyprlandHotkey, mode: str | None) -> str | None:
    order = ("conf", "lua") if mode == "conf" else ("lua", "conf")
    for m in order:
        if m == "lua":
            r = _hyprctl("eval", f"hl.unbind({_lua_quote(spec.lua_combo)})")
        else:
            r = _hyprctl("keyword", "unbind", f"{spec.conf_mods}, {spec.key}")
        if _ok_reply(r):
            return m
    return None


def hotkey_available(text: str) -> bool | None:
    """¿Está libre este atajo en Hyprland? False = ya lo usa otro comando; None = inválido o sin hyprctl."""
    try:
        spec = to_hyprland(text)
    except HotkeyError:
        return None
    binds = _hyprctl_json("binds")
    if not isinstance(binds, list):
        return None
    return _find_conflict(binds, spec) is None


class HotkeyManager:
    """Registra atajos en Hyprland (Lua o .conf) y escucha `.socket2.sock` en un hilo propio.

    Misma interfaz que `win.HotkeyManager`: start, reload, stop; `on_trigger(nombre)` en otro hilo.
    """

    def __init__(self, on_trigger: Callable[[str], None],
                 on_error: Callable[[str], None] | None = None):
        self.on_trigger = on_trigger
        self.on_error = on_error or (lambda m: None)
        self._reg_lock = threading.Lock()
        self._sock_lock = threading.Lock()
        self._sock: socket.socket | None = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._ready = threading.Event()
        self._pending: dict[str, str] = {}
        self._registered: dict[str, tuple[str, HyprlandHotkey, str]] = {}
        self._mode: str | None = None

    def start(self, bindings: dict[str, str]) -> None:
        with self._reg_lock:
            self._pending = dict(bindings)
        self._stop.clear()
        self._ready.clear()
        self._thread = threading.Thread(target=self._run, name="altr-hotkeys", daemon=True)
        self._thread.start()
        self._ready.wait(5)

    def reload(self, bindings: dict[str, str]) -> None:
        with self._reg_lock:
            self._pending = dict(bindings)
            errors = self._register_all_locked(unbind_previous=True)
        for msg in errors:
            self.on_error(msg)

    def stop(self) -> None:
        self._stop.set()
        self._close_socket()
        if self._thread and self._thread is not threading.current_thread():
            self._thread.join(2)
        with self._reg_lock:
            self._unbind_all_locked()

    def _close_socket(self) -> None:
        with self._sock_lock:
            s, self._sock = self._sock, None
        if s is not None:
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                s.close()
            except OSError:
                pass

    def _connect_socket(self) -> socket.socket | None:
        path = _socket2_path()
        if path is None or not hasattr(socket, "AF_UNIX"):
            return None
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            s.settimeout(0.25)
            s.connect(str(path))
            with self._sock_lock:
                if self._stop.is_set():
                    s.close()
                    return None
                self._sock = s
            return s
        except OSError:
            s.close()
            return None

    def _unbind_all_locked(self) -> None:
        if not self._registered:
            return
        binds = _hyprctl_json("binds")
        current = binds if isinstance(binds, list) else None
        for _tag, (_name, spec, mode) in list(self._registered.items()):
            # Nunca quitar un atajo que dejó de ser nuestro (por ejemplo tras un reload del usuario)
            if current is not None and not _has_our_bind(current, spec):
                continue
            _hypr_unbind(spec, mode)
        self._registered.clear()

    def _cleanup_orphan_binds_locked(self, binds: list[dict]) -> bool:
        """Quita atajos nuestros que hayan quedado de una corrida anterior (p. ej. kill -9), sin tocar ajenos."""
        seen: set[tuple[int, str]] = set()
        removed = False
        for b in binds:
            if not isinstance(b, dict) or not _is_our_bind(b):
                continue
            spec = _spec_from_bind(b)
            if spec is None:
                continue
            key_id = (spec.modmask, spec.norm_key)
            if key_id in seen:
                continue
            seen.add(key_id)
            if _find_conflict(binds, spec) is not None:
                continue
            used = _hypr_unbind(spec, self._mode)
            if used:
                self._mode = used
            removed = True
        return removed

    def _register_all_locked(self, *, unbind_previous: bool) -> list[str]:
        if unbind_previous:
            self._unbind_all_locked()
        else:
            self._registered.clear()

        binds = _hyprctl_json("binds")
        if isinstance(binds, list) and self._cleanup_orphan_binds_locked(binds):
            binds = _hyprctl_json("binds")
        current = binds if isinstance(binds, list) else []
        errors: list[str] = []

        for name, text in self._pending.items():
            if not text or not text.strip():
                continue
            try:
                spec = to_hyprland(text)
            except HotkeyError as e:
                log.error("atajo %s inválido: %s", text, e)
                errors.append(f"El atajo {text} no es válido ({e}). Corregilo en el config.toml.")
                continue
            if _find_conflict(current, spec) is not None:
                msg = (
                    f"No pude registrar el atajo {text} (Hyprland ya lo usa para otro comando). "
                    'Cambiá el atajo en Configuración o config.toml (por ejemplo "ctrl+alt+l").'
                )
                log.error("conflicto de atajo en Hyprland: %s", text)
                errors.append(msg)
                continue
            tag = f"{_EVENT_PREFIX}{name}"
            ok, mode, err = _hypr_bind(spec, tag, self._mode)
            if ok and mode:
                self._mode = mode
                self._registered[tag] = (name, spec, mode)
            else:
                msg = f"No pude registrar el atajo {text} en Hyprland ({err})."
                log.error("bind en Hyprland falló (%s): %s", text, err)
                errors.append(msg)
        return errors

    def _reconcile_after_reconnect_locked(self) -> list[str]:
        binds = _hyprctl_json("binds")
        if not isinstance(binds, list):
            return []
        missing = any(
            not _has_our_bind(binds, spec)
            for _name, spec, _mode in self._registered.values()
        )
        if missing or (self._pending and not self._registered):
            return self._register_all_locked(unbind_previous=False)
        return []

    def _handle_event(self, line: str) -> None:
        if line.startswith("custom>>"):
            payload = line[len("custom>>"):].strip()
            with self._reg_lock:
                entry = self._registered.get(payload)
            if entry is not None:
                name = entry[0]
                threading.Thread(target=self.on_trigger, args=(name,), daemon=True).start()
        elif line == "configreloaded>>" or line.startswith("configreloaded>>"):
            log.info("Hyprland recargó la configuración; vuelvo a registrar atajos.")
            with self._reg_lock:
                errors = self._register_all_locked(unbind_previous=False)
            for msg in errors:
                self.on_error(msg)

    def _run(self) -> None:
        sock = self._connect_socket()
        try:
            with self._reg_lock:
                errors = self._register_all_locked(unbind_previous=True)
        finally:
            self._ready.set()
        for msg in errors:
            self.on_error(msg)

        backoff = 0.2
        had_disconnect = sock is None
        buf = b""

        while not self._stop.is_set():
            if sock is None:
                if self._stop.wait(backoff):
                    break
                backoff = min(backoff * 2, 2.0)
                sock = self._connect_socket()
                if sock is None:
                    continue
                backoff = 0.2
                buf = b""
                if had_disconnect:
                    with self._reg_lock:
                        rec_errors = self._reconcile_after_reconnect_locked()
                    for msg in rec_errors:
                        self.on_error(msg)
                    had_disconnect = False
            try:
                chunk = sock.recv(4096)
            except socket.timeout:
                continue
            except OSError:
                chunk = b""
            if not chunk:
                self._close_socket()
                sock = None
                had_disconnect = True
                continue
            buf += chunk
            while b"\n" in buf:
                raw, buf = buf.split(b"\n", 1)
                self._handle_event(raw.decode("utf-8", errors="replace").strip())

        self._close_socket()


# ----------------------------------------------------------- instancia única
_lock_file = None
_lock_path: Path | None = None


def _instance_lock_path() -> Path:
    return _runtime_dir() / "altr.lock"


def single_instance() -> bool:
    """True si somos la única instancia (flock exclusivo en XDG_RUNTIME_DIR)."""
    global _lock_file, _lock_path
    if fcntl is None:
        return True
    path = _instance_lock_path()
    if _lock_file is not None and _lock_path != path:
        _release_instance_lock()
    path.parent.mkdir(parents=True, exist_ok=True)
    f = open(path, "a+", encoding="utf-8")
    try:
        fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        return False
    try:
        f.seek(0)
        f.truncate()
        f.write(f"{os.getpid()}\n")
        f.flush()
    except OSError:
        pass
    _lock_file = f
    _lock_path = path
    return True


def instance_running() -> bool:
    """True si ya hay un AltR residente (sin quedarse con el lock)."""
    if fcntl is None:
        return False
    path = _instance_lock_path()
    if not path.exists():
        return False
    try:
        with open(path, "a+", encoding="utf-8") as f:
            try:
                fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                return True
            fcntl.flock(f.fileno(), fcntl.LOCK_UN)
            return False
    except OSError:
        return False


def _release_instance_lock() -> None:
    """Libera el lock de instancia del proceso actual (para tests)."""
    global _lock_file, _lock_path
    f, _lock_file, _lock_path = _lock_file, None, None
    if f is not None:
        try:
            if fcntl is not None:
                fcntl.flock(f.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        try:
            f.close()
        except OSError:
            pass


# ----------------------------------------------------------- sistema / extras
def open_path(path: Path) -> None:
    subprocess.Popen(
        ["xdg-open", str(path)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


def _desktop_quote(arg: str) -> str:
    if not arg or any(c in arg for c in ' \t\n"\'\\><~|&;$*?()#`'):
        esc = arg.replace("\\", "\\\\").replace('"', '\\"').replace("$", "\\$").replace("`", "\\`")
        return f'"{esc}"'
    return arg


def _is_executable_file(path: Path) -> bool:
    return path.is_file() and os.access(path, os.X_OK)


def _launch_command() -> str:
    if getattr(sys, "frozen", False):
        return _desktop_quote(sys.executable)
    exe = shutil.which("altr")
    if exe:
        return _desktop_quote(exe)
    data_home = Path(os.environ.get("XDG_DATA_HOME") or (Path.home() / ".local" / "share"))
    for cand in (Path.home() / ".local" / "bin" / "altr", data_home / "altr" / "venv" / "bin" / "altr"):
        if _is_executable_file(cand):
            return _desktop_quote(str(cand))
    return f"{_desktop_quote(sys.executable)} -m altr"


def _autostart_file() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "autostart" / "altr.desktop"


def autostart_enabled() -> bool:
    path = _autostart_file()
    if not path.is_file():
        return False
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return False
    for line in lines:
        s = line.strip().lower()
        if s in ("hidden=true", "x-gnome-autostart-enabled=false"):
            return False
    return True


def set_autostart(enabled: bool) -> None:
    path = _autostart_file()
    if enabled:
        path.parent.mkdir(parents=True, exist_ok=True)
        content = (
            "[Desktop Entry]\n"
            "Type=Application\n"
            "Name=AltR\n"
            "Comment=Lee en voz alta el texto seleccionado\n"
            f"Exec={_launch_command()}\n"
            "Icon=altr\n"
            "Terminal=false\n"
            "Categories=Utility;Accessibility;\n"
            "X-GNOME-Autostart-enabled=true\n"
        )
        path.write_text(content, encoding="utf-8")
    else:
        try:
            path.unlink()
        except FileNotFoundError:
            pass
