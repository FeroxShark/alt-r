"""Línea de comandos y arranque."""
from __future__ import annotations

import argparse
import logging
import logging.handlers
import os
import shutil
import signal
import socket
import sys
import tempfile
import threading
import wave
from pathlib import Path

from . import __version__
from .config import ConfigError, app_dir, default_config_path, ensure_config, load_config
from .providers import TTSError, list_edge_voices, make_provider
from .text import clean_text, split_chunks

log = logging.getLogger("altr")


def _setup_logging(verbose: bool) -> list[logging.Handler]:
    root = logging.getLogger("altr")
    root.setLevel(logging.DEBUG if verbose else logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    handlers: list[logging.Handler] = []
    try:
        app_dir().mkdir(parents=True, exist_ok=True)
        fh = logging.handlers.RotatingFileHandler(app_dir() / "altr.log", maxBytes=500_000,
                                                  backupCount=1, encoding="utf-8")
        fh.setFormatter(fmt)
        root.addHandler(fh)
        handlers.append(fh)
    except OSError:
        pass
    if sys.stderr is not None and sys.stderr.isatty():
        sh = logging.StreamHandler()
        sh.setFormatter(fmt)
        root.addHandler(sh)
        handlers.append(sh)
    return handlers


class _Out:
    """print() que funciona también en el .exe sin consola: ahí escribe un archivo y lo abre."""

    def __init__(self):
        self.lines: list[str] = []
        self.console = sys.stdout is not None

    def __call__(self, text: str = "") -> None:
        if self.console:
            print(text)
        else:
            self.lines.append(text)

    def finish(self) -> None:
        if self.console or not self.lines:
            return
        path = app_dir() / "salida.txt"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(self.lines) + "\n", encoding="utf-8")
        if os.name == "nt" and not os.environ.get("ALTR_NO_OPEN"):
            os.startfile(str(path))  # noqa: S606


def concat_audio(paths: list[Path], out: Path) -> None:
    """Une los trozos en un solo archivo (mp3: se concatenan los bytes; wav: con el módulo wave)."""
    if len(paths) == 1:
        shutil.copyfile(paths[0], out)
    elif out.suffix.lower() == ".wav" and all(p.suffix.lower() == ".wav" for p in paths):
        with wave.open(str(out), "wb") as w:
            for i, p in enumerate(paths):
                with wave.open(str(p), "rb") as r:
                    if i == 0:
                        w.setparams(r.getparams())
                    w.writeframes(r.readframes(r.getnframes()))
    else:
        with open(out, "wb") as f:
            for p in paths:
                f.write(p.read_bytes())


def cmd_say(cfg, text: str, out_file: str | None, out: _Out) -> int:
    from .player import default_backend
    from .reader import Reader
    import threading

    if out_file:
        clean = clean_text(text, strip_markdown=cfg.text.strip_markdown, read_urls=cfg.text.read_urls,
                           max_chars=cfg.text.max_chars, lexicon=cfg.lexicon)
        chunks = split_chunks(clean)
        if not chunks:
            out("No hay texto para leer.")
            return 1
        provider = make_provider(cfg)
        tmp = Path(tempfile.mkdtemp(prefix="altr-say-"))
        try:
            parts = [provider.synthesize(c, tmp, f"c{i:04d}") for i, c in enumerate(chunks)]
            dest = Path(out_file)
            if parts[0].suffix.lower() != dest.suffix.lower() and len(parts) > 1:
                out(f"Aviso: el motor genera {parts[0].suffix}; guardá con esa extensión.")
            concat_audio(parts, dest)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        out(f"Audio guardado en {out_file}")
        return 0

    done = threading.Event()
    errors: list[str] = []
    reader = Reader(cfg, default_backend(), on_error=errors.append,
                    on_state=lambda s: None if s else done.set())
    if not reader.speak(text):
        out("No hay texto para leer.")
        return 1
    done.wait()
    for e in errors:
        out(f"Error: {e}")
    return 1 if errors else 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="AltR", description="Lee en voz alta el texto seleccionado (atajo global).")
    p.add_argument("--version", action="store_true", help="muestra la versión")
    p.add_argument("--config", metavar="RUTA", help="usa este config.toml en vez del de siempre")
    p.add_argument("--config-path", action="store_true", help="muestra dónde está el config.toml")
    p.add_argument("--check", action="store_true", help="valida el config y sale (código 0 = bien)")
    p.add_argument("--say", metavar="TEXTO", help="lee este texto y sale (sin atajos ni bandeja)")
    p.add_argument("--out", metavar="ARCHIVO", help="con --say: guarda el audio en vez de reproducirlo")
    p.add_argument("--list-voices", nargs="?", const="", metavar="PREFIJO",
                   help="lista las voces de Edge (ej. es-AR)")
    p.add_argument("--install-autostart", action="store_true", help="arrancar al iniciar sesión")
    p.add_argument("--remove-autostart", action="store_true", help="no arrancar al iniciar sesión")
    p.add_argument("--no-tray", action="store_true", help="sin ícono de bandeja ni overlay")
    p.add_argument("--demo-overlay", action="store_true",
                   help="abre el overlay con una lectura de mentira, lo prueba y sale (0 = bien)")
    p.add_argument("--screenshot", metavar="PNG",
                   help="con --demo-overlay o --settings: guarda una captura de la ventana y sale")
    p.add_argument("--settings", nargs="?", const="", metavar="SECCION",
                   help="abre la ventana de configuración (secciones: atajos, voz, api, overlay, general)")
    p.add_argument("-v", "--verbose", action="store_true", help="registro detallado")
    return p


