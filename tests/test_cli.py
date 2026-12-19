import contextlib
import io
import json
import os
import tempfile
import unittest
import wave
from pathlib import Path
from unittest import mock

from altr import __version__, cli


def run(args, home, extra_env=None):
    buf = io.StringIO()
    env = {"ALTR_HOME": home}
    if extra_env:
        env.update(extra_env)
    with mock.patch.dict(os.environ, env), contextlib.redirect_stdout(buf):
        rc = cli.main(args)
    return rc, buf.getvalue()


class CliTests(unittest.TestCase):
    def test_version_and_check(self):
        with tempfile.TemporaryDirectory() as d:
            rc, out = run(["--version"], d)
            self.assertEqual((rc, out.strip()), (0, f"AltR {__version__}"))
            self.assertEqual(__version__, "0.5.0")
            rc, out = run(["--check"], d)
            self.assertEqual(rc, 0)
            self.assertIn("ctrl+alt+r", out)
            self.assertIn("overlay: top-center", out)
            self.assertTrue((Path(d) / "config.toml").exists())

    def test_help_is_platform_neutral(self):
        help_text = cli.build_parser().format_help()
        self.assertNotIn("Windows", help_text)

    @unittest.skipUnless(os.name == "posix", "sólo Linux")
    def test_linux_autostart_cli(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = str(Path(d) / "xdg")
            rc, out = run(["--install-autostart"], d, {"XDG_CONFIG_HOME": cfg})
            self.assertEqual(rc, 0)
            desktop = Path(cfg) / "autostart" / "altr.desktop"
            self.assertTrue(desktop.is_file())
            self.assertIn("iniciar sesión", out)
            rc, out = run(["--remove-autostart"], d, {"XDG_CONFIG_HOME": cfg})
            self.assertEqual(rc, 0)
            self.assertFalse(desktop.exists())

    @unittest.skipUnless(os.name == "posix", "sólo Linux")
    def test_linux_without_hyprland_reports_clear_message(self):
        with tempfile.TemporaryDirectory() as d:
            rc, out = run(["--no-tray"], d, {"HYPRLAND_INSTANCE_SIGNATURE": ""})
            self.assertEqual(rc, 1)
            self.assertIn("Hyprland", out)
            self.assertIn("--say", out)

    @unittest.skipUnless(os.name == "posix", "sólo Linux")
    def test_linux_with_hyprland_launches_app_with_linux_platform(self):
        from altr import linux

        with tempfile.TemporaryDirectory() as d:
            seen = []

            class DummyApp:
                def __init__(self, config_path, platform, tray_factory=None):
                    seen.append((config_path, platform, tray_factory))

                def run(self):
                    return 0

                def quit(self):
                    pass

            with mock.patch("altr.app.App", DummyApp):
                rc, _ = run(["--no-tray"], d, {"HYPRLAND_INSTANCE_SIGNATURE": "sig-prueba"})
            self.assertEqual(rc, 0)
            self.assertEqual(len(seen), 1)
            self.assertIs(seen[0][1], linux)
            self.assertIsNone(seen[0][2])

    @unittest.skipUnless(os.name == "posix", "sólo Linux")
    def test_linux_settings_delegates_to_running_instance(self):
        from altr import linux

        with tempfile.TemporaryDirectory() as d:
            with mock.patch.object(linux, "instance_running", return_value=True):
                rc, _ = run(["--settings", "voz"], d)
            self.assertEqual(rc, 0)
            req = Path(d) / "settings.request"
            self.assertTrue(req.is_file())
            self.assertEqual(req.read_text(encoding="utf-8").strip(), "voz")

    def test_check_bad_config(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "config.toml").write_text('[tts]\nspeed = 99\n', encoding="utf-8")
            rc, out = run(["--check"], d)
            self.assertEqual(rc, 2)
            self.assertIn("speed", out)

    def test_say_out_with_command_provider_concatenates_wav(self):
        with tempfile.TemporaryDirectory() as d:
            gen = Path(d) / "gen.py"
            gen.write_text(
                "import sys, wave\n"
                "w = wave.open(sys.argv[1], 'wb'); w.setnchannels(1); w.setsampwidth(2); w.setframerate(8000)\n"
                "w.writeframes(b'\\x00\\x00' * 800); w.close()\n", encoding="utf-8")
            import sys
            cfg = Path(d) / "c.toml"
            cfg.write_text(
                '[tts]\nprovider = "command"\n[command]\n'
                f'args = [{json.dumps(sys.executable)}, {json.dumps(str(gen))}, "{{output}}"]\n'
                'stdin = false\noutput_ext = "wav"\n',
                encoding="utf-8")
            text = " ".join(f"Oración larga número {i} que ocupa bastante espacio en el texto." for i in range(15))
            dest = Path(d) / "salida.wav"
            rc, out = run(["--config", str(cfg), "--say", text, "--out", str(dest)], d)
            self.assertEqual(rc, 0, out)
            with wave.open(str(dest)) as w:
                self.assertGreater(w.getnframes(), 800)  # más de un trozo unido

    def test_run_resident_does_not_touch_signals_on_windows(self):
        class DummyApp:
            def run(self):
                return 7

            def quit(self):
                pass

        with mock.patch.object(cli.os, "name", "nt"), \
             mock.patch.object(cli.signal, "signal") as sig_fn, \
             mock.patch.object(cli.signal, "set_wakeup_fd") as wfd_fn:
            self.assertEqual(cli._run_resident(DummyApp()), 7)
        sig_fn.assert_not_called()
        wfd_fn.assert_not_called()

    @unittest.skipUnless(os.name == "posix", "sólo POSIX")
    def test_run_resident_sigterm_exits_qt_promptly(self):
        import signal
        import subprocess
        import sys
        import time

        code = (
            "import sys\n"
            "from pathlib import Path\n"
            "from altr import cli\n"
            "from altr.app import App\n"
            "from altr.ui import UiHost\n"
            "from tests.test_app import FakePlatform\n"
            "from tests.test_reader import FakeBackend\n"
            "cfg = Path(sys.argv[1])\n"
            "cfg.write_text('[overlay]\\nenabled = false\\n[general]\\nnotifications = false\\n', encoding='utf-8')\n"
            "app = App(cfg, FakePlatform(), backend=FakeBackend(), tray_factory=UiHost)\n"
            "print('READY', flush=True)\n"
            "sys.exit(cli._run_resident(app))\n"
        )
        with tempfile.TemporaryDirectory() as d:
            env = dict(os.environ, QT_QPA_PLATFORM="offscreen", ALTR_HOME=d,
                       PYTHONPATH=str(Path(__file__).resolve().parents[1]))
            p = subprocess.Popen(
                [sys.executable, "-c", code, str(Path(d) / "config.toml")],
                env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            try:
                line = p.stdout.readline().strip()
                self.assertEqual(line, "READY")
                time.sleep(0.15)
                t0 = time.monotonic()
                p.send_signal(signal.SIGTERM)
                rc = p.wait(timeout=2.0)
                dt = time.monotonic() - t0
                self.assertEqual(rc, 0)
                self.assertLess(dt, 1.0, f"SIGTERM con Qt tardó {dt:.2f}s")
            finally:
                if p.poll() is None:
                    p.kill()
                    p.wait(timeout=2)
                if p.stdout is not None:
                    p.stdout.close()
                if p.stderr is not None:
                    p.stderr.close()


if __name__ == "__main__":
    unittest.main()
