"""Interfaz de AltR con Qt (PySide6): ícono de bandeja y overlay de reproducción.

Todo corre en UN QApplication, en el hilo principal. Los atajos globales viven en su propio hilo
(HotkeyManager) y la lectura en los suyos: lo que viene de otro hilo entra por `_Dispatcher`
(una señal de Qt, que encola la llamada en el hilo de la interfaz).

El overlay (`OverlayController`) usa `QQuickView` con `qml/Overlay.qml` en Windows (y como respaldo
en Linux sin layer-shell) o `qml/OverlayLayer.qml` (`org.kde.layershell`) en Linux con Hyprland:
sin marco, siempre arriba, sin tomar el foco, transparente a los clics salvo la cápsula (máscara).
Cada 100 ms pide `reader.snapshot()` y le pasa a QML sólo lo que cambió.
"""
from __future__ import annotations

import logging
import os
import shutil
import subprocess
import threading
import time
import weakref
from pathlib import Path
from typing import Callable

from PySide6.QtCore import QObject, QPointF, QRectF, QSocketNotifier, Qt, QTimer, QUrl, Signal, Slot
from PySide6.QtGui import (QColor, QCursor, QGuiApplication, QIcon, QPainter, QPen, QPixmap,
                           QPolygonF, QRegion, QSurfaceFormat)
from PySide6.QtQml import QQmlApplicationEngine
from PySide6.QtQuick import QQuickView, QQuickWindow, QSGRendererInterface
from PySide6.QtWidgets import QApplication, QMenu, QSystemTrayIcon

from . import __version__, placement, updates
from .config import app_dir

log = logging.getLogger("altr")

QML_DIR = Path(__file__).resolve().parent / "qml"
HUECO = placement.HUECO   # aire entre el borde del área de trabajo y la cápsula (igual que Linux)
ERROR_SECS = 8.0    # cuánto se queda el error en pantalla si nadie lo cierra


def _linux_module():
    """Import tardío de altr.linux (en Windows o si todavía no existe devuelve None)."""
    if os.name == "nt":
        return None
    try:
        from . import linux
    except Exception:
        return None
    return linux