def main(argv: list[str] | None = None) -> int:
    if sys.stderr is None:  # .exe sin consola: argparse escribiría en el vacío
        sys.stderr = open(os.devnull, "w")
    args = build_parser().parse_args(argv)
    handlers = _setup_logging(args.verbose)
    out = _Out()
    try:
        return _run(args, out)
    finally:
        out.finish()
        # En Windows un archivo abierto no se puede borrar ni mover: soltar altr.log al salir.
        for h in handlers:
            logging.getLogger("altr").removeHandler(h)
            h.close()


def _run(args, out: _Out) -> int:
    config_path = Path(args.config) if args.config else default_config_path()
    if args.version:
        out(f"AltR {__version__}")
        return 0
    if args.config_path:
        out(str(config_path))
        return 0
    if args.list_voices is not None:
        try:
            for line in list_edge_voices(args.list_voices):
                out(line)
        except Exception as e:
            out(f"No pude obtener las voces (¿hay internet?): {e}")
            return 1
        return 0
    if args.install_autostart or args.remove_autostart:
        if os.name == "nt":
            from . import win
            win.set_autostart(args.install_autostart)
            out("AltR arrancará con Windows." if args.install_autostart else "AltR ya no arranca con Windows.")
            return 0
        if sys.platform.startswith("linux"):
            from . import linux
            linux.set_autostart(args.install_autostart)
            out("AltR arrancará al iniciar sesión." if args.install_autostart
                else "AltR ya no arranca al iniciar sesión.")
            return 0
        out("El inicio automático sólo está soportado en Windows y Linux.")
        return 1

    if args.settings is not None:
        return _run_settings(args, config_path, out)

    ensure_config(config_path)
    try:
        cfg = load_config(config_path)
    except ConfigError as e:
        out(f"Config inválido: {e}")
        log.error("config inválido: %s", e)
        return 2
    for w in cfg.warnings:
        out(f"Aviso: {w}")
    if args.check:
        out(f"Config OK ({config_path})")
        out(f"  atajo: {cfg.general.hotkey}   cortar: {cfg.general.stop_hotkey or '(ninguno)'}")
        o = cfg.overlay
        out("  overlay: " + (f"{o.position}, monitor {o.monitor}" if o.enabled else "apagado"))
        out(f"  motor: {cfg.tts.provider}   velocidad: {cfg.tts.speed:g}   volumen: {cfg.tts.volume}")
        return 0
    if args.say is not None:
        try:
            return cmd_say(cfg, args.say, args.out, out)
        except TTSError as e:
            out(f"Error: {e}")
            return 1

    if args.demo_overlay:
        from .demo import run_demo
        return run_demo(cfg, screenshot=args.screenshot, say=out)

    if os.name == "nt":
        from . import win as platform
    elif sys.platform.startswith("linux"):
        from . import linux as platform
        if not platform.on_hyprland():
            out("AltR en Linux por ahora sólo funciona en Hyprland. "
                "Acá podés probar con --say, --check, --list-voices y --demo-overlay.")
            return 1
    else:
        out("AltR (atajos y bandeja) sólo funciona en Windows y en Linux con Hyprland. "
            "Acá podés probar con --say, --check, --list-voices y --demo-overlay.")
        return 1

    from .app import App

    tray_factory = None
    if not args.no_tray:
        from .ui import UiHost
        tray_factory = UiHost
    app = App(config_path, platform, tray_factory=tray_factory)
    return _run_resident(app)


def _run_resident(app) -> int:
    if os.name == "nt" or threading.current_thread() is not threading.main_thread():
        return app.run()
    prev: dict[int, object] = {}
    sig_pair: tuple[socket.socket, socket.socket] | None = None
    prev_wfd: int | None = None
    try:
        sig_r, sig_w = socket.socketpair()
        sig_r.setblocking(False)
        sig_w.setblocking(False)
        prev_wfd = signal.set_wakeup_fd(sig_w.fileno(), warn_on_full_buffer=False)
        sig_pair = (sig_r, sig_w)
        app._signal_wakeup_fd = sig_r.fileno()
    except (OSError, ValueError, AttributeError):
        if sig_pair is not None:
            for s in sig_pair:
                s.close()
            sig_pair = None

    def _on_signal(_s, _f) -> None:
        if getattr(app, "_signal_handled_by_qt", False):
            return
        app.quit()

    for sig in (signal.SIGINT, getattr(signal, "SIGTERM", None)):
        if sig is None:
            continue
        try:
            prev[sig] = signal.getsignal(sig)
            signal.signal(sig, _on_signal)
        except (OSError, ValueError):
            pass
    try:
        return app.run()
    finally:
        app._signal_wakeup_fd = None
        if prev_wfd is not None:
            try:
                signal.set_wakeup_fd(prev_wfd)
            except (OSError, ValueError):
                pass
        if sig_pair is not None:
            for s in sig_pair:
                try:
                    s.close()
                except OSError:
                    pass
        for sig, handler in prev.items():
            try:
                signal.signal(sig, handler)
            except (OSError, ValueError):
                pass


def _run_settings(args, config_path: Path, out: _Out) -> int:
    from . import settings

    platform = None
    if os.name == "nt":
        from . import win
        platform = win
    elif sys.platform.startswith("linux"):
        from . import linux
        platform = linux
    if platform is not None:
        # con un AltR residente la ventana se abre en SU proceso (guarda y recarga ahí mismo)
        if args.screenshot is None and platform.instance_running():
            ensure_config(config_path)
            settings.request_open(args.settings or None)
            return 0
    return settings.run_settings(config_path, screenshot=args.screenshot,
                                 section=args.settings or None, say=out, platform=platform)
