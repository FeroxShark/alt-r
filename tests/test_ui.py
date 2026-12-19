"""Overlay y bandeja con Qt. Corren con QT_QPA_PLATFORM=offscreen (se fuerza acá); si PySide6 no
está instalado se saltean."""
import gc
import os
import sys
import tempfile
import time
import types
import unittest
import weakref
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

try:
    from altr import ui
    from altr.demo import DEMO_TEXT, DemoProvider, run_demo
    HAVE_QT = True
except ImportError:  # sin PySide6
    HAVE_QT = False

from altr.config import parse_config
from altr.player import SimBackend
from altr.reader import Reader
from tests.test_reader import FakeBackend, FakeProvider


@unittest.skipUnless(HAVE_QT, "PySide6 no está instalado")
class OverlayTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.qapp = ui.ensure_qapp()

    def pump(self, cond, timeout=8.0):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            self.qapp.processEvents()
            if cond():
                return True
            time.sleep(0.01)
        self.qapp.processEvents()
        return cond()

    def make(self, overlay=None, provider=None, backend=None):
        cfg = parse_config({"overlay": overlay or {}})
        reader = Reader(cfg, backend or SimBackend(), provider=provider or DemoProvider(40))
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        ov = ui.OverlayController(reader, cfg.overlay, pos_path=Path(tmp.name) / "pos.json")
        self.addCleanup(self._close, reader, ov)
        return reader, ov

    @staticmethod
    def _close(reader, ov):
        reader.stop()
        ov.close()

    def test_qml_loads_without_errors(self):
        _, ov = self.make()
        self.assertEqual(ov.error, "")
        self.assertTrue(ov.created)
        self.assertFalse(ov.view.isVisible())  # sin lectura no se ve

    def test_shows_text_and_hides_when_done(self):
        reader, ov = self.make()
        reader.speak(DEMO_TEXT)
        self.assertTrue(self.pump(lambda: ov.state().get("phase") == "playing"))
        self.assertTrue(ov.view.isVisible())
        self.assertEqual(ov.state()["lecWords"], len(DEMO_TEXT.split()))
        self.assertTrue(self.pump(lambda: ov.state()["globalPos"] > 0.5))
        reader.stop()
        self.assertTrue(self.pump(lambda: not ov.state()["uiActive"] and not ov.view.isVisible()))

    def test_window_is_frameless_tool_and_translucent(self):
        _, ov = self.make()
        flags = ov.view.flags()
        for f in ("FramelessWindowHint", "WindowStaysOnTopHint", "WindowDoesNotAcceptFocus", "Tool"):
            flag = getattr(ui.Qt.WindowType, f)
            self.assertEqual(flags & flag, flag, f)
        self.assertEqual(ov.view.color().alpha(), 0)

    def test_placement_follows_config(self):
        for pos, atTop in (("bottom-center", False), ("top-right", True), ("bottom-left", False),
                           ("top-center", True)):
            reader, ov = self.make({"position": pos})
            reader.speak(DEMO_TEXT)
            self.assertTrue(self.pump(lambda: ov.view.isVisible()))
            self.assertEqual(ov.root.property("atTop"), atTop)
            geo = ov._screen().availableGeometry()   # área de trabajo: sin la barra de tareas
            v = ov.view
            if atTop:
                self.assertEqual(v.y(), geo.top())
            else:
                self.assertEqual(v.y() + v.height(), geo.bottom() + 1)
            if pos.endswith("right"):
                self.assertEqual(v.x() + v.width(), geo.right() + 1 - ui.HUECO)
            elif pos.endswith("left"):
                self.assertEqual(v.x(), geo.left() + ui.HUECO)
            else:
                self.assertAlmostEqual(v.x() + v.width() / 2, geo.center().x(), delta=2)
            reader.stop()

    def test_default_is_top_center_with_tip_below(self):
        reader, ov = self.make()
        self.assertEqual(ov.cfg.position, "top-center")
        reader.speak(DEMO_TEXT)
        self.assertTrue(self.pump(lambda: ov.view.isVisible()))
        self.assertTrue(ov.root.property("atTop"))
        self.assertTrue(ov.root.property("tipBelow"))   # arriba no entra la etiqueta del seek

    def _visible(self, **kw):
        reader, ov = self.make(**kw)
        cur = [0, 0]
        ov._cursor = lambda: tuple(cur)
        reader.speak(DEMO_TEXT)
        self.assertTrue(self.pump(lambda: ov.state().get("phase") == "playing" and ov.state()["appear"] > 0.99))
        return reader, ov, cur

    def test_drag_moves_window_and_remembers_it_per_monitor(self):
        reader, ov, cur = self._visible()
        x0, y0 = ov.view.x(), ov.view.y()
        cur[:] = [x0 + 300, y0 + 20]
        ov.bridge.dragStart()
        cur[:] = [x0 + 300 - 40, y0 + 20 + 100]
        ov.bridge.dragMove()
        self.assertEqual((ov.view.x(), ov.view.y()), (x0 - 40, y0 + 100))
        ov.bridge.dragEnd()
        name = ov.view.screen().name()
        pin = ov.pins.get(name)
        self.assertIsNotNone(pin)
        # sobrevive: otro controlador con el mismo archivo coloca la ventana ahí
        reader2, ov2 = self.make()
        ov2.pins = ui.placement.PosStore(ov.pins.path)
        ov2.view.show()
        ov2._place()
        self.assertEqual((ov2.view.x(), ov2.view.y()), (x0 - 40, y0 + 100))
        ov2.view.hide()

    def test_drag_stays_inside_work_area_and_snaps_to_center(self):
        reader, ov, cur = self._visible()
        geo = ov._screen().availableGeometry()
        x0, y0 = ov.view.x(), ov.view.y()
        cur[:] = [x0 + 100, y0 + 20]
        ov.bridge.dragStart()
        cur[:] = [-9000, 9000]
        ov.bridge.dragMove()
        self.assertEqual(ov.view.x(), geo.left())
        maxh = int(ov.root.property("pillMaxH")) + 2 * ui.HUECO
        self.assertEqual(ov.view.y(), geo.bottom() + 1 - maxh)
        cur[:] = [x0 + 100 + 5, y0 + 20 + 7]       # casi donde estaba: se engancha al centro
        ov.bridge.dragMove()
        self.assertEqual(ov.view.x() + ov.view.width() / 2, geo.left() + geo.width() / 2)
        ov.bridge.dragEnd()

    def test_click_without_moving_does_not_save_and_double_click_resets(self):
        reader, ov, cur = self._visible()
        x0, y0 = ov.view.x(), ov.view.y()
        cur[:] = [x0 + 100, y0 + 20]
        ov.bridge.dragStart()
        ov.bridge.dragEnd()                       # un clic en la manija, sin mover
        self.assertEqual(ov.pins.data, {})
        ov.bridge.dragStart()
        cur[:] = [x0 + 40, y0 + 120]
        ov.bridge.dragMove()
        ov.bridge.dragEnd()
        self.assertTrue(ov.pins.data)
        ov.bridge.resetPos()
        self.assertEqual(ov.pins.data, {})
        self.assertEqual((ov.view.x(), ov.view.y()), (x0, y0))

    def test_dragging_a_bottom_capsule_keeps_it_where_it_is(self):
        reader, ov, cur = self._visible(overlay={"position": "bottom-center"})
        self.assertFalse(ov.root.property("atTop"))
        pill_screen_y = ov.view.y() + ov.root.property("pillY")
        cur[:] = [ov.view.x() + 100, ov.view.y() + 100]
        ov.bridge.dragStart()
        self.assertTrue(ov.root.property("atTop"))
        self.pump(lambda: False, 0.05)
        self.assertAlmostEqual(ov.view.y() + ov.root.property("pillY"), pill_screen_y, delta=1)
        ov.bridge.dragEnd()

    def test_changing_position_in_config_drops_dragged_positions(self):
        reader, ov, cur = self._visible()
        ov.pins.set("x", {"x": 0.5, "y": 0.5})
        ov.apply_config(parse_config({"overlay": {"position": "top-left"}}).overlay)
        self.assertEqual(ov.pins.data, {})

    def _mouse_drag(self, ov, cur, start, steps):
        """Arrastre con eventos de mouse reales sobre la ventana QML (el cursor global se mueve con ella)."""
        from PySide6.QtCore import QPoint
        from PySide6.QtTest import QTest
        v = ov.view
        g0 = (v.x() + start[0], v.y() + start[1])
        cur[:] = g0
        QTest.mousePress(v, ui.Qt.MouseButton.LeftButton, ui.Qt.KeyboardModifier.NoModifier, QPoint(*start))
        self.qapp.processEvents()
        for dx, dy in steps:
            cur[:] = [g0[0] + dx, g0[1] + dy]
            QTest.mouseMove(v, v.mapFromGlobal(QPoint(*cur)))
            self.qapp.processEvents()
        QTest.mouseRelease(v, ui.Qt.MouseButton.LeftButton, ui.Qt.KeyboardModifier.NoModifier,
                           v.mapFromGlobal(QPoint(*cur)))
        self.qapp.processEvents()

    def test_mouse_handle_and_body_drag_and_word_click(self):
        reader, ov, cur = self._visible()
        self.assertTrue(self.pump(lambda: ov.state()["complete"]))
        seeks = []
        real_seek = reader.seek
        reader.seek = lambda t: (seeks.append(t), real_seek(t))
        pill_y, cw = round(ov.root.property("pillY")), int(ov.root.property("cardW"))
        x0, y0 = ov.view.x(), ov.view.y()
        # manija: arrastra desde el primer movimiento
        self._mouse_drag(ov, cur, (cw // 2, pill_y - 7), [(-10, 10), (-20, 30), (-30, 50)])
        self.assertEqual((ov.view.x() - x0, ov.view.y() - y0), (-30, 50))
        self.assertTrue(ov.pins.data)
        ov.bridge.resetPos()
        x1, y1 = ov.view.x(), ov.view.y()
        # texto: 3 px = clic en la palabra (salta), no mueve ni guarda
        self._mouse_drag(ov, cur, (60, pill_y + 30), [(3, 1)])
        self.assertEqual((ov.view.x(), ov.view.y()), (x1, y1))
        self.assertEqual(ov.pins.data, {})
        self.assertEqual(len(seeks), 1)
        # texto: más allá del umbral = arrastre, y NO salta
        self._mouse_drag(ov, cur, (60, pill_y + 30), [(8, 5), (16, 10), (40, 20)])
        # el arrastre arranca al pasar el umbral (en (8, 5)): desde ahí la ventana sigue al cursor
        self.assertEqual((ov.view.x() - x1, ov.view.y() - y1), (40 - 8, 20 - 5))
        self.assertEqual(len(seeks), 1)
        self.assertTrue(ov.pins.data)

    def test_mask_includes_the_handle(self):
        reader, ov, cur = self._visible()
        mask = ov.view.mask().boundingRect()
        pill_y = round(ov.root.property("pillY"))
        self.assertEqual(mask.top(), max(0, pill_y - 14))
        self.assertGreaterEqual(mask.height(), 80 + 14)

    def test_config_values_reach_qml(self):
        _, ov = self.make({"opacity": 0.6, "font_size": 20})
        self.assertAlmostEqual(ov.root.property("bgAlpha"), 0.6)
        self.assertEqual(ov.root.property("kfont"), 20)
        cfg2 = parse_config({"overlay": {"opacity": 0.8, "font_size": 14}})
        ov.apply_config(cfg2.overlay)
        self.assertAlmostEqual(ov.root.property("bgAlpha"), 0.8)
        self.assertEqual(ov.root.property("kfont"), 14)

    def test_disabled_never_shows(self):
        reader, ov = self.make({"enabled": False})
        self.assertFalse(ov.created)
        reader.speak("Hola, esto no se ve.")
        self.pump(lambda: False, 0.4)
        self.assertIsNone(ov.view)

    def test_pause_seek_and_close_buttons(self):
        reader, ov = self.make()
        reader.speak(DEMO_TEXT)
        self.assertTrue(self.pump(lambda: ov.state().get("phase") == "playing"))
        ov.bridge.togglePause()
        self.assertTrue(self.pump(lambda: ov.state()["phase"] == "paused"))
        ov.bridge.togglePause()
        self.assertTrue(self.pump(lambda: ov.state()["phase"] == "playing"))
        self.assertTrue(self.pump(lambda: ov.state()["complete"]))
        target = ov.state()["totalDur"] * 0.6
        ov.bridge.seek(target)
        self.assertTrue(self.pump(lambda: ov.state()["globalPos"] >= target - 0.5))
        ov.bridge.stop()
        self.assertTrue(self.pump(lambda: not ov.view.isVisible()))

    def test_mask_covers_only_the_capsule(self):
        reader, ov = self.make()
        reader.speak(DEMO_TEXT)
        self.assertTrue(self.pump(lambda: ov.state().get("phase") == "playing"))
        self.assertTrue(self.pump(lambda: ov.state()["appear"] > 0.99))
        mask = ov.view.mask().boundingRect()
        self.assertEqual(mask.width(), ov.state()["width"])
        self.assertGreater(mask.height(), 80)
        self.assertLess(mask.height(), ov.state()["height"])

    def test_error_shows_and_close_dismisses(self):
        class Boom(FakeProvider):
            def synthesize(self, *a):
                from altr.providers import TTSError
                raise TTSError("sin internet")

        reader, ov = self.make(provider=Boom())
        reader.speak("Hola.")
        self.assertTrue(self.pump(lambda: ov.state().get("phase") == "error"))
        self.assertTrue(ov.view.isVisible())
        self.assertEqual(ov.root.property("errText"), "sin internet")
        ov.bridge.stop()
        self.assertTrue(self.pump(lambda: not ov.view.isVisible()))

    def test_second_reading_replaces_first_even_with_same_text(self):
        reader, ov = self.make()
        reader.speak("Una frase corta para leer.")
        self.assertTrue(self.pump(lambda: ov.state().get("lecWords") == 5))
        reader.speak("Una frase corta para leer.")
        self.assertTrue(self.pump(lambda: ov.state().get("phase") == "playing"))
        self.assertTrue(self.pump(lambda: ov.state().get("lecWords") == 5))

    def test_karaoke_word_follows_position(self):
        reader, ov = self.make()
        reader.speak(DEMO_TEXT)
        self.assertTrue(self.pump(lambda: ov.state().get("lecWords", 0) > 0 and ov.state()["globalPos"] > 0.3))
        a = ov.root.property("visPos")
        self.assertTrue(self.pump(lambda: ov.root.property("visPos") > a + 0.5))

    def _loose(self):
        """Un overlay leyendo, sin los `addCleanup` de `make` (que lo mantendrían vivo)."""
        cfg = parse_config({"overlay": {}})
        reader = Reader(cfg, SimBackend(), provider=DemoProvider(40))
        self.addCleanup(reader.stop)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        ov = ui.OverlayController(reader, cfg.overlay, pos_path=Path(tmp.name) / "pos.json")
        reader.speak(DEMO_TEXT)
        self.assertTrue(self.pump(lambda: ov.state().get("phase") == "playing"))
        return reader, ov

    def test_dropped_overlay_is_freed_without_the_garbage_collector(self):
        # si dependiera del recolector, éste podría destruir la ventana en medio de un slot de QML
        gc.collect()
        gc.disable()
        self.addCleanup(gc.enable)
        reader, ov = self._loose()
        ref = weakref.ref(ov)
        del ov
        self.assertIsNone(ref())
        self.pump(lambda: False, 0.3)   # la lectura sigue y ya no hay ventana a la que avisarle

    def test_close_tears_down_qml_and_stays_closed(self):
        reader, ov = self._loose()
        ov.close()
        ov.close()
        self.assertFalse(ov.created)
        self.assertIsNone(ov.view)
        self.assertFalse(ov.timer.isActive())
        ov.apply_config(parse_config({"overlay": {"position": "top-left"}}).overlay)
        self.assertIsNone(ov.view)
        self.pump(lambda: False, 0.3)

    def test_grab_has_pixels(self):
        reader, ov = self.make()
        reader.speak(DEMO_TEXT)
        self.assertTrue(self.pump(lambda: ov.state().get("phase") == "playing"))
        self.pump(lambda: ov.state()["appear"] > 0.99)
        img = ov.grab()
        self.assertFalse(img.isNull())
        self.assertTrue(any(img.pixelColor(x, img.height() // 2).alpha() > 100
                            for x in range(0, img.width(), 8)))

    def test_hyprland_uses_linux_work_area_cursor_and_focused_monitor(self):
        scr = ui.QGuiApplication.primaryScreen()
        geo = scr.geometry()
        bar_h = 48
        cur = [None]

        fake_linux = types.SimpleNamespace(
            on_hyprland=lambda: True,
            focused_monitor=lambda: scr.name(),
            work_area=lambda name: (geo.x(), geo.y() + bar_h, geo.width(), geo.height() - bar_h)
            if name == scr.name() else None,
            cursor_pos=lambda: cur[0],
        )
        cfg = parse_config({"overlay": {"monitor": "active"}})
        reader = Reader(cfg, SimBackend(), provider=DemoProvider(40))
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        ov = ui.OverlayController(reader, cfg.overlay, pos_path=Path(tmp.name) / "pos.json",
                                  linux_mod=fake_linux)
        self.addCleanup(self._close, reader, ov)
        reader.speak(DEMO_TEXT)
        self.assertTrue(self.pump(lambda: ov.state().get("phase") == "playing" and ov.state()["appear"] > 0.99))
        self.assertEqual(ov.view.y(), geo.y() + bar_h)

        # cursor None no rompe ni salta; luego arrastra con altr.linux.cursor_pos y respeta la barra
        x0, y0 = ov.view.x(), ov.view.y()
        cur[0] = (x0 + 100, y0 + 20)
        ov.bridge.dragStart()
        cur[0] = None
        ov.bridge.dragMove()
        self.assertEqual((ov.view.x(), ov.view.y()), (x0, y0))
        cur[0] = (x0 + 60, y0 - 200)   # intenta subir sobre la barra -> queda en geo.y() + bar_h
        ov.bridge.dragMove()
        self.assertEqual((ov.view.x(), ov.view.y()), (x0 - 40, geo.y() + bar_h))
        ov.bridge.dragEnd()
        self.assertIn(scr.name(), ov.pins.data)
        ov.bridge.resetPos()
        self.assertEqual((ov.view.x(), ov.view.y()), (x0, y0))

    def test_hyprland_drag_caches_work_area_and_coalesces_moves(self):
        scr = ui.QGuiApplication.primaryScreen()
        geo = scr.geometry()
        cur = [(geo.x() + 100, geo.y() + 20)]
        counts = {"work": 0, "cursor": 0}

        def get_work(name):
            counts["work"] += 1
            return (geo.x(), geo.y(), geo.width(), geo.height())

        def get_cursor():
            counts["cursor"] += 1
            return cur[0]

        fake_linux = types.SimpleNamespace(
            on_hyprland=lambda: True,
            focused_monitor=lambda: scr.name(),
            work_area=get_work,
            cursor_pos=get_cursor,
        )
        cfg = parse_config({"overlay": {"monitor": "active"}})
        reader = Reader(cfg, SimBackend(), provider=DemoProvider(40))
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        ov = ui.OverlayController(reader, cfg.overlay, pos_path=Path(tmp.name) / "pos.json",
                                  linux_mod=fake_linux)
        self.addCleanup(self._close, reader, ov)
        reader.speak(DEMO_TEXT)
        self.assertTrue(self.pump(lambda: ov.state().get("phase") == "playing" and ov.state()["appear"] > 0.99))

        x0, y0 = ov.view.x(), ov.view.y()
        counts["work"] = counts["cursor"] = 0
        cur[0] = (x0 + 100, y0 + 20)
        ov.bridge.dragStart()
        self.assertEqual(counts["work"], 1)

        # 20 movimientos seguidos en el mismo cuadro: work_area no se vuelve a consultar y cursor_pos se agrupa
        for i in range(1, 21):
            cur[0] = (x0 + 100 + i * 2, y0 + 20 + i * 3)
            ov.bridge.dragMove()
        self.assertEqual(counts["work"], 1)
        self.assertLessEqual(counts["cursor"], 3)

        # Al soltar (o en el próximo cuadro) aterriza en la última posición exacta
        ov.bridge.dragEnd()
        self.assertEqual(counts["work"], 1)
        self.assertEqual((ov.view.x(), ov.view.y()), (x0 + 40, y0 + 60))

    def test_layer_shell_missing_falls_back_to_qquickview(self):
        fake_linux = types.SimpleNamespace(
            on_hyprland=lambda: True,
            focused_monitor=lambda: None,
            work_area=lambda _name: None,
            cursor_pos=lambda: None,
        )
        cfg = parse_config({})
        reader = Reader(cfg, SimBackend(), provider=DemoProvider(40))
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        with mock.patch.object(ui.OverlayController, "_wants_layer_shell", return_value=True), \
             mock.patch.object(ui.OverlayController, "_create_layer", return_value=False):
            ov = ui.OverlayController(reader, cfg.overlay, pos_path=Path(tmp.name) / "pos.json",
                                      linux_mod=fake_linux)
        self.addCleanup(self._close, reader, ov)
        self.assertTrue(ov.created)
        self.assertFalse(ov.using_layer_shell)
        self.assertEqual(ov.error, "")

    def test_layer_mode_applies_margins_relative_to_work_area(self):
        reader, ov = self.make()
        work = ui.placement.Rect(1080, 48, 1920, 1032)
        ov._layer = True
        ov._move_to(1688, 148, work)
        self.assertEqual(ov._win_pos(), (1688, 148))
        self.assertEqual(ov.view.property("marginLeft"), 608)
        self.assertEqual(ov.view.property("marginTop"), 100)
        ov._layer = False


@unittest.skipUnless(HAVE_QT, "PySide6 no está instalado")
class HostTests(unittest.TestCase):
    @unittest.skipIf(sys.version_info >= (3, 12), "desde Python 3.12 None no cuenta referencias")
    def test_pyside_does_not_lose_references_to_none(self):
        # PySide6 6.12.0 con Python 3.11 resta una por cada método void hasta abortar el proceso
        # ("deallocating None"): pyproject.toml excluye esa combinación
        timer = ui.QTimer()
        before = sys.getrefcount(None)
        for _ in range(50):
            timer.setInterval(5)
        self.assertGreater(sys.getrefcount(None), before - 25)

    def test_icon_draws_both_states(self):
        ui.ensure_qapp()
        for s in (False, True):
            icon = ui.make_icon(s)
            self.assertFalse(icon.pixmap(32, 32).isNull())

    def test_uihost_protocol_and_menu(self):
        from altr.app import App
        from tests.test_app import FakePlatform

        with tempfile.TemporaryDirectory() as d:
            plat = FakePlatform()
            plat.autostart_enabled = lambda: False
            plat.set_autostart = lambda _v: None
            app = App(Path(d) / "config.toml", plat, backend=FakeBackend())
            host = ui.UiHost(app)
            labels = [a.text() for a in host.menu.actions() if a.text()]
            for want in ("Detener lectura", "Leer el portapapeles", "Configuración…",
                         "Recargar configuración", "Salir"):
                self.assertIn(want, labels)
            expected_auto = "Iniciar con Windows" if os.name == "nt" else "Iniciar con la sesión"
            self.assertIn(expected_auto, labels)
            host.set_speaking(True)
            with mock.patch.object(ui, "_notify_send") as nsend:
                host.notify("hola")
                host.apply_config(app.cfg)
                ui.ensure_qapp().processEvents()
            host.stop()
            host.run()   # el quit ya está encolado: vuelve enseguida
            host.overlay.timer.stop()

    @unittest.skipUnless(os.name != "nt", "respaldo notify-send sólo en Linux")
    def test_notify_and_update_fallback_to_notify_send_without_tray(self):
        from altr.app import App
        from tests.test_app import FakePlatform

        with tempfile.TemporaryDirectory() as d:
            app = App(Path(d) / "config.toml", FakePlatform(), backend=FakeBackend())
            host = ui.UiHost(app)
            with mock.patch.object(ui.QSystemTrayIcon, "isSystemTrayAvailable", return_value=False), \
                 mock.patch.object(host.tray, "showMessage") as show_msg, \
                 mock.patch.object(ui.shutil, "which", return_value="/usr/bin/notify-send"), \
                 mock.patch.object(ui.subprocess, "Popen") as popen:
                host.notify("el atajo ya lo usa otro")
                ui.ensure_qapp().processEvents()
                show_msg.assert_not_called()
                popen.assert_called_once()
                cmd = popen.call_args.args[0]
                self.assertEqual(cmd, ["/usr/bin/notify-send", "-a", "AltR", "-i", "altr",
                                       "-t", "6000", "--", "AltR", "el atajo ya lo usa otro"])

                popen.reset_mock()
                host._notify_update("0.6.0")
                show_msg.assert_not_called()
                popen.assert_called_once()
                ucmd = popen.call_args.args[0]
                self.assertEqual(ucmd[:8], ["/usr/bin/notify-send", "-a", "AltR", "-i", "altr",
                                            "-t", "8000", "--"])
                self.assertEqual(ucmd[8], "AltR")
                self.assertIn("0.6.0", ucmd[9])

            # Sin notify-send instalado no falla ni bloquea
            with mock.patch.object(ui.QSystemTrayIcon, "isSystemTrayAvailable", return_value=False), \
                 mock.patch.object(host.tray, "showMessage") as show_msg, \
                 mock.patch.object(ui.shutil, "which", return_value=None), \
                 mock.patch.object(ui.subprocess, "Popen") as popen:
                host.notify("sin binario")
                host._notify_update("0.6.0")
                ui.ensure_qapp().processEvents()
                show_msg.assert_not_called()
                popen.assert_not_called()

            # Con bandeja disponible usa showMessage y no notify-send
            with mock.patch.object(ui.QSystemTrayIcon, "isSystemTrayAvailable", return_value=True), \
                 mock.patch.object(host.tray, "showMessage") as show_msg, \
                 mock.patch.object(ui.subprocess, "Popen") as popen:
                host.notify("con bandeja")
                ui.ensure_qapp().processEvents()
                show_msg.assert_called_once()
                popen.assert_not_called()

            host.stop()
            host.run()
            host.overlay.timer.stop()


@unittest.skipUnless(HAVE_QT, "PySide6 no está instalado")
class DemoTests(unittest.TestCase):
    def test_demo_passes(self):
        lines = []
        with tempfile.TemporaryDirectory() as d:
            shot = str(Path(d) / "overlay.png")
            code = run_demo(say=lines.append, cps=40, screenshot=shot)
            self.assertTrue(Path(shot).stat().st_size > 3000)
        self.assertEqual(code, 0, "\n".join(lines))
        self.assertEqual(lines[-1], "Demo OK")


if __name__ == "__main__":
    unittest.main()
