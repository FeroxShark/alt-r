"""Actualizaciones: comparación de versiones, chequeo diario e instalador (sin internet)."""
import io
import json
import os
import stat
import sys
import tempfile
import time
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

from altr import updates


class VersionTests(unittest.TestCase):
    def test_repo_urls(self):
        self.assertEqual(updates.REPO, "FeroxShark/alt-r")
        self.assertIn("FeroxShark/alt-r/main/install.ps1", updates.INSTALL_URL)
        self.assertIn("FeroxShark/alt-r/main/install.sh", updates.INSTALL_SH_URL)

    def test_parse(self):
        self.assertEqual(updates.parse_version("v0.2.1"), (0, 2, 1))
        self.assertEqual(updates.parse_version("1.0"), (1, 0))
        self.assertIsNone(updates.parse_version("nightly"))
        self.assertIsNone(updates.parse_version(""))

    def test_is_newer(self):
        self.assertTrue(updates.is_newer("v0.2.0", "0.1.9"))
        self.assertTrue(updates.is_newer("0.10.0", "0.9.0"))      # numérico, no alfabético
        self.assertTrue(updates.is_newer("1.0.0.1", "1.0.0"))
        self.assertFalse(updates.is_newer("0.1.0", "0.1.0"))
        self.assertFalse(updates.is_newer("1.0", "1.0.0"))
        self.assertFalse(updates.is_newer("0.0.9", "0.1.0"))
        self.assertFalse(updates.is_newer("basura", "0.1.0"))


class CheckLatestTests(unittest.TestCase):
    def test_newer(self):
        body = json.dumps({"tag_name": "v99.0.0", "html_url": "https://x/r"}).encode()
        with mock.patch.object(updates, "_get", return_value=body):
            info = updates.check_latest()
        self.assertTrue(info["newer"])
        self.assertEqual((info["version"], info["url"]), ("99.0.0", "https://x/r"))

    def test_same_version(self):
        body = json.dumps({"tag_name": "v" + updates.__version__}).encode()
        with mock.patch.object(updates, "_get", return_value=body):
            self.assertFalse(updates.check_latest()["newer"])

    def test_errors_are_friendly(self):
        def http(code):
            return urllib.error.HTTPError("u", code, "m", {}, io.BytesIO(b""))
        for exc, frag in ((http(404), "publicadas"), (http(403), "demasiados"), (http(500), "500"),
                          (urllib.error.URLError("sin red"), "internet")):
            with mock.patch.object(updates, "_get", side_effect=exc):
                with self.assertRaises(updates.UpdateError) as cm:
                    updates.check_latest()
            self.assertIn(frag, str(cm.exception))
        with mock.patch.object(updates, "_get", return_value=b"no es json"):
            with self.assertRaises(updates.UpdateError):
                updates.check_latest()
        with mock.patch.object(updates, "_get", return_value=b'{"tag_name": "nightly"}'):
            with self.assertRaises(updates.UpdateError):
                updates.check_latest()


