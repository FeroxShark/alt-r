"""Pruebas de la capa de Linux (Hyprland, wl-paste, mpv IPC, autostart, flock).

Corren en CI sin Hyprland usando binarios falsos (hyprctl, wl-paste, mpv) y un servidor
AF_UNIX propio para `.socket2.sock`.
"""
from __future__ import annotations

import json
import os
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import wave
from pathlib import Path
from unittest import mock

from altr import hotkeys, linux, player
from altr.player import MpvBackend, PlayControl, default_backend


def _wait_for(pred, timeout: float = 3.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.02)
    return False


def _make_script(dirpath: Path, name: str, body: str) -> Path:
    p = dirpath / name
    p.write_text(f"#!{sys.executable}\n{body}", encoding="utf-8")
    p.chmod(p.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return p


class FakeSocket1Server:
    """Servidor AF_UNIX mínimo que imita `.socket.sock` (consultas `j/...`) de Hyprland."""

    def __init__(self, path: Path, responses: dict[str, object]):
        self.path = path
        self.responses = responses
        self.queries: list[str] = []
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.srv.bind(str(path))
        self.srv.listen(8)
        self.srv.settimeout(0.1)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                c, _ = self.srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                c.settimeout(0.5)
                req = c.recv(4096).decode("utf-8", errors="replace").strip()
                self.queries.append(req)
                resp = self.responses.get(req)
                if resp is not None:
                    data = resp if isinstance(resp, str) else json.dumps(resp)
                    c.sendall(data.encode("utf-8"))
            except OSError:
                pass
            finally:
                try:
                    c.close()
                except OSError:
                    pass

    def close(self) -> None:
        self._stop.set()
        try:
            self.srv.close()
        except OSError:
            pass
        self._thread.join(1)


class FakeSocket2Server:
    """Servidor AF_UNIX mínimo que imita `.socket2.sock` de Hyprland."""

    def __init__(self, path: Path):
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.srv.bind(str(path))
        self.srv.listen(4)
        self.srv.settimeout(0.1)
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self.clients: list[socket.socket] = []
        self.connections = 0
        self._thread = threading.Thread(target=self._accept_loop, daemon=True)
        self._thread.start()

    def _accept_loop(self) -> None:
        while not self._stop.is_set():
            try:
                c, _ = self.srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            with self._lock:
                self.clients.append(c)
                self.connections += 1

    def send_event(self, line: str) -> None:
        data = (line.rstrip("\n") + "\n").encode("utf-8")
        with self._lock:
            for c in list(self.clients):
                try:
                    c.sendall(data)
                except OSError:
                    pass

    def drop_clients(self) -> None:
        with self._lock:
            for c in self.clients:
                try:
                    c.close()
                except OSError:
                    pass
            self.clients.clear()

    def close(self) -> None:
        self._stop.set()
        self.drop_clients()
        try:
            self.srv.close()
        except OSError:
            pass
        self._thread.join(1)


_FAKE_HYPRCTL_BODY = r"""
import json, os, re, sys
from pathlib import Path

state_path = Path(os.environ["FAKE_HYPR_STATE"])
state = json.loads(state_path.read_text(encoding="utf-8"))
args = sys.argv[1:]
state.setdefault("calls", []).append(args)

def save():
    tmp = state_path.with_name(f"{state_path.name}.{os.getpid()}")   # atómico: la prueba lo lee mientras tanto
    tmp.write_text(json.dumps(state), encoding="utf-8")
    os.replace(tmp, state_path)

MOD_BITS = {"SHIFT": 1, "CTRL": 4, "ALT": 8, "SUPER": 64}

def parse_combo(combo):
    parts = [p.strip().upper() for p in combo.split("+") if p.strip()]
    mask = 0
    for m in parts[:-1]:
        mask |= MOD_BITS.get(m, 0)
    return mask, parts[-1]

def parse_conf_mods(mods):
    mask = 0
    for m in mods.strip().upper().split():
        mask |= MOD_BITS.get(m, 0)
    return mask

if args == ["-j", "cursorpos"]:
    save()
    print(json.dumps(state["cursorpos"]))
    sys.exit(0)
if args == ["-j", "monitors"]:
    save()
    print(json.dumps(state["monitors"]))
    sys.exit(0)
if args == ["-j", "binds"]:
    save()
    print(json.dumps(state["binds"]))
    sys.exit(0)

mode = state.get("mode", "lua")

if args and args[0] == "eval":
    if mode != "lua":
        save()
        print("unknown request")
        sys.exit(0)
    if state.get("eval_error"):
        save()
        print(state["eval_error"])
        sys.exit(7)
    code = " ".join(args[1:])
    m = re.match(r'^hl\.bind\("([^"]+)",\s*hl\.dsp\.event\("([^"]+)"\),\s*\{\s*description\s*=\s*"([^"]+)"\s*\}\)$', code)
    if m:
        combo, tag, desc = m.groups()
        mask, key = parse_combo(combo)
        state["binds"].append({
            "modmask": mask, "key": key, "submap": "", "mouse": False,
            "dispatcher": "HL.Dispatcher(event)", "arg": "1", "description": desc,
            "has_description": True,
        })
        save()
        print("ok")
        sys.exit(0)
    m = re.match(r'^hl\.unbind\("([^"]+)"\)$', code)
    if m:
        mask, key = parse_combo(m.group(1))
        state["binds"] = [
            b for b in state["binds"]
            if not (b.get("modmask") == mask and str(b.get("key", "")).upper() == key)
        ]
        save()
        print("ok")
        sys.exit(0)
    save()
    print("bad eval")
    sys.exit(1)

if len(args) >= 3 and args[0] == "keyword" and args[1] in ("bind", "unbind"):
    if mode != "conf":
        save()
        print("unknown request")
        sys.exit(0)
    parts = [p.strip() for p in " ".join(args[2:]).split(",")]
    if args[1] == "bind":
        mask = parse_conf_mods(parts[0])
        key = parts[1].upper()
        disp, arg = parts[2], parts[3]
        state["binds"].append({
            "modmask": mask, "key": key, "submap": "", "mouse": False,
            "dispatcher": disp, "arg": arg, "description": "",
        })
        save()
        print("ok")
        sys.exit(0)
    if args[1] == "unbind":
        mask = parse_conf_mods(parts[0])
        key = parts[1].upper()
        state["binds"] = [
            b for b in state["binds"]
            if not (b.get("modmask") == mask and str(b.get("key", "")).upper() == key)
        ]
        save()
        print("ok")
        sys.exit(0)

save()
print("unknown request")
"""

_FAKE_WL_PASTE_BODY = r"""
import json, os, sys, time
from pathlib import Path

data = json.loads(Path(os.environ["FAKE_WL_STATE"]).read_text(encoding="utf-8"))
args = sys.argv[1:]
primary = "--primary" in args
slot = data["primary" if primary else "clipboard"]

if slot.get("sleep"):
    time.sleep(float(slot["sleep"]))

if "--list-types" in args:
    types = slot.get("types") or []
    if not types:
        sys.stderr.write("Nothing is copied\n")
        sys.exit(1)
    sys.stdout.write("\n".join(types) + "\n")
    sys.exit(0)

mime = None
if "--type" in args:
    mime = args[args.index("--type") + 1]
payload = slot.get("data")
if payload is None:
    sys.stderr.write("Nothing is copied\n")
    sys.exit(1)
if isinstance(payload, dict):
    text = payload.get(mime)
    if text is None:
        sys.exit(1)
else:
    text = payload
sys.stdout.write(text)
"""

_FAKE_MPV_BODY = r"""
import json, os, signal, socket, sys, time
from pathlib import Path

args = sys.argv[1:]
sock_path = None
for a in args:
    if a.startswith("--input-ipc-server="):
        sock_path = a.split("=", 1)[1]

duration = float(os.environ.get("FAKE_MPV_DURATION", "0.8"))
log_path = os.environ.get("FAKE_MPV_LOG")
spawns_path = os.environ.get("FAKE_MPV_SPAWNS")
if spawns_path:
    with open(spawns_path, "a", encoding="utf-8") as sf:
        sf.write(f"{os.getpid()}\n")

events = []

def save_log():
    if log_path:
        tmp = f"{log_path}.{os.getpid()}"   # atómico: la prueba lo lee mientras tanto
        Path(tmp).write_text(json.dumps({"pid": os.getpid(), "args": args, "events": events}), encoding="utf-8")
        os.replace(tmp, log_path)

running = True
def on_term(_s, _f):
    global running
    running = False

signal.signal(signal.SIGTERM, on_term)

srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
srv.bind(sock_path)
srv.listen(2)
srv.settimeout(0.02)

playing = False
paused = False
start_prop = 0.0
pos = 0.0
entry_id = 0
last = time.monotonic()
client = None
buf = b""

def send_msg(obj):
    if client is not None:
        client.sendall((json.dumps(obj) + "\n").encode("utf-8"))

try:
    while running:
        now = time.monotonic()
        if playing and not paused:
            pos += now - last
            if pos >= duration:
                playing = False
                send_msg({"event": "end-file", "reason": "eof", "playlist_entry_id": entry_id})
        last = now
        if client is None:
            try:
                client, _ = srv.accept()
                client.settimeout(0.02)
            except socket.timeout:
                continue
        try:
            chunk = client.recv(4096)
        except socket.timeout:
            continue
        except OSError:
            client = None
            continue
        if not chunk:
            client = None
            continue
        buf += chunk
        while b"\n" in buf:
            raw, buf = buf.split(b"\n", 1)
            req = json.loads(raw.decode("utf-8"))
            cmd = req.get("command", [])
            rid = req.get("request_id")
            events.append(cmd)
            if cmd == ["get_property", "time-pos"]:
                if playing:
                    resp = {"request_id": rid, "error": "success", "data": round(pos, 4)}
                else:
                    resp = {"request_id": rid, "error": "property unavailable"}
            elif cmd == ["get_property", "duration"]:
                if playing:
                    resp = {"request_id": rid, "error": "success", "data": duration}
                else:
                    resp = {"request_id": rid, "error": "property unavailable"}
            elif len(cmd) == 3 and cmd[:2] == ["set_property", "pause"]:
                paused = bool(cmd[2])
                resp = {"request_id": rid, "error": "success", "data": None}
            elif len(cmd) == 3 and cmd[:2] == ["set_property", "volume"]:
                resp = {"request_id": rid, "error": "success", "data": None}
            elif len(cmd) == 3 and cmd[:2] == ["set_property", "start"]:
                start_prop = 0.0 if str(cmd[2]) == "none" else float(cmd[2])
                resp = {"request_id": rid, "error": "success", "data": None}
            elif len(cmd) >= 2 and cmd[0] == "loadfile":
                entry_id += 1
                pos = start_prop
                playing = True
                last = time.monotonic()
                resp = {"request_id": rid, "error": "success", "data": {"playlist_entry_id": entry_id}}
                send_msg(resp)
                send_msg({"event": "start-file", "playlist_entry_id": entry_id})
                continue
            elif cmd == ["stop"]:
                if playing:
                    playing = False
                    send_msg({"event": "end-file", "reason": "stop", "playlist_entry_id": entry_id})
                resp = {"request_id": rid, "error": "success", "data": None}
            elif len(cmd) >= 2 and cmd[0] == "seek":
                pos = max(0.0, float(cmd[1]))
                resp = {"request_id": rid, "error": "success", "data": None}
            elif cmd == ["quit"]:
                resp = {"request_id": rid, "error": "success", "data": None}
                send_msg(resp)
                running = False
                break
            else:
                resp = {"request_id": rid, "error": "invalid parameter"}
            send_msg(resp)
finally:
    save_log()
    if client:
        client.close()
    srv.close()
"""


class HotkeyHyprlandTranslationTests(unittest.TestCase):
    def test_to_hyprland_combinations(self):
        h = hotkeys.to_hyprland("Ctrl+Alt+R")
        self.assertEqual((h.mods, h.key, h.modmask), (("CTRL", "ALT"), "R", 12))
        self.assertEqual(h.lua_combo, "CTRL + ALT + R")
        self.assertEqual(h.conf_mods, "CTRL ALT")

        h2 = hotkeys.to_hyprland("win + shift + pageup")
        self.assertEqual((h2.mods, h2.key, h2.modmask), (("SHIFT", "SUPER"), "PAGE_UP", 65))

        h3 = hotkeys.to_hyprland("f12")
        self.assertEqual((h3.mods, h3.key, h3.modmask), ((), "F12", 0))
        self.assertEqual(h3.lua_combo, "F12")
        self.assertEqual(h3.conf_mods, "")

    def test_to_hyprland_rejects_invalid_or_injection(self):
        for bad in ('ctrl+alt+r"); os.execute("id', "", "alt", "r", "alt+f99"):
            with self.assertRaises(hotkeys.HotkeyError):
                hotkeys.to_hyprland(bad)

    def test_lua_quote_escapes_specials(self):
        self.assertEqual(linux._lua_quote('a"b\\c\nd'), '"a\\"b\\\\c\\nd"')


class HyprlandQueryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.bin = self.dir / "bin"
        self.bin.mkdir()
        self.state_path = self.dir / "hypr.json"
        self._write_state({
            "cursorpos": {"x": 540, "y": 590},
            "monitors": [
                {"name": "DP-2", "width": 1920, "height": 1080, "x": 0, "y": -370,
                 "scale": 1, "transform": 1, "reserved": [0, 40, 0, 10], "focused": False, "disabled": False},
                {"name": "HDMI-A-1", "width": 3840, "height": 2160, "x": 1080, "y": 0,
                 "scale": 1.5, "transform": 0, "reserved": [20, 32, 0, 0], "focused": True, "disabled": False},
                {"name": "OFF-1", "width": 1920, "height": 1080, "x": 0, "y": 0,
                 "scale": 1, "transform": 0, "reserved": [0, 0, 0, 0], "focused": True, "disabled": True},
            ],
            "binds": [],
        })
        _make_script(self.bin, "hyprctl", _FAKE_HYPRCTL_BODY)
        self.env = {
            "PATH": str(self.bin) + os.pathsep + os.environ.get("PATH", ""),
            "FAKE_HYPR_STATE": str(self.state_path),
            "HYPRLAND_INSTANCE_SIGNATURE": "test-sig",
        }

    def tearDown(self):
        self.tmp.cleanup()

    def _write_state(self, data: dict) -> None:
        self.state_path.write_text(json.dumps(data), encoding="utf-8")

    def test_on_hyprland(self):
        with mock.patch.dict(os.environ, {"HYPRLAND_INSTANCE_SIGNATURE": "abc"}):
            self.assertEqual(linux.on_hyprland(), sys.platform.startswith("linux"))
        with mock.patch.dict(os.environ, {"HYPRLAND_INSTANCE_SIGNATURE": ""}):
            self.assertFalse(linux.on_hyprland())

    @unittest.skipUnless(os.name == "posix", "usa un hyprctl falso con shebang")
    def test_cursor_monitor_and_work_area(self):
        with mock.patch.dict(os.environ, self.env):
            self.assertEqual(linux.cursor_pos(), (540, 590))
            self.assertEqual(linux.focused_monitor(), "HDMI-A-1")
            # DP-2 rotado (transform=1): 1080x1920, reserved [0,40,0,10] -> (0, -330, 1080, 1870)
            self.assertEqual(linux.work_area("DP-2"), (0, -330, 1080, 1870))
            # HDMI-A-1 escalado 1.5x: 2560x1440, reserved [20,32,0,0] -> (1100, 32, 2540, 1408)
            self.assertEqual(linux.work_area("HDMI-A-1"), (1100, 32, 2540, 1408))
            self.assertIsNone(linux.work_area("OFF-1"))
            self.assertIsNone(linux.work_area("NO-EXISTE"))

    def test_queries_never_raise_on_failure(self):
        with mock.patch.dict(os.environ, {"PATH": str(self.dir / "vacio"), "XDG_RUNTIME_DIR": str(self.dir)}):
            self.assertIsNone(linux.cursor_pos())
            self.assertIsNone(linux.focused_monitor())
            self.assertIsNone(linux.work_area("HDMI-A-1"))

    @unittest.skipUnless(os.name == "posix", "requiere POSIX/AF_UNIX")
    def test_queries_use_socket1_directly_without_spawning_hyprctl(self):
        s1_path = self.dir / "hypr" / "sock-sig" / ".socket.sock"
        srv = FakeSocket1Server(s1_path, {
            "j/cursorpos": {"x": 321, "y": 654},
            "j/monitors": [
                {"name": "HDMI-A-1", "width": 1920, "height": 1080, "x": 1080, "y": 0,
                 "scale": 1, "transform": 0, "reserved": [0, 30, 0, 0], "focused": True, "disabled": False},
            ],
            "j/binds": [],
        })
        self.addCleanup(srv.close)
        env = dict(self.env, XDG_RUNTIME_DIR=str(self.dir), HYPRLAND_INSTANCE_SIGNATURE="sock-sig")
        with mock.patch.dict(os.environ, env):
            self.assertEqual(linux.cursor_pos(), (321, 654))
            self.assertEqual(linux.focused_monitor(), "HDMI-A-1")
            self.assertEqual(linux.work_area("HDMI-A-1"), (1080, 30, 1920, 1050))
            self.assertTrue(linux.hotkey_available("ctrl+alt+r"))
        self.assertEqual(srv.queries, ["j/cursorpos", "j/monitors", "j/monitors", "j/binds"])
        # No lanzó hyprctl para ninguna consulta -j
        self.assertEqual(json.loads(self.state_path.read_text(encoding="utf-8")).get("calls", []), [])


@unittest.skipUnless(os.name == "posix", "requiere POSIX/AF_UNIX")
class SelectionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.bin = self.dir / "bin"
        self.bin.mkdir()
        self.state = self.dir / "wl.json"
        _make_script(self.bin, "wl-paste", _FAKE_WL_PASTE_BODY)
        self.env = {
            "PATH": str(self.bin) + os.pathsep + os.environ.get("PATH", ""),
            "FAKE_WL_STATE": str(self.state),
        }

    def tearDown(self):
        self.tmp.cleanup()

    def _set(self, primary: dict, clipboard: dict) -> None:
        self.state.write_text(json.dumps({"primary": primary, "clipboard": clipboard}), encoding="utf-8")

    def test_primary_preferred_over_clipboard(self):
        self._set(
            {"types": ["text/plain;charset=utf-8", "UTF8_STRING"], "data": "selección primaria"},
            {"types": ["text/plain;charset=utf-8"], "data": "del portapapeles"},
        )
        with mock.patch.dict(os.environ, self.env):
            self.assertEqual(linux.capture_selection(restore=True, fallback=True), "selección primaria")
            self.assertEqual(linux.get_clipboard_text(), "del portapapeles")

    def test_fallback_when_primary_empty_or_non_text(self):
        self._set(
            {"types": ["image/png"], "data": "PNG"},
            {"types": ["text/plain"], "data": "texto guardado"},
        )
        with mock.patch.dict(os.environ, self.env):
            self.assertEqual(linux.capture_selection(fallback=True), "texto guardado")
            self.assertEqual(linux.capture_selection(fallback=False), "")

    def test_non_text_clipboard_returns_none(self):
        self._set({"types": []}, {"types": ["image/png"]})
        with mock.patch.dict(os.environ, self.env):
            self.assertIsNone(linux.get_clipboard_text())
            self.assertEqual(linux.capture_selection(fallback=True), "")

    def test_timeout_does_not_hang(self):
        self._set(
            {"types": ["text/plain"], "data": "lento", "sleep": 2.0},
            {"types": ["text/plain"], "data": "respaldo"},
        )
        with mock.patch.dict(os.environ, self.env), mock.patch.object(linux, "_CLIP_TIMEOUT", 0.15):
            self.assertEqual(linux.capture_selection(fallback=True), "respaldo")


@unittest.skipUnless(os.name == "posix", "requiere POSIX/AF_UNIX")
class HotkeyManagerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.bin = self.dir / "bin"
        self.bin.mkdir()
        self.sig = "fake-sig"
        self.state_path = self.dir / "hypr.json"
        _make_script(self.bin, "hyprctl", _FAKE_HYPRCTL_BODY)
        self.s2_path = self.dir / "hypr" / self.sig / ".socket2.sock"
        self.srv = FakeSocket2Server(self.s2_path)
        self.env = {
            "PATH": str(self.bin) + os.pathsep + os.environ.get("PATH", ""),
            "FAKE_HYPR_STATE": str(self.state_path),
            "XDG_RUNTIME_DIR": str(self.dir),
            "HYPRLAND_INSTANCE_SIGNATURE": self.sig,
        }
        self._write_state({"mode": "lua", "cursorpos": {"x": 0, "y": 0}, "monitors": [], "binds": []})

    def tearDown(self):
        self.srv.close()
        self.tmp.cleanup()

    def _write_state(self, data: dict) -> None:
        self.state_path.write_text(json.dumps(data), encoding="utf-8")

    def _read_state(self) -> dict:
        return json.loads(self.state_path.read_text(encoding="utf-8"))

    def test_lua_bind_trigger_reload_and_clean_stop(self):
        hits: list[tuple[str, int]] = []
        errors: list[str] = []
        main_tid = threading.get_ident()

        with mock.patch.dict(os.environ, self.env):
            hm = linux.HotkeyManager(
                on_trigger=lambda name: hits.append((name, threading.get_ident())),
                on_error=errors.append,
            )
            hm.start({"read": "ctrl+alt+r", "stop": "ctrl+alt+s"})
            try:
                self.assertEqual(errors, [])
                binds = self._read_state()["binds"]
                self.assertEqual(len(binds), 2)
                self.assertEqual({b["description"] for b in binds}, {"altr:read", "altr:stop"})

                # Disparar evento -> corre en otro hilo
                self.srv.send_event("custom>>altr:read")
                self.assertTrue(_wait_for(lambda: len(hits) == 1))
                self.assertEqual(hits[0][0], "read")
                self.assertNotEqual(hits[0][1], main_tid)

                # Simular `hyprctl reload`: Hyprland borra binds dinámicos y emite configreloaded>>
                st = self._read_state()
                st["binds"] = []
                self._write_state(st)
                self.srv.send_event("configreloaded>>")
                self.assertTrue(_wait_for(lambda: len(self._read_state()["binds"]) == 2))

                self.srv.send_event("custom>>altr:stop")
                self.assertTrue(_wait_for(lambda: len(hits) == 2))
                self.assertEqual(hits[1][0], "stop")
            finally:
                hm.stop()

            self.assertEqual(self._read_state()["binds"], [])

    def test_conflict_not_overwritten_and_only_own_unbound(self):
        other = {
            "modmask": 12, "key": "R", "submap": "", "mouse": False,
            "dispatcher": "exec", "arg": "otro-programa", "description": "",
        }
        self._write_state({"mode": "lua", "cursorpos": {}, "monitors": [], "binds": [other]})
        errors: list[str] = []

        with mock.patch.dict(os.environ, self.env):
            self.assertFalse(linux.hotkey_available("ctrl+alt+r"))
            self.assertTrue(linux.hotkey_available("ctrl+alt+s"))
            self.assertIsNone(linux.hotkey_available("invalido"))

            hm = linux.HotkeyManager(lambda n: None, on_error=errors.append)
            hm.start({"read": "ctrl+alt+r", "stop": "ctrl+alt+s"})
            try:
                self.assertEqual(len(errors), 1)
                self.assertIn("ya lo usa", errors[0])
                binds = self._read_state()["binds"]
                self.assertEqual(len(binds), 2)  # el ajeno + nuestro stop
            finally:
                hm.stop()

            # Al parar queda el bind ajeno intacto y el nuestro se fue
            remaining = self._read_state()["binds"]
            self.assertEqual(len(remaining), 1)
            self.assertEqual(remaining[0]["arg"], "otro-programa")

    def test_socket2_reconnects_after_drop(self):
        hits: list[str] = []
        with mock.patch.dict(os.environ, self.env):
            hm = linux.HotkeyManager(on_trigger=hits.append)
            hm.start({"read": "ctrl+alt+r"})
            try:
                self.assertTrue(_wait_for(lambda: self.srv.connections >= 1))
                self.srv.drop_clients()
                self.assertTrue(_wait_for(lambda: self.srv.connections >= 2))
                self.srv.send_event("custom>>altr:read")
                self.assertTrue(_wait_for(lambda: hits == ["read"]))
            finally:
                hm.stop()

    def test_conf_mode_fallback(self):
        self._write_state({"mode": "conf", "cursorpos": {}, "monitors": [], "binds": []})
        hits: list[str] = []
        errors: list[str] = []

        with mock.patch.dict(os.environ, self.env):
            hm = linux.HotkeyManager(on_trigger=hits.append, on_error=errors.append)
            hm.start({"read": "ctrl+alt+r"})
            try:
                self.assertEqual(errors, [])
                binds = self._read_state()["binds"]
                self.assertEqual(len(binds), 1)
                self.assertEqual(binds[0]["dispatcher"], "event")
                self.assertEqual(binds[0]["arg"], "altr:read")
                self.srv.send_event("custom>>altr:read")
                self.assertTrue(_wait_for(lambda: hits == ["read"]))
            finally:
                hm.stop()
            self.assertEqual(self._read_state()["binds"], [])

    def test_orphan_altr_binds_cleaned_on_startup_without_touching_foreign(self):
        orphan_old = {
            "modmask": 12, "key": "O", "submap": "", "mouse": False,
            "dispatcher": "HL.Dispatcher(event)", "arg": "1", "description": "altr:read",
        }
        orphan_dup = {
            "modmask": 12, "key": "R", "submap": "", "mouse": False,
            "dispatcher": "HL.Dispatcher(event)", "arg": "2", "description": "altr:read",
        }
        foreign = {
            "modmask": 12, "key": "F", "submap": "", "mouse": False,
            "dispatcher": "exec", "arg": "otro-comando", "description": "ajeno",
        }
        self._write_state({
            "mode": "lua", "cursorpos": {}, "monitors": [],
            "binds": [orphan_old, orphan_dup, foreign],
        })
        errors: list[str] = []

        with mock.patch.dict(os.environ, self.env):
            hm = linux.HotkeyManager(lambda _n: None, on_error=errors.append)
            hm.start({"read": "ctrl+alt+r", "stop": "ctrl+alt+s"})
            try:
                self.assertEqual(errors, [])
                binds = self._read_state()["binds"]
                ours = [b for b in binds if b.get("description", "").startswith("altr:")]
                others = [b for b in binds if not b.get("description", "").startswith("altr:")]
                self.assertEqual(len(ours), 2)
                self.assertEqual({(b["modmask"], b["key"], b["description"]) for b in ours},
                                 {(12, "R", "altr:read"), (12, "S", "altr:stop")})
                self.assertEqual(len(others), 1)
                self.assertEqual(others[0]["arg"], "otro-comando")
            finally:
                hm.stop()

    def test_hypr_bind_keeps_lua_error_instead_of_unknown_request(self):
        self._write_state({
            "mode": "lua",
            "eval_error": "error: hl.bind: failed to create bind: Unknown key: R",
            "cursorpos": {}, "monitors": [], "binds": [],
        })
        spec = hotkeys.to_hyprland("ctrl+alt+r")
        with mock.patch.dict(os.environ, self.env):
            ok, mode, err = linux._hypr_bind(spec, "altr:read", preferred_mode=None)
        self.assertFalse(ok)
        self.assertIsNone(mode)
        self.assertIn("failed to create bind", err)
        self.assertNotIn("unknown request", err.lower())


@unittest.skipUnless(os.name == "posix", "requiere POSIX/flock")
class SystemHelpersTests(unittest.TestCase):
    def tearDown(self):
        linux._release_instance_lock()

    def test_single_instance_and_instance_running(self):
        with tempfile.TemporaryDirectory() as rd:
            with mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": rd}):
                self.assertFalse(linux.instance_running())
                self.assertTrue(linux.single_instance())
                self.assertTrue(linux.instance_running())
                # En otro proceso también detecta el lock y single_instance() devuelve False
                r = subprocess.run(
                    [sys.executable, "-c",
                     "from altr import linux; print(linux.instance_running(), linux.single_instance())"],
                    env=dict(os.environ, XDG_RUNTIME_DIR=rd),
                    capture_output=True, text=True, check=True,
                )
                self.assertEqual(r.stdout.strip(), "True False")
                linux._release_instance_lock()
                self.assertFalse(linux.instance_running())

    def test_autostart_respects_xdg_config_home(self):
        with tempfile.TemporaryDirectory() as cfg:
            with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": cfg}):
                self.assertFalse(linux.autostart_enabled())
                linux.set_autostart(True)
                desktop = Path(cfg) / "autostart" / "altr.desktop"
                self.assertTrue(desktop.is_file())
                self.assertTrue(linux.autostart_enabled())
                txt = desktop.read_text(encoding="utf-8")
                self.assertIn("[Desktop Entry]", txt)
                self.assertIn("Exec=", txt)
                self.assertIn("Icon=altr", txt)
                linux.set_autostart(False)
                self.assertFalse(desktop.exists())
                self.assertFalse(linux.autostart_enabled())

    def test_launch_command_uses_stable_paths_when_not_in_path(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            data_home = home / ".local" / "share"
            local_bin = home / ".local" / "bin" / "altr"
            venv_bin = data_home / "altr" / "venv" / "bin" / "altr"
            fake_release_py = str(data_home / "altr" / "releases" / "20261219-1" / "bin" / "python")
            base_env = {"HOME": str(home), "XDG_DATA_HOME": str(data_home), "XDG_CONFIG_HOME": str(home / ".config")}

            with mock.patch.dict(os.environ, base_env), \
                 mock.patch.object(linux.shutil, "which", return_value=None), \
                 mock.patch.object(linux.sys, "executable", fake_release_py):
                # 1) Sin ningún binario estable -> cae en sys.executable -m altr
                self.assertEqual(linux._launch_command(), f"{fake_release_py} -m altr")

                # 2) Sólo .../altr/venv/bin/altr ejecutable -> usa esa ruta estable
                venv_bin.parent.mkdir(parents=True, exist_ok=True)
                venv_bin.write_text("#!/bin/sh\n", encoding="utf-8")
                venv_bin.chmod(0o755)
                self.assertEqual(linux._launch_command(), str(venv_bin))

                # 3) ~/.local/bin/altr ejecutable -> tiene prioridad sobre venv/bin/altr
                local_bin.parent.mkdir(parents=True, exist_ok=True)
                local_bin.write_text("#!/bin/sh\n", encoding="utf-8")
                local_bin.chmod(0o755)
                self.assertEqual(linux._launch_command(), str(local_bin))

                # 4) set_autostart escribe la ruta estable, nunca releases/<id>
                linux.set_autostart(True)
                desktop = home / ".config" / "autostart" / "altr.desktop"
                txt = desktop.read_text(encoding="utf-8")
                self.assertIn(f"Exec={local_bin}\n", txt)
                self.assertNotIn("releases/", txt)

            # 5) Si altr está en PATH, se respeta
            with mock.patch.object(linux.shutil, "which", return_value="/usr/local/bin/altr"):
                self.assertEqual(linux._launch_command(), "/usr/local/bin/altr")

    def test_open_path_uses_xdg_open(self):
        with mock.patch.object(linux.subprocess, "Popen") as popen:
            p = Path("/tmp/ejemplo.toml")
            linux.open_path(p)
            popen.assert_called_once()
            self.assertEqual(popen.call_args.args[0], ["xdg-open", str(p)])


@unittest.skipUnless(os.name == "posix", "requiere POSIX/AF_UNIX")
class MpvBackendTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.fake_mpv = _make_script(self.dir, "fake-mpv", _FAKE_MPV_BODY)
        self.wav = self.dir / "sample.wav"
        with wave.open(str(self.wav), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(8000)
            w.writeframes(b"\x00\x00" * 6400)  # 0.8 s

    def tearDown(self):
        self.tmp.cleanup()

    def test_position_pause_seek_and_finish(self):
        log_file = self.dir / "mpv.log"
        ctl = PlayControl()
        cancel = threading.Event()
        backend = MpvBackend(executable=str(self.fake_mpv))

        with mock.patch.dict(os.environ, {"FAKE_MPV_DURATION": "0.8", "FAKE_MPV_LOG": str(log_file)}):
            t = threading.Thread(target=backend.play, args=(self.wav, 60, cancel, ctl, 0.0))
            t.start()
            self.assertTrue(_wait_for(lambda: ctl.position > 0.05))
            ctl.paused = True
            time.sleep(0.12)
            pos_paused = ctl.position
            time.sleep(0.12)
            self.assertLess(abs(ctl.position - pos_paused), 0.08)

            ctl.seek(0.65)
            ctl.paused = False
            t.join(3)
            self.assertFalse(t.is_alive())
            backend.close()

        self.assertAlmostEqual(ctl.length or 0.0, 0.8, delta=0.05)
        log = json.loads(log_file.read_text(encoding="utf-8"))
        self.assertIn("--volume=60", log["args"])
        self.assertIn("--audio-client-name=AltR", log["args"])
        self.assertIn(["set_property", "pause", True], log["events"])
        self.assertIn(["set_property", "pause", False], log["events"])
        self.assertIn(["seek", 0.65, "absolute+exact"], log["events"])

    def test_persistent_mpv_reused_across_chunks_and_closed_cleanly(self):
        log_file = self.dir / "mpv_multi.log"
        spawns_file = self.dir / "spawns.txt"
        cancel = threading.Event()
        backend = MpvBackend(executable=str(self.fake_mpv))
        self.addCleanup(backend.close)

        with mock.patch.dict(os.environ, {
            "FAKE_MPV_DURATION": "0.15",
            "FAKE_MPV_LOG": str(log_file),
            "FAKE_MPV_SPAWNS": str(spawns_file),
        }):
            for _ in range(3):
                backend.play(self.wav, 55, cancel, ctl=PlayControl())
            backend.close()

        spawns = spawns_file.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(spawns), 1, f"debería reutilizar un solo mpv, lanzó {len(spawns)}")
        log = json.loads(log_file.read_text(encoding="utf-8"))
        loadfiles = [ev for ev in log["events"] if ev and ev[0] == "loadfile"]
        self.assertEqual(len(loadfiles), 3)
        self.assertIn("--audio-client-name=AltR", log["args"])

    def test_cancel_stops_promptly(self):
        ctl = PlayControl()
        cancel = threading.Event()
        backend = MpvBackend(executable=str(self.fake_mpv))

        with mock.patch.dict(os.environ, {"FAKE_MPV_DURATION": "10.0"}):
            t = threading.Thread(target=backend.play, args=(self.wav, 50, cancel, ctl, 0.0))
            t.start()
            self.assertTrue(_wait_for(lambda: ctl.position > 0.02))
            t0 = time.monotonic()
            cancel.set()
            t.join(3)
            self.assertFalse(t.is_alive())
            self.assertLess(time.monotonic() - t0, 1.5)

    def test_default_backend_picks_mpv_on_linux(self):
        with mock.patch.object(player.os, "name", "posix"), \
             mock.patch.object(player.sys, "platform", "linux"), \
             mock.patch.object(player.shutil, "which", side_effect=lambda x: "/usr/bin/mpv" if x == "mpv" else None):
            self.assertIsInstance(default_backend(), MpvBackend)
        with mock.patch.object(player.os, "name", "posix"), \
             mock.patch.object(player.sys, "platform", "linux"), \
             mock.patch.object(player.shutil, "which", return_value=None):
            self.assertIsInstance(default_backend(), player.ExternalBackend)

    @unittest.skipUnless(shutil.which("mpv"), "requiere mpv instalado")
    def test_real_mpv_silent_ao_null(self):
        ctl = PlayControl()
        cancel = threading.Event()
        backend = MpvBackend(extra_args=("--ao=null",))
        self.addCleanup(backend.close)
        t = threading.Thread(target=backend.play, args=(self.wav, 50, cancel, ctl, 0.0))
        t.start()
        self.assertTrue(_wait_for(lambda: ctl.position > 0.05, timeout=3.0))
        cancel.set()
        t.join(3)
        self.assertFalse(t.is_alive())
        self.assertIsNone(backend._proc)

    @unittest.skipUnless(shutil.which("mpv"), "requiere mpv instalado")
    def test_real_mpv_reuses_single_process_for_multiple_chunks(self):
        wav_short = self.dir / "short.wav"
        with wave.open(str(wav_short), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(22050)
            w.writeframes(b"\x00\x00" * 6615)  # 0.30 s
        cancel = threading.Event()
        backend = MpvBackend(extra_args=("--ao=null",))
        self.addCleanup(backend.close)
        pids = []
        t0 = time.monotonic()
        for _ in range(3):
            backend.play(wav_short, 50, cancel, ctl=PlayControl())
            if backend._proc is not None:
                pids.append(backend._proc.pid)
        elapsed_ms = (time.monotonic() - t0) * 1000
        backend.close()
        self.assertEqual(len(set(pids)), 1, f"se esperó un solo PID de mpv, salieron {pids}")
        self.assertIsNone(backend._proc)
        # 3 x 300ms = 900ms + arranque inicial (~80-150ms) + 2 cambios (<100ms c/u)
        self.assertLess(elapsed_ms, 1450.0, f"tardó demasiado ({elapsed_ms:.1f} ms)")


if __name__ == "__main__":
    unittest.main()
