"""Pruebas de install.sh en Linux con HOME/XDG temporales y pacman/curl falsos en el PATH."""
import io
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import textwrap
import time
import unittest
from pathlib import Path

try:
    import fcntl
except ImportError:  # Windows: install.sh no corre ahí
    raise unittest.SkipTest("install.sh es sólo para Linux") from None

ROOT = Path(__file__).resolve().parent.parent
INSTALL_SH = ROOT / "install.sh"
LOCAL_PIPER_DIR = Path(os.environ.get("ALTR_PIPER_DIR", "/no-existe"))   # voz ya bajada, opcional


def _write_exe(path: Path, content: str) -> Path:
    path.write_text(content, encoding="utf-8")
    path.chmod(0o755)
    return path


def _make_fake_source_tarball(dest: Path, version_tag: str = "0.5.0-tar") -> Path:
    """Crea un .tar.gz con un paquete altr mínimo para probar descargas con curl falso."""
    with tarfile.open(dest, "w:gz") as tf:
        files = {
            f"alt-r-{version_tag}/pyproject.toml": (ROOT / "pyproject.toml").read_bytes(),
            f"alt-r-{version_tag}/altr/__init__.py": f'__version__ = "{version_tag}"\n'.encode("utf-8"),
            f"alt-r-{version_tag}/altr/config.default.toml": (ROOT / "altr" / "config.default.toml").read_bytes(),
        }
        for name, data in files.items():
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    return dest