class DailyCheckTests(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        p = mock.patch.dict(os.environ, {"ALTR_HOME": d.name})
        p.start()
        self.addCleanup(p.stop)

    def test_due_then_not(self):
        self.assertTrue(updates.due(now=1_000_000))                 # nunca se chequeó
        updates.record_check("0.5.0", now=1_000_000)
        self.assertFalse(updates.due(now=1_000_000 + 3600))
        self.assertTrue(updates.due(now=1_000_000 + updates.CHECK_EVERY + 1))
        self.assertTrue(updates.due(now=999_000))                   # reloj hacia atrás: se reintenta

    def test_failed_check_still_counts_and_keeps_latest(self):
        updates.record_check("99.0.0", now=1_000_000)
        updates.record_check(None, now=1_100_000)
        self.assertFalse(updates.due(now=1_100_001))
        self.assertEqual(updates.known_newer(), "99.0.0")

    def test_known_newer_ignores_installed(self):
        self.assertEqual(updates.known_newer(), "")
        updates.record_check(updates.__version__)
        self.assertEqual(updates.known_newer(), "")

    def test_corrupt_state_file(self):
        updates.state_file().write_text("{no", encoding="utf-8")
        self.assertTrue(updates.due())
        self.assertEqual(updates.known_newer(), "")


class InstallerTests(unittest.TestCase):
    GOOD_PS1 = "function Install-AltR { }\n" + "# relleno\n" * 80
    GOOD_SH = "#!/usr/bin/env bash\naltr_install_main() { :; }\n" + "# relleno\n" * 80

    def test_can_update_windows(self):
        with mock.patch.object(updates, "_is_windows", return_value=True):
            self.assertTrue(updates.can_update())

    def test_can_update_unsupported_os(self):
        with mock.patch.object(updates, "_is_windows", return_value=False), \
                mock.patch.object(updates, "_is_linux", return_value=False):
            self.assertFalse(updates.can_update())

    @unittest.skipUnless(sys.platform.startswith("linux"), "sólo Linux")
    def test_can_update_linux_source_vs_installed(self):
        # Corriendo directo desde el código del repo (hay pyproject.toml al lado): no se actualiza solo
        self.assertFalse(updates.is_installed())
        self.assertFalse(updates.can_update())

        # Simulando una instalación de install.sh (sin pyproject.toml y con .altr-installed en sys.prefix)
        with tempfile.TemporaryDirectory() as d:
            prefix = Path(d) / "venv"
            pkg_file = prefix / "lib" / "python3.14" / "site-packages" / "altr" / "updates.py"
            pkg_file.parent.mkdir(parents=True)
            pkg_file.write_text("", encoding="utf-8")
            (prefix / ".altr-installed").write_text("repo=FeroxShark/alt-r\n", encoding="utf-8")
            with mock.patch.object(updates.sys, "prefix", str(prefix)), \
                    mock.patch.object(updates, "__file__", str(pkg_file)):
                self.assertTrue(updates.is_installed())
                self.assertTrue(updates.can_update())

    def test_download_validates_windows(self):
        with tempfile.TemporaryDirectory() as d:
            dest = Path(d)
            with mock.patch.object(updates, "_is_windows", return_value=True):
                with mock.patch.object(updates, "_get", return_value=self.GOOD_PS1.encode()) as get:
                    path = updates.download_installer(dest)
                self.assertEqual(get.call_args.args[0], updates.INSTALL_URL)
                self.assertEqual(path.name, "install.ps1")
                self.assertIn("Install-AltR", path.read_text(encoding="utf-8"))
                with mock.patch.object(updates, "_get", return_value=b"<html>404</html>"):
                    with self.assertRaises(updates.UpdateError):
                        updates.download_installer(dest)
                with mock.patch.object(updates, "_get", side_effect=urllib.error.URLError("x")):
                    with self.assertRaises(updates.UpdateError):
                        updates.download_installer(dest)

    @unittest.skipUnless(sys.platform.startswith("linux"), "sólo Linux")
    def test_download_validates_linux(self):
        with tempfile.TemporaryDirectory() as d:
            dest = Path(d)
            with mock.patch.object(updates, "_get", return_value=self.GOOD_SH.encode()) as get:
                path = updates.download_installer(dest)
            self.assertEqual(get.call_args.args[0], updates.INSTALL_SH_URL)
            self.assertEqual(path.name, "install.sh")
            self.assertIn("altr_install_main", path.read_text(encoding="utf-8"))
            with mock.patch.object(updates, "_get", return_value=b"<html>404</html>"):
                with self.assertRaises(updates.UpdateError):
                    updates.download_installer(dest)

    def test_launch_unsupported_os(self):
        with mock.patch.object(updates, "_is_windows", return_value=False), \
                mock.patch.object(updates, "_is_linux", return_value=False):
            with self.assertRaises(updates.UpdateError):
                updates.launch_installer(Path("install.sh"))

    def test_launch_command_windows(self):
        script = Path("tmp") / "install.ps1"
        with mock.patch.object(updates, "_is_windows", return_value=True), \
                mock.patch.object(updates.subprocess, "Popen") as popen:
            updates.launch_installer(script)
        cmd = popen.call_args.args[0]
        self.assertEqual(cmd[0], "powershell.exe")
        self.assertIn("Bypass", cmd)
        self.assertTrue(cmd[-1].endswith("install.ps1"))

    @unittest.skipUnless(sys.platform.startswith("linux"), "sólo Linux")
    def test_linux_source_refuses_self_update(self):
        with mock.patch.object(updates, "is_installed", return_value=False), \
                mock.patch.object(updates, "_get") as get:
            with self.assertRaises(updates.UpdateError) as cm:
                updates.update_now()
            self.assertIn("código", str(cm.exception))
            get.assert_not_called()

    @unittest.skipUnless(sys.platform.startswith("linux"), "sólo Linux")
    def test_launch_linux_detached_logs_and_notifies_on_failure(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            altr_home = root / "altr_home"
            fake_bin = root / "bin"
            fake_bin.mkdir()
            notified = root / "notify.txt"
            notify_sh = fake_bin / "notify-send"
            notify_sh.write_text(
                f'#!/usr/bin/env bash\nprintf "%s\\n" "$@" > "{notified}"\n',
                encoding="utf-8",
            )
            notify_sh.chmod(0o755)

            failing_script = root / "install.sh"
            failing_script.write_text(
                '#!/usr/bin/env bash\necho "fallo de prueba en install.sh" >&2\nexit 7\n',
                encoding="utf-8",
            )
            failing_script.chmod(0o755)

            env = dict(os.environ)
            env["ALTR_HOME"] = str(altr_home)
            env["PATH"] = f"{fake_bin}:{env.get('PATH', '')}"
            with mock.patch.dict(os.environ, env, clear=True), \
                    mock.patch.object(updates, "is_installed", return_value=True):
                updates.launch_installer(failing_script)

            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline and not notified.exists():
                time.sleep(0.05)

            log_file = altr_home / "update.log"
            self.assertTrue(log_file.is_file())
            self.assertIn("fallo de prueba en install.sh", log_file.read_text(encoding="utf-8"))
            self.assertTrue(notified.is_file(), "debió llamar a notify-send al fallar")
            ntxt = notified.read_text(encoding="utf-8")
            self.assertIn("AltR", ntxt)
            self.assertIn("update.log", ntxt)


if __name__ == "__main__":
    unittest.main()