def _notify_send(title: str, message: str, timeout_ms: int = 6000) -> bool:
    """Respaldo en Linux cuando no hay bandeja del sistema (no bloquea ni deja zombis)."""
    exe = shutil.which("notify-send")
    if not exe:
        return False
    try:
        proc = subprocess.Popen(
            [exe, "-a", "AltR", "-i", "altr", "-t", str(int(timeout_ms)), "--", title, message],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError:
        log.debug("no pude ejecutar notify-send", exc_info=True)
        return False

    def _reap() -> None:
        try:
            proc.wait()
        except Exception:
            pass

    threading.Thread(target=_reap, name="altr-notify-reap", daemon=True).start()
    return True


_qapp: QApplication | None = None   # referencia: si Python lo suelta, Qt destruye el QApplication


def ensure_qapp() -> QApplication:
    """El QApplication del proceso (lo crea la primera vez). Render por software: el overlay es
    chico, así no se depende de la placa de video ni de sus drivers."""
    global _qapp
    app = QApplication.instance()
    if app is None:
        QQuickWindow.setGraphicsApi(QSGRendererInterface.GraphicsApi.Software)
        app = QApplication(["AltR"])
        app.setApplicationName("AltR")
        app.setQuitOnLastWindowClosed(False)
    _qapp = app
    return app


class _Dispatcher(QObject):
    """Ejecuta una función en el hilo de la interfaz, llamada desde cualquier hilo (siempre
    encolada, también si ya se está en ese hilo: así `quit` antes de `exec` no se pierde)."""
    call = Signal(object)

    def __init__(self):
        super().__init__()
        self.call.connect(self._run, Qt.ConnectionType.QueuedConnection)

    @Slot(object)
    def _run(self, fn) -> None:
        try:
            fn()
        except Exception:
            log.exception("falló una llamada a la interfaz")

    def post(self, fn: Callable[[], None]) -> None:
        self.call.emit(fn)


class _Bridge(QObject):
    """Lo que QML puede pedirle a Python (contexto `bridge`).

    Al controlador lo guarda con una referencia débil: con una fuerte, controlador y puente forman
    un ciclo que sólo libera el recolector de Python, que puede correr en medio de un slot llamado
    desde QML (o en otro hilo) y destruir la ventana con su propio QML todavía ejecutándose."""

    def __init__(self, ctl: "OverlayController"):
        super().__init__()
        self._ctl = weakref.ref(ctl)

    @Slot()
    def stop(self) -> None:
        if ctl := self._ctl():
            ctl.close_clicked()

    @Slot()
    def togglePause(self) -> None:
        if ctl := self._ctl():
            ctl.reader.toggle_pause()

    @Slot(float)
    def seek(self, t: float) -> None:
        if ctl := self._ctl():
            ctl.reader.seek(t)

    @Slot()
    def dragStart(self) -> None:
        if ctl := self._ctl():
            ctl.drag_start()

    @Slot()
    def dragMove(self) -> None:
        if ctl := self._ctl():
            ctl.drag_move()

    @Slot()
    def dragEnd(self) -> None:
        if ctl := self._ctl():
            ctl.drag_end()

    @Slot()
    def resetPos(self) -> None:
        if ctl := self._ctl():
            ctl.reset_pos()

    @Slot(int, int, int, int)
    def setMask(self, x: int, y: int, w: int, h: int) -> None:
        if ctl := self._ctl():
            ctl.set_mask(x, y, w, h)


class OverlayController:
    """La ventana del overlay y su puente con el lector."""

    def __init__(self, reader, overlay_cfg, pos_path: Path | None = None, *, linux_mod=None):
        self.reader = reader
        self.cfg = overlay_cfg
        self._linux_override = linux_mod
        # posición guardada por monitor (arrastre); doble clic en la manija la borra
        self.pins = placement.PosStore(pos_path or (app_dir() / "pos.json"))
        self._drag: placement.Drag | None = None
        self._drag_work: placement.Rect | None = None
        self._drag_last_t: float = 0.0
        self._drag_pending: bool = False
        self._drag_frame_s: float = 1.0 / 60.0
        self._drag_timer = QTimer()
        self._drag_timer.setSingleShot(True)
        self._drag_timer.timeout.connect(self._flush_drag_move)
        self._cursor: Callable[[], tuple[int, int] | None] | None = None   # inyectable en pruebas
        self.view: QQuickWindow | None = None
        self._engine: QQmlApplicationEngine | None = None
        self._layer = False
        self._pos = (0, 0)
        self._cur_screen = None
        self._last_mask: QRegion | None = None
        self.root = None
        self.error = ""             # por qué no se pudo crear (QML roto, etc.)
        self.shown_count = 0        # cuántas veces apareció
        self._sent: dict = {}
        self._sid: str | None = None
        self._dismissed: str | None = None   # lectura con error que el usuario cerró
        self._err_since: float | None = None
        self._styled = False
        self._closed = False
        self.bridge = _Bridge(self)
        self.timer = QTimer()
        self.timer.setInterval(100)
        self.timer.timeout.connect(self._tick)
        self.apply_config(overlay_cfg)

    # ---------------------------------------------------------------- plataforma
    def _linux(self):
        return self._linux_override if self._linux_override is not None else _linux_module()

    def _call_linux(self, name: str, *args):
        mod = self._linux()
        fn = getattr(mod, name, None) if mod is not None else None
        if not callable(fn):
            return None
        try:
            return fn(*args)
        except Exception:
            log.debug("falló altr.linux.%s", name, exc_info=True)
            return None

    def _on_hyprland(self) -> bool:
        return bool(self._call_linux("on_hyprland"))

    def _wants_layer_shell(self) -> bool:
        return self._on_hyprland() and QGuiApplication.platformName().startswith("wayland")

    @property
    def using_layer_shell(self) -> bool:
        return self._layer

    # ---------------------------------------------------------------- creación
    @property
    def created(self) -> bool:
        return self.root is not None

    def _create_layer(self) -> bool:
        engine = QQmlApplicationEngine()
        errs: list[str] = []
        engine.warnings.connect(lambda ws: errs.extend(w.toString() for w in ws))
        engine.rootContext().setContextProperty("bridge", self.bridge)
        engine.load(QUrl.fromLocalFile(str(QML_DIR / "OverlayLayer.qml")))
        objs = engine.rootObjects()
        win = objs[0] if objs else None
        root = win.findChild(QObject, "overlay") if win is not None else None
        if win is None or root is None:
            msg = "; ".join(errs) or "no cargó OverlayLayer.qml"
            log.warning("layer-shell no disponible (%s); uso QQuickView", msg)
            if win is not None:
                win.deleteLater()
            engine.deleteLater()
            return False
        self.bridge.setParent(engine)   # QML lo usa hasta el final: que muera después que el QML
        self._engine, self.view, self.root, self._layer = engine, win, root, True
        return True

    def _create_view(self) -> None:
        view = QQuickView()
        view.setFlags(Qt.WindowType.Tool | Qt.WindowType.FramelessWindowHint
                      | Qt.WindowType.WindowStaysOnTopHint | Qt.WindowType.WindowDoesNotAcceptFocus)
        fmt = QSurfaceFormat()
        fmt.setAlphaBufferSize(8)
        view.setFormat(fmt)
        view.setColor(QColor(0, 0, 0, 0))
        view.setResizeMode(QQuickView.ResizeMode.SizeViewToRootObject)
        view.setTitle("AltR overlay")
        view.rootContext().setContextProperty("bridge", self.bridge)
        view.setSource(QUrl.fromLocalFile(str(QML_DIR / "Overlay.qml")))
        if view.status() != QQuickView.Status.Ready or view.rootObject() is None:
            self.error = "; ".join(e.toString() for e in view.errors()) or "no cargó Overlay.qml"
            log.error("el overlay no cargó: %s", self.error)
            view.deleteLater()
            return
        self.bridge.setParent(view)   # QML lo usa hasta el final: que muera después que el QML de la ventana
        self.view, self.root, self._layer = view, view.rootObject(), False

    def _create(self) -> None:
        if self._wants_layer_shell() and self._create_layer():
            return
        self._create_view()

    def close(self) -> None:
        """Desarma la ventana en orden: primero el QML (animaciones y bindings que llaman a `bridge`),
        después la ventana. Se puede llamar más de una vez; un overlay cerrado no vuelve a abrirse."""
        self._closed = True
        self.timer.stop()
        self._drag_timer.stop()
        self._drag = None
        self._drag_work = None
        self._drag_pending = False
        view, engine = self.view, self._engine
        self.view = self.root = self._engine = None
        self._layer = False
        if view is not None:
            view.hide()
            if engine is None:
                view.setSource(QUrl())
            else:
                view.close()
                view.deleteLater()
        if engine is not None:
            engine.clearComponentCache()
            engine.deleteLater()

    # ------------------------------------------------------------------ config
    def apply_config(self, overlay_cfg) -> None:
        if self._closed:
            return
        # cambiar `position` en la configuración manda sobre lo que se arrastró antes
        if getattr(self, "_position", overlay_cfg.position) != overlay_cfg.position:
            self.pins.clear_all()
        self._position = overlay_cfg.position
        self.cfg = overlay_cfg
        if not overlay_cfg.enabled:
            self.timer.stop()
            self._hide()
            return
        if self.view is None and not self.error:
            self._create()
        if self.root is None:
            return
        self.root.setProperty("kfont", int(overlay_cfg.font_size))
        self.root.setProperty("bgAlpha", float(overlay_cfg.opacity))
        if self.view.isVisible():
            self._place()
        self.timer.start()

    # ---------------------------------------------------------------- ventana
    def _screen(self):
        mon = self.cfg.monitor
        screens = QGuiApplication.screens()
        if mon == "primary":
            return QGuiApplication.primaryScreen()
        if mon.isdigit() and 1 <= int(mon) <= len(screens):
            return screens[int(mon) - 1]
        if self._on_hyprland():
            focused = self._call_linux("focused_monitor")
            if focused:
                for s in screens:
                    if s.name() == focused:
                        return s
        return QGuiApplication.screenAt(QCursor.pos()) or QGuiApplication.primaryScreen()

    def _current_screen(self):
        return self._cur_screen or (self.view.screen() if self.view is not None else None) or QGuiApplication.primaryScreen()

    @staticmethod
    def _rect(r) -> placement.Rect:
        return placement.Rect(r.x(), r.y(), r.width(), r.height())

    def _work(self, scr=None) -> placement.Rect:
        """Área de trabajo del monitor: en Windows es SPI_GETWORKAREA (`availableGeometry`);
        en Hyprland sale de `altr.linux.work_area(name)` (sin lo reservado por barras)."""
        scr = scr or self._current_screen()
        if self._on_hyprland():
            wa = self._call_linux("work_area", scr.name())
            if wa is not None and len(wa) == 4:
                return placement.Rect(int(wa[0]), int(wa[1]), int(wa[2]), int(wa[3]))
        return self._rect(scr.availableGeometry())

    def _get_cursor(self) -> tuple[int, int] | None:
        if self._cursor is not None:
            return self._cursor()
        if self._on_hyprland():
            pos = self._call_linux("cursor_pos")
            return (int(pos[0]), int(pos[1])) if pos is not None else None
        p = QCursor.pos()
        return (p.x(), p.y())

    def _win_pos(self) -> tuple[int, int]:
        return self._pos if self._layer else (self.view.x(), self.view.y())

    def _move_to(self, x: int, y: int, work: placement.Rect) -> None:
        self._pos = (x, y)
        if self._layer:
            ml, mt = placement.margins_from_window(x, y, work)
            self.view.setProperty("marginLeft", ml)
            self.view.setProperty("marginTop", mt)
            if self.view.isVisible():
                self.view.update()
        else:
            self.view.setPosition(x, y)

    def _win_h_clamp(self, h: int) -> int:
        """Alto que cuenta para meter la ventana en el área de trabajo al arrastrar: la cápsula más
        grande + el aire de arriba y de abajo (no el alto de la ventana entero, que trae de sobra el
        lugar de la etiqueta del seek)."""
        return min(h, int(self.root.property("pillMaxH")) + 2 * HUECO)

    def _place(self) -> None:
        scr = self._screen()
        full, work = self._rect(scr.geometry()), self._work(scr)
        self.root.setProperty("cardW", max(360, min(704, round(full.w * 0.6))))
        w, h = int(self.root.property("width")), int(self.root.property("height"))
        prev_scr = self._cur_screen
        self._cur_screen = scr
        self.view.setScreen(scr)
        self.view.resize(w, h)
        pin = self.pins.get(scr.name())
        if pin:
            x, y = placement.window_from_pin(pin, w, self._win_h_clamp(h), full, work)
        else:
            x, y = placement.anchor_xy(self.cfg.position, work, w, h)
        if self._layer:
            self.view.setProperty("targetScreen", scr)
            if self.view.isVisible() and prev_scr is not None and prev_scr.name() != scr.name():
                # en layer-shell la salida se fija al mapear la superficie
                self.view.hide()
                self._move_to(x, y, work)
                self._layout(at_top=bool(pin) or self.cfg.position.startswith("top"), y=y, work=work)
                self.view.show()
                if self._last_mask is not None:
                    self.view.setMask(self._last_mask)
                    self.view.update()
                return
        self._move_to(x, y, work)
        self._layout(at_top=bool(pin) or self.cfg.position.startswith("top"), y=y, work=work)

    def _layout(self, at_top: bool, y: int, work: placement.Rect) -> None:
        """La cápsula cuelga de arriba de la ventana (arriba o con posición guardada: crece hacia abajo)
        o se apoya abajo; la etiqueta del seek va debajo si arriba caería fuera del área de trabajo."""
        self.root.setProperty("atTop", at_top)
        self.root.setProperty("tipBelow", at_top and y + HUECO - 34 < work.y)

    # ---------------------------------------------------------------- arrastre
    def drag_start(self) -> None:
        if self.view is None or not self.view.isVisible():
            return
        cur = self._get_cursor()
        if cur is None:
            return
        self._drag_timer.stop()
        self._drag_pending = False
        self._drag_last_t = 0.0
        scr = self._current_screen()
        hz = float(scr.refreshRate()) if scr is not None else 60.0
        self._drag_frame_s = 1.0 / max(30.0, min(240.0, hz if hz > 1.0 else 60.0))
        work = self._work(scr)
        self._drag_work = work
        x, y = self._win_pos()
        self._drag = placement.Drag(cur, (x, y))
        if not self.root.property("atTop"):
            # abajo: la cápsula pasa a colgar de arriba SIN moverse de donde está en pantalla
            y = y + round(float(self.root.property("pillY"))) - HUECO
            self.root.setProperty("atTop", True)
            self._move_to(x, y, work)
            self._drag = placement.Drag(cur, (x, y))

    def _apply_drag_move(self) -> bool:
        d = self._drag
        if d is None or self.view is None:
            return False
        cur = self._get_cursor()
        if cur is None:
            return False
        work = self._drag_work or self._work()
        w, h = self.view.width(), self.view.height()
        x, y = d.move(cur, w, self._win_h_clamp(h), work)
        self._move_to(x, y, work)
        self._layout(True, y, work)
        return True

    def _flush_drag_move(self) -> None:
        if self._drag is None or not self._drag_pending:
            return
        self._drag_pending = False
        if self._apply_drag_move():
            self._drag_last_t = time.monotonic()

    def drag_move(self) -> None:
        if self._drag is None:
            return
        if not self._on_hyprland() or self._cursor is not None:
            self._apply_drag_move()
            return
        now = time.monotonic()
        elapsed = now - self._drag_last_t
        if elapsed >= self._drag_frame_s:
            self._drag_pending = False
            self._drag_timer.stop()
            if self._apply_drag_move():
                self._drag_last_t = now
        else:
            self._drag_pending = True
            if not self._drag_timer.isActive():
                rem_ms = max(1, int(round((self._drag_frame_s - elapsed) * 1000)))
                self._drag_timer.start(rem_ms)

    def drag_end(self) -> None:
        self._drag_timer.stop()
        if self._drag_pending and self._drag is not None:
            self._drag_pending = False
            self._apply_drag_move()
        d, self._drag, self._drag_work = self._drag, None, None
        if d is None or not d.moved:
            return
        scr = self._current_screen()
        x, y = self._win_pos()
        pin = placement.pin_from_window(x, y, self.view.width(), self._rect(scr.geometry()))
        self.pins.set(scr.name(), pin)

    def reset_pos(self) -> None:
        """Doble clic en la manija: se olvida la posición de este monitor y vuelve el lugar por defecto."""
        self._drag_timer.stop()
        self._drag = None
        self._drag_work = None
        self._drag_pending = False
        if self.view is not None:
            self.pins.clear(self._current_screen().name())
            self._place()

    def _show(self) -> None:
        self._place()
        self.view.show()
        if self._layer and self._last_mask is not None:
            self.view.setMask(self._last_mask)
            self.view.update()
        if not self._styled and os.name == "nt":
            from . import win
            try:
                win.apply_overlay_style(int(self.view.winId()))
            except Exception:
                log.debug("no pude reforzar el estilo de la ventana", exc_info=True)
            self._styled = True
        self.shown_count += 1

    def _hide(self) -> None:
        if self.view is not None and self.view.isVisible():
            self.view.hide()

    def set_mask(self, x: int, y: int, w: int, h: int) -> None:
        if self.view is not None and w > 0 and h > 0:
            region = QRegion(x, y, w, h)
            self._last_mask = region
            self.view.setMask(region)
            if self._layer and self.view.isVisible():
                self.view.update()

    # ------------------------------------------------------------------ lectura
    def close_clicked(self) -> None:
        """La X del overlay: corta la lectura (y si había un error, lo descarta)."""
        if self._sid:
            self._dismissed = self._sid
        self.reader.stop()

    def _push(self, key: str, value) -> None:
        if self._sent.get(key) != value:
            self.root.setProperty(key, value)
            self._sent[key] = value

    def _tick(self) -> None:
        if self.root is None:
            return
        snap = self.reader.snapshot()
        if snap is not None:
            if snap["id"] != self._sid:
                self._sid, self._sent, self._err_since = snap["id"], {}, None
            phase = snap["phase"]
            if phase == "error":
                self._err_since = self._err_since or time.monotonic()
                if self._sid == self._dismissed or time.monotonic() - self._err_since > ERROR_SECS:
                    phase = "done"
            # el id va primero: QML limpia lo de la lectura anterior al cambiarlo
            self._push("sid", snap["id"])
            self._push("phase", phase)
            self._push("texts", snap["texts"])
            self._push("durs", [-1 if d is None else d for d in snap["durs"]])
            self._push("marks", snap["marks"])
            self._push("complete", snap["complete"])
            self._push("peaks", snap["peaks"])
            self._push("errText", snap["error"])
            self._push("pos", snap["pos"])
        active = bool(self.root.property("uiActive"))
        if active and not self.view.isVisible():
            self._show()
        elif not active and self.view.isVisible():
            self.view.hide()

    # ----------------------------------------------------- para pruebas / demo
    def state(self) -> dict:
        """Lo que QML tiene ahora (para la demo y los tests)."""
        r = self.root
        names = ("phase", "uiActive", "lecWords", "curWord", "visPos", "globalPos", "totalDur", "complete", "paused",
                 "appear", "curBar", "width", "height", "atTop", "tipBelow", "dragging")
        return {n: r.property(n) for n in names} if r is not None else {}

    def grab(self):
        """Foto de la ventana como QImage (render por software, anda aunque esté oculta)."""
        return self.view.grabWindow() if self.view is not None else None


# ---------------------------------------------------------------------- bandeja
def make_icon(speaking: bool = False) -> QIcon:
    """Parlante dibujado a mano (sin archivos de imagen); verde mientras lee."""
    pm = QPixmap(64, 64)
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(QColor(22, 163, 74) if speaking else QColor(31, 41, 55))
    p.drawRoundedRect(QRectF(2, 2, 60, 60), 14, 14)
    white = QColor(255, 255, 255)
    p.setBrush(white)
    p.drawPolygon(QPolygonF([QPointF(14, 25), QPointF(24, 25), QPointF(34, 16),
                             QPointF(34, 48), QPointF(24, 39), QPointF(14, 39)]))
    pen = QPen(white, 3)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    p.setPen(pen)
    p.setBrush(Qt.BrushStyle.NoBrush)
    p.drawArc(QRectF(30, 22, 16, 20), -60 * 16, 120 * 16)
    p.drawArc(QRectF(30, 14, 26, 36), -60 * 16, 120 * 16)
    p.end()
    return QIcon(pm)


class UiHost:
    """Bandeja + overlay + bucle de Qt. Cumple el protocolo que usa App: run / stop / notify /
    set_speaking / apply_config."""

    def __init__(self, app):
        self.app = app
        self.qapp = ensure_qapp()
        self.dispatch = _Dispatcher()
        self.icons = {False: make_icon(False), True: make_icon(True)}
        self.overlay = OverlayController(app.reader, app.cfg.overlay)
        if self.overlay.error and app.cfg.overlay.enabled:
            log.warning("sigo sin overlay: %s", self.overlay.error)
        self.tray = QSystemTrayIcon(self.icons[False])
        self.tray.setToolTip("AltR")
        self.menu = self._build_menu()
        self.tray.setContextMenu(self.menu)
        self.tray.activated.connect(self._activated)
        self.tray.show()
        self.settings = None
        self.req_timer = QTimer()    # `AltR --settings` con este AltR corriendo deja un pedido en un archivo
        self.req_timer.setInterval(1000)
        self.req_timer.timeout.connect(self._poll_settings_request)
        self.req_timer.start()
        self._update_toast = False   # el globo que está en pantalla es el de "hay versión nueva"
        self.tray.messageClicked.connect(self._message_clicked)
        self._sig_notifier: QSocketNotifier | None = None
        if os.name != "nt":
            wfd = getattr(app, "_signal_wakeup_fd", None)
            if isinstance(wfd, int) and wfd >= 0:
                self._sig_notifier = QSocketNotifier(wfd, QSocketNotifier.Type.Read, self.qapp)
                self._sig_notifier.activated.connect(self._on_signal_wakeup)
                app._signal_handled_by_qt = True
        QTimer.singleShot(20000, self.check_updates_quietly)

    def _on_signal_wakeup(self) -> None:
        wfd = getattr(self.app, "_signal_wakeup_fd", None)
        if isinstance(wfd, int) and wfd >= 0:
            try:
                os.read(wfd, 64)
            except OSError:
                pass
        self.app.quit()

    # --- actualizaciones: chequeo silencioso una vez por día ---
    def check_updates_quietly(self) -> None:
        if not self.app.cfg.general.check_updates or not updates.due():
            return

        def work():
            try:
                info = updates.check_latest()
            except Exception as e:
                log.info("chequeo de actualizaciones: %s", e)
                updates.record_check(None)
                return
            updates.record_check(info["version"])
            if info["newer"]:
                log.info("hay una versión nueva: %s (instalada %s)", info["version"], __version__)
                self.dispatch.post(lambda: self._notify_update(info["version"]))

        threading.Thread(target=work, name="altr-update-check", daemon=True).start()

    def _notify_update(self, version: str) -> None:
        self._update_toast = True
        if os.name == "nt" or QSystemTrayIcon.isSystemTrayAvailable():
            self.tray.showMessage(
                "AltR", f"Hay una versión nueva ({version}). Tocá acá para actualizar desde Configuración.",
                QSystemTrayIcon.MessageIcon.Information, 8000)
        else:
            self._update_toast = False
            _notify_send("AltR", f"Hay una versión nueva ({version}). Actualizá desde Configuración.", 8000)

    def _message_clicked(self) -> None:
        if self._update_toast:
            self._update_toast = False
            self._open_settings("general")

    def open_settings(self, section: str | None = None) -> None:
        """Abre (o trae al frente) la ventana de Configuración. Cualquier hilo."""
        self.dispatch.post(lambda: self._open_settings(section))

    def _open_settings(self, section: str | None) -> None:
        from .settings import SettingsWindow

        if self.settings is None:
            self.settings = SettingsWindow(
                self.app.config_path, platform=self.app.platform,
                on_saved=lambda: self.app.reload(quiet=True), stop_reading=self.app.reader.stop,
                on_capture=self.app.suspend_hotkeys)
        if not self.settings.created:
            self.notify("No pude abrir la ventana de configuración; abro el config.toml.")
            self.app.open_config()
            return
        self.settings.show(section)

    def _poll_settings_request(self) -> None:
        from .settings import take_request

        section = take_request()
        if section is not None:
            self._open_settings(section or None)

    def _build_menu(self) -> QMenu:
        app, menu = self.app, QMenu()

        def act(text: str, fn, checkable: bool = False):
            a = menu.addAction(text)
            if checkable:
                a.setCheckable(True)
            a.triggered.connect(lambda _checked=False: fn())
            return a

        act("Detener lectura", app.reader.stop)
        act("Leer el portapapeles", app.read_clipboard)
        menu.addSeparator()
        act("Configuración…", app.open_settings)
        act("Abrir config.toml", app.open_config)
        act("Recargar configuración", app.reload)
        act("Abrir registro (log)", app.open_log)
        get = getattr(app.platform, "autostart_enabled", None)
        put = getattr(app.platform, "set_autostart", None)
        if get and put:
            auto_label = "Iniciar con Windows" if os.name == "nt" else "Iniciar con la sesión"
            self._autostart = act(auto_label, self._toggle_autostart, checkable=True)
            self._autostart_io = (get, put)
            menu.aboutToShow.connect(lambda: self._autostart.setChecked(bool(get())))
        menu.addSeparator()
        act(f"AltR {__version__}", lambda: None).setEnabled(False)
        act("Salir", app.quit)
        return menu

    def _toggle_autostart(self) -> None:
        get, put = self._autostart_io
        try:
            put(not get())
        except Exception:
            log.exception("no pude cambiar el inicio automático")

    def _activated(self, reason) -> None:
        if reason == QSystemTrayIcon.ActivationReason.Trigger:
            self.app.reader.stop()

    # --- protocolo de App (se puede llamar desde cualquier hilo) ---
    def run(self) -> None:
        try:
            if not getattr(self.app, "_quit", None) or not self.app._quit.is_set():
                self.qapp.exec()
        finally:
            if self._sig_notifier is not None:
                self._sig_notifier.setEnabled(False)
                self._sig_notifier.deleteLater()
                self._sig_notifier = None
            if hasattr(self.app, "_signal_handled_by_qt"):
                self.app._signal_handled_by_qt = False
            self.tray.hide()
            self.overlay.close()
            if self.settings is not None:
                self.settings.close()
            self.req_timer.stop()

    def stop(self) -> None:
        self.dispatch.post(self.qapp.quit)

    def notify(self, message: str, title: str = "AltR") -> None:
        def show():
            self._update_toast = False
            if os.name == "nt" or QSystemTrayIcon.isSystemTrayAvailable():
                self.tray.showMessage(title, message, QSystemTrayIcon.MessageIcon.Information, 6000)
            else:
                _notify_send(title, message, 6000)
        self.dispatch.post(show)

    def set_speaking(self, speaking: bool) -> None:
        def apply():
            self.tray.setIcon(self.icons[speaking])
            self.tray.setToolTip("AltR - leyendo..." if speaking else "AltR")
        self.dispatch.post(apply)

    def apply_config(self, cfg) -> None:
        self.dispatch.post(lambda: self.overlay.apply_config(cfg.overlay))