@unittest.skipUnless(sys.platform.startswith("linux"), "sólo Linux")
class InstallShTests(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory(prefix="altr-test-install-")
        self.addCleanup(td.cleanup)
        self.root = Path(td.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.xdg_data = self.root / "xdg-data"
        self.xdg_config = self.root / "xdg-config"
        self.xdg_runtime = self.root / "xdg-run"
        self.xdg_runtime.mkdir()
        self.fake_bin = self.root / "fake-bin"
        self.fake_bin.mkdir()
        self.pip_log = self.root / "pip.log"
        self.launch_log = self.root / "launch.log"
        self.tarball = _make_fake_source_tarball(self.root / "release.tar.gz")
        self._install_fake_tools()

    def _install_fake_tools(self) -> None:
        real_py = sys.executable

        # pacman falso: falla -T / -Q si el paquete figura en FAKE_MISSING_PKGS
        _write_exe(
            self.fake_bin / "pacman",
            textwrap.dedent(
                """\
                #!/usr/bin/env bash
                missing=" ${FAKE_MISSING_PKGS:-} "
                if [[ "${1:-}" == "-T" || "${1:-}" == "-Q" ]]; then
                    shift
                    for pkg in "$@"; do
                        if [[ "$missing" == *" $pkg "* ]]; then
                            echo "$pkg"
                            exit 1
                        fi
                    done
                    exit 0
                fi
                exit 0
                """
            ),
        )

        # mpv y wl-paste falsos
        _write_exe(self.fake_bin / "mpv", "#!/usr/bin/env bash\nexit 0\n")
        _write_exe(self.fake_bin / "wl-paste", "#!/usr/bin/env bash\nexit 0\n")

        # curl falso: atiende GitHub API, tarball de release y voces de Piper
        _write_exe(
            self.fake_bin / "curl",
            textwrap.dedent(
                f"""\
                #!/usr/bin/env bash
                set -euo pipefail
                out=""
                url=""
                while [[ $# -gt 0 ]]; do
                    case "$1" in
                        -o) shift; out="$1" ;;
                        -H) shift ;;
                        -*) ;;
                        *) url="$1" ;;
                    esac
                    shift
                done
                if [[ "${{FAKE_CURL_FAIL:-0}}" == "1" ]]; then
                    exit 22
                fi
                write_out() {{
                    if [[ -n "$out" ]]; then
                        cat > "$out"
                    else
                        cat
                    fi
                }}
                if [[ "$url" == *"/releases/latest" ]]; then
                    printf '{{"tag_name": "v0.5.0"}}\\n' | write_out
                elif [[ "$url" == *".tar.gz" ]]; then
                    cp "{self.tarball}" "$out"
                elif [[ "$url" == *".onnx.json" ]]; then
                    if [[ -n "${{FAKE_PIPER_JSON:-}}" && -f "${{FAKE_PIPER_JSON}}" ]]; then
                        cp "${{FAKE_PIPER_JSON}}" "$out"
                    else
                        printf 'corrupto' > "$out"
                    fi
                elif [[ "$url" == *".onnx" ]]; then
                    if [[ -n "${{FAKE_PIPER_ONNX:-}}" && -f "${{FAKE_PIPER_ONNX}}" ]]; then
                        cp "${{FAKE_PIPER_ONNX}}" "$out"
                    else
                        printf 'corrupto' > "$out"
                    fi
                else
                    exit 22
                fi
                """
            ),
        )

        # python3 falso: usa el intérprete del test (sin bajar nada de PyPI) y registra llamadas a pip
        fake_py_src = textwrap.dedent(
            r"""
            #!__REAL_PY_EXE__
            import os, shutil, sys, textwrap
            from pathlib import Path

            REAL_PY = __REAL_PY_REPR__
            args = sys.argv[1:]

            VENV_PY_TEMPLATE = r'''
            #!__REAL_PY_EXE__
            import os, shutil, sys
            from pathlib import Path

            VENV = Path(__VENV_REPR__)
            SITE = VENV / "site"
            REAL_PY = __REAL_PY_REPR__
            args = sys.argv[1:]

            if len(args) >= 2 and args[0] == "-m" and args[1] == "pip":
                pip_log = os.environ.get("FAKE_PIP_LOG", "")
                if pip_log:
                    with open(pip_log, "a", encoding="utf-8") as f:
                        f.write(" ".join(args) + "\n")
                if os.environ.get("FAKE_PIP_FAIL") == "1":
                    sys.exit(1)
                last = args[-1] if args else ""
                src = Path(last)
                if src.is_dir() and (src / "pyproject.toml").is_file():
                    dst = SITE / "altr"
                    if dst.exists():
                        shutil.rmtree(dst)
                    shutil.copytree(src / "altr", dst)
                    altr_bin = VENV / "bin" / "altr"
                    altr_bin.write_text(
                        f"#!{VENV}/bin/python\n"
                        "import os, sys\n"
                        "if len(sys.argv) == 1 and os.environ.get('FAKE_LAUNCH_LOG'):\n"
                        "    with open(os.environ['FAKE_LAUNCH_LOG'], 'a', encoding='utf-8') as f:\n"
                        "        f.write(sys.argv[0] + '\\n')\n"
                        "    sys.exit(0)\n"
                        "import altr\n"
                        "print(f'AltR {altr.__version__}')\n",
                        encoding="utf-8",
                    )
                    altr_bin.chmod(0o755)
                elif "piper-tts" in args:
                    pbin = VENV / "bin" / "piper"
                    pbin.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
                    pbin.chmod(0o755)
                sys.exit(0)

            env = dict(os.environ)
            env["PYTHONPATH"] = str(SITE) + (":" + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
            os.execve(REAL_PY, [REAL_PY] + args, env)
            '''.lstrip("\n")

            if len(args) >= 3 and args[0] == "-m" and args[1] == "venv":
                if "--help" in args or "-h" in args:
                    print("usage: venv [-h] ENV_DIR")
                    sys.exit(0)
                target = Path(args[-1])
                (target / "bin").mkdir(parents=True, exist_ok=True)
                (target / "site").mkdir(parents=True, exist_ok=True)
                vpy = target / "bin" / "python"
                code = (
                    textwrap.dedent(VENV_PY_TEMPLATE)
                    .replace("__REAL_PY_EXE__", REAL_PY)
                    .replace("__REAL_PY_REPR__", repr(REAL_PY))
                    .replace("__VENV_REPR__", repr(str(target)))
                )
                vpy.write_text(code, encoding="utf-8")
                vpy.chmod(0o755)
                sys.exit(0)

            if os.environ.get("FAKE_NO_PYSIDE6") == "1" and "-c" in args and "PySide6" in " ".join(args):
                sys.exit(1)

            os.execv(REAL_PY, [REAL_PY] + args)
            """
        ).lstrip("\n").replace("__REAL_PY_EXE__", real_py).replace("__REAL_PY_REPR__", repr(real_py))
        _write_exe(self.fake_bin / "python3", fake_py_src)

    def _base_env(self, *, path_prefix: Path | None = None, extra: dict | None = None) -> dict[str, str]:
        env = {
            "HOME": str(self.home),
            "XDG_DATA_HOME": str(self.xdg_data),
            "XDG_CONFIG_HOME": str(self.xdg_config),
            "XDG_RUNTIME_DIR": str(self.xdg_runtime),
            "PATH": f"{path_prefix or self.fake_bin}:/usr/local/bin:/usr/bin:/bin",
            "FAKE_PIP_LOG": str(self.pip_log),
            "FAKE_LAUNCH_LOG": str(self.launch_log),
            "LANG": "C.UTF-8",
        }
        if extra:
            env.update(extra)
        return env

    def _run(self, *args: str, env: dict[str, str] | None = None, stdin_text: str | None = None,
             script: Path = INSTALL_SH) -> subprocess.CompletedProcess[str]:
        if stdin_text is not None:
            cmd = ["bash", "-s", "--", *args]
        else:
            cmd = ["bash", str(script), *args]
        return subprocess.run(
            cmd,
            input=stdin_text,
            env=env or self._base_env(),
            capture_output=True,
            text=True,
            timeout=30,
        )

    def test_static_syntax_and_structure(self):
        r = subprocess.run(["bash", "-n", str(INSTALL_SH)], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        text = INSTALL_SH.read_text(encoding="utf-8")
        self.assertIn("set -euo pipefail", text)
        self.assertIn("altr_install_main()", text)
        self.assertTrue(text.strip().endswith('altr_install_main "$@"'))

    def test_help_creates_nothing(self):
        r = self._run("--help")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("--autostart", r.stdout)
        self.assertIn("--piper", r.stdout)
        self.assertIn("--uninstall", r.stdout)
        self.assertIn("--purge", r.stdout)
        self.assertFalse((self.xdg_data / "altr").exists())

    def test_missing_package_arch_aborts_untouched(self):
        env = self._base_env(extra={"FAKE_MISSING_PKGS": "layer-shell-qt mpv"})
        r = self._run("--no-start", env=env)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("sudo pacman -S --needed layer-shell-qt mpv", r.stderr)
        self.assertFalse((self.xdg_data / "altr").exists())
        self.assertFalse((self.home / ".local" / "bin" / "altr").exists())

    def test_missing_package_non_arch_lists_deps_untouched(self):
        # PATH mínimo sin pacman y sin mpv
        min_bin = self.root / "non-arch-bin"
        min_bin.mkdir()
        for util in ("bash", "id", "mkdir", "rm", "mv", "ln", "cat", "date", "mktemp",
                     "dirname", "basename", "readlink", "find", "tar", "sleep", "tr", "kill"):
            found = shutil.which(util)
            if found:
                (min_bin / util).symlink_to(found)
        for tool in ("python3", "wl-paste"):
            (min_bin / tool).symlink_to(self.fake_bin / tool)

        env = self._base_env(extra={"PATH": str(min_bin)})
        r = self._run("--no-start", env=env)
        self.assertNotEqual(r.returncode, 0)
        self.assertNotIn("pacman -S", r.stderr)
        self.assertIn("mpv", r.stderr)
        self.assertFalse((self.xdg_data / "altr").exists())

    def test_install_from_source_creates_layout_and_skips_pip_pyside6(self):
        r = self._run("--no-start")
        self.assertEqual(r.returncode, 0, r.stdout + "\n" + r.stderr)
        # Fuera de Hyprland avisa
        self.assertIn("Hyprland", r.stderr)
        # Estructura instalada
        venv = self.xdg_data / "altr" / "venv"
        self.assertTrue(venv.is_symlink())
        self.assertTrue((venv / ".altr-installed").is_file())
        bin_link = self.home / ".local" / "bin" / "altr"
        self.assertTrue(bin_link.is_symlink())
        desktop = self.xdg_data / "applications" / "altr.desktop"
        icon = self.xdg_data / "icons" / "hicolor" / "scalable" / "apps" / "altr.svg"
        self.assertTrue(desktop.is_file())
        self.assertTrue(icon.is_file())
        self.assertIn("Icon=altr", desktop.read_text(encoding="utf-8"))
        # pip nunca pidió PySide6 ni shiboken6
        pip_calls = self.pip_log.read_text(encoding="utf-8").lower()
        self.assertNotIn("pyside6", pip_calls)
        self.assertNotIn("shiboken6", pip_calls)
        self.assertIn("edge-tts", pip_calls)
        self.assertIn("--no-deps", pip_calls)
        # Mensaje final de uso
        self.assertIn("Ctrl+Alt+R", r.stdout)

    def test_reinstall_stops_running_restarts_and_preserves_config(self):
        r1 = self._run("--no-start")
        self.assertEqual(r1.returncode, 0, r1.stderr)
        first_target = os.readlink(self.xdg_data / "altr" / "venv")

        # Crear config propio que debe conservarse
        cfg_file = self.xdg_config / "altr" / "config.toml"
        cfg_file.parent.mkdir(parents=True, exist_ok=True)
        cfg_file.write_text('# mi comentario\n[tts]\nspeed = 1.25\n', encoding="utf-8")

        # Proceso simulando un AltR corriendo con el lock tomado
        lock_path = self.xdg_runtime / "altr.lock"
        ready_file = self.root / "locked.ready"
        holder = subprocess.Popen(
            [
                sys.executable, "-c",
                "import fcntl, os, signal, sys, time\n"
                "from pathlib import Path\n"
                "f = open(sys.argv[1], 'a+', encoding='utf-8')\n"
                "fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
                "f.seek(0); f.truncate(); f.write(f'{os.getpid()}\\n'); f.flush()\n"
                "Path(sys.argv[2]).write_text('ok')\n"
                "signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))\n"
                "time.sleep(30)\n",
                str(lock_path), str(ready_file),
            ]
        )
        self.addCleanup(lambda: holder.poll() is None and holder.kill())
        deadline = time.monotonic() + 5.0
        while not ready_file.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertTrue(ready_file.exists())

        # Correr de nuevo (sin --no-start: debe cerrar el viejo y volver a abrir el nuevo)
        time.sleep(1.05)  # asegurar distinto timestamp en rel_id
        r2 = self._run()
        self.assertEqual(r2.returncode, 0, r2.stdout + "\n" + r2.stderr)
        self.assertIsNotNone(holder.wait(timeout=5))
        second_target = os.readlink(self.xdg_data / "altr" / "venv")
        self.assertNotEqual(first_target, second_target)
        # Se limpió la versión vieja y quedó sólo la nueva
        rels = list((self.xdg_data / "altr" / "releases").iterdir())
        self.assertEqual(len(rels), 1)
        # Se volvió a abrir AltR
        deadline = time.monotonic() + 5.0
        while not self.launch_log.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertTrue(self.launch_log.is_file(), "debió relanzar AltR")
        # Se conservó el config.toml
        self.assertIn("speed = 1.25", cfg_file.read_text(encoding="utf-8"))

    def test_mid_upgrade_failure_keeps_previous_working(self):
        r1 = self._run("--no-start")
        self.assertEqual(r1.returncode, 0, r1.stderr)
        first_target = os.readlink(self.xdg_data / "altr" / "venv")

        # Simular fallo a mitad de la actualización (pip falla en la segunda corrida)
        r2 = self._run("--no-start", env=self._base_env(extra={"FAKE_PIP_FAIL": "1"}))
        self.assertNotEqual(r2.returncode, 0)
        # Sigue apuntando a la anterior y la nueva fallida se borró
        self.assertEqual(os.readlink(self.xdg_data / "altr" / "venv"), first_target)
        rels = list((self.xdg_data / "altr" / "releases").iterdir())
        self.assertEqual(len(rels), 1)
        # El comando instalado sigue andando
        check = subprocess.run([str(self.home / ".local" / "bin" / "altr"), "--version"],
                               capture_output=True, text=True)
        self.assertEqual(check.returncode, 0)
        self.assertIn("AltR", check.stdout)

    def test_remote_download_piped_and_version_flag(self):
        script_text = INSTALL_SH.read_text(encoding="utf-8")
        # Simulando `curl ... | bash -s -- --no-start` (sin BASH_SOURCE[0] -> baja latest por curl)
        r = self._run("--no-start", stdin_text=script_text)
        self.assertEqual(r.returncode, 0, r.stdout + "\n" + r.stderr)
        self.assertIn("Descargando AltR v0.5.0", r.stdout)
        check = subprocess.run([str(self.home / ".local" / "bin" / "altr"), "--version"],
                               capture_output=True, text=True)
        self.assertIn("0.5.0-tar", check.stdout)

        # Con --version v0.4.0 explícito aunque corra junto a pyproject.toml
        r2 = self._run("--version", "v0.4.0", "--no-start")
        self.assertEqual(r2.returncode, 0, r2.stdout + "\n" + r2.stderr)
        self.assertIn("Descargando AltR v0.4.0", r2.stdout)

    def test_autostart(self):
        r = self._run("--autostart", "--no-start")
        self.assertEqual(r.returncode, 0, r.stderr)
        auto = self.xdg_config / "autostart" / "altr.desktop"
        self.assertTrue(auto.is_file())
        content = auto.read_text(encoding="utf-8")
        self.assertIn(str(self.home / ".local" / "bin" / "altr"), content)
        self.assertIn("X-GNOME-Autostart-enabled=true", content)

    def test_uninstall_keeps_config_and_purge_deletes_it(self):
        r = self._run("--autostart", "--no-start")
        self.assertEqual(r.returncode, 0, r.stderr)
        cfg_dir = self.xdg_config / "altr"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        cfg_file = cfg_dir / "config.toml"
        cfg_file.write_text('[tts]\nspeed = 1.1\n', encoding="utf-8")

        # --uninstall conserva config.toml
        ru = self._run("--uninstall")
        self.assertEqual(ru.returncode, 0, ru.stderr)
        self.assertIn("--purge", ru.stdout)
        self.assertFalse((self.xdg_data / "altr").exists())
        self.assertFalse((self.home / ".local" / "bin" / "altr").exists())
        self.assertFalse((self.xdg_data / "applications" / "altr.desktop").exists())
        self.assertFalse((self.xdg_config / "autostart" / "altr.desktop").exists())
        self.assertTrue(cfg_file.is_file())

        # Reinstalar y --purge borra también la configuración
        self.assertEqual(self._run("--no-start").returncode, 0)
        rp = self._run("--purge")
        self.assertEqual(rp.returncode, 0, rp.stderr)
        self.assertFalse((self.xdg_data / "altr").exists())
        self.assertFalse(cfg_dir.exists())

    def test_piper_rejects_bad_checksum_and_configures_preserving_comments(self):
        # 1) Suma SHA-256 inválida falla sin dejar config roto
        r_bad = self._run("--piper", "--no-start")
        self.assertNotEqual(r_bad.returncode, 0)
        self.assertIn("SHA-256", r_bad.stderr)
        self.assertFalse((self.xdg_data / "altr" / "venv").exists())

        # 2) Si está la voz real local, probar flujo completo de --piper
        onnx = LOCAL_PIPER_DIR / "es_AR-daniela-high.onnx"
        meta = LOCAL_PIPER_DIR / "es_AR-daniela-high.onnx.json"
        if not (onnx.is_file() and meta.is_file()):
            return
        cfg_file = self.xdg_config / "altr" / "config.toml"
        cfg_file.parent.mkdir(parents=True, exist_ok=True)
        cfg_file.write_text(
            '# comentario que tiene que quedar\n[tts]\nprovider = "openai"\n',
            encoding="utf-8",
        )
        env = self._base_env(extra={
            "FAKE_PIPER_ONNX": str(onnx),
            "FAKE_PIPER_JSON": str(meta),
        })
        r_ok = self._run("--piper", "--no-start", env=env)
        self.assertEqual(r_ok.returncode, 0, r_ok.stdout + "\n" + r_ok.stderr)
        self.assertIn("ya tenías elegido el motor 'openai'", r_ok.stdout)
        text = cfg_file.read_text(encoding="utf-8")
        self.assertIn("# comentario que tiene que quedar", text)
        self.assertIn('provider = "command"', text)
        self.assertIn("es_AR-daniela-high.onnx", text)
        self.assertTrue((self.xdg_data / "altr" / "piper-venv" / "bin" / "piper").is_file())


if __name__ == "__main__":
    unittest.main()
