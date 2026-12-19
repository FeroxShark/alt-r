"""Reproducción. En Windows se usa MCI (win.py); en Linux, mpv controlado por IPC
(MpvBackend) si está disponible, o un reproductor externo (ExternalBackend) como respaldo.

Todos los backends cumplen `play(path, volume, cancel, ctl=None, start=0.0)`: reproducen UN
trozo y vuelven cuando terminó, cuando se activó `cancel` o cuando `ctl.interrupt` pide
cortar este trozo. `ctl` (PlayControl) es el mando que usa el lector para pausar y saltar, y
donde el backend deja la posición.
"""
from __future__ import annotations

import atexit
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import weakref
from pathlib import Path

from .audio import audio_duration


class PlayControl:
    """Mando compartido entre el lector y el backend: pausa, salto y posición del trozo actual."""

    def __init__(self):
        self.paused = False
        self.interrupt = threading.Event()   # el lector pide cortar ESTE trozo (salto a otro)
        self.position = 0.0                  # segundos dentro del trozo que suena
        self.length: float | None = None     # duración real del trozo, si el backend la sabe
        self._seek: float | None = None
        self._lock = threading.Lock()

    def begin(self, start: float = 0.0) -> None:
        """El lector arranca un trozo nuevo."""
        with self._lock:
            self._seek = None
        self.interrupt.clear()
        self.position = start
        self.length = None

    def seek(self, secs: float) -> None:
        with self._lock:
            self._seek = max(0.0, secs)
        self.position = max(0.0, secs)

    def take_seek(self) -> float | None:
        with self._lock:
            s, self._seek = self._seek, None
        return s


class ExternalBackend:
    """Backend de desarrollo: delega en mpv o ffplay si están instalados."""

    def __init__(self):
        self.cmd = None
        if shutil.which("mpv"):
            self.cmd = ["mpv", "--no-video", "--really-quiet", "--volume={vol}", "--start={start}"]
        elif shutil.which("ffplay"):
            self.cmd = ["ffplay", "-nodisp", "-autoexit", "-loglevel", "quiet", "-volume", "{vol}",
                        "-ss", "{start}"]

    @property
    def available(self) -> bool:
        return self.cmd is not None

    def _spawn(self, path: Path, volume: int, start: float):
        argv = [a.format(vol=volume, start=f"{start:.2f}") for a in self.cmd] + [str(path)]
        return subprocess.Popen(argv, stdin=subprocess.DEVNULL)

    def play(self, path: Path, volume: int, cancel: threading.Event,
             ctl: PlayControl | None = None, start: float = 0.0) -> None:
        if not self.cmd:
            raise RuntimeError("No hay mpv ni ffplay para reproducir.")
        ctl = ctl or PlayControl()
        ctl.length = audio_duration(path)
        pos, t0 = start, time.monotonic()
        proc = self._spawn(path, volume, pos)
        stopped = False  # SIGSTOP enviado
        try:
            while proc.poll() is None:
                if cancel.wait(0.03) or ctl.interrupt.is_set():
                    break
                now = time.monotonic()
                s = ctl.take_seek()
                if s is not None:
                    proc.terminate()
                    proc.wait(timeout=2)
                    pos, t0, stopped = s, now, False
                    proc = self._spawn(path, volume, pos)
                    if ctl.paused:
                        os.kill(proc.pid, signal.SIGSTOP)
                        stopped = True
                elif ctl.paused != stopped:
                    os.kill(proc.pid, signal.SIGSTOP if ctl.paused else signal.SIGCONT)
                    stopped = ctl.paused
                    pos, t0 = ctl.position, now
                elif not stopped:
                    ctl.position = pos + (now - t0)
        finally:
            if proc.poll() is None:
                if stopped:
                    os.kill(proc.pid, signal.SIGCONT)
                proc.terminate()
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                proc.kill()


class NullBackend:
    """No reproduce nada (usado por --say --out y en los tests)."""

    def play(self, path: Path, volume: int, cancel: threading.Event,
             ctl: PlayControl | None = None, start: float = 0.0) -> None:
        pass


class SimBackend:
    """Reproduce "en silencio" a tiempo real: respeta pausa, salto y corte. Para --demo-overlay
    y los tests de la interfaz (sin placa de sonido)."""

    def play(self, path: Path, volume: int, cancel: threading.Event,
             ctl: PlayControl | None = None, start: float = 0.0) -> None:
        ctl = ctl or PlayControl()
        dur = audio_duration(path)
        ctl.length = dur
        pos, last = start, time.monotonic()
        while pos < dur:
            if cancel.wait(0.02) or ctl.interrupt.is_set():
                return
            now = time.monotonic()
            s = ctl.take_seek()
            if s is not None:
                pos = min(s, dur)
            elif not ctl.paused:
                pos += now - last
            last = now
            ctl.position = min(pos, dur)


class _MpvIpc:
    """Cliente mínimo de JSON IPC para mpv sobre socket Unix."""

    def __init__(self, sock: socket.socket):
        self.sock = sock
        self._buf = b""
        self._rid = 0
        self._events: list[dict] = []

    def _parse_lines(self, want_rid: int | None = None) -> dict | None:
        found: dict | None = None
        while b"\n" in self._buf:
            raw, self._buf = self._buf.split(b"\n", 1)
            if not raw:
                continue
            try:
                msg = json.loads(raw.decode("utf-8", errors="replace"))
            except ValueError:
                continue
            if not isinstance(msg, dict):
                continue
            if want_rid is not None and msg.get("request_id") == want_rid:
                found = msg
                break
            if "event" in msg and "request_id" not in msg:
                self._events.append(msg)
        return found

    def pop_events(self) -> list[dict]:
        self._parse_lines()
        evs, self._events = self._events, []
        return evs

    def command(self, *args, timeout: float = 0.35) -> dict | None:
        self._rid += 1
        rid = self._rid
        payload = (json.dumps({"command": list(args), "request_id": rid}) + "\n").encode("utf-8")
        self.sock.sendall(payload)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            found = self._parse_lines(want_rid=rid)
            if found is not None:
                return found
            rem = deadline - time.monotonic()
            if rem <= 0:
                break
            self.sock.settimeout(rem)
            try:
                chunk = self.sock.recv(4096)
            except socket.timeout:
                break
            if not chunk:
                return None
            self._buf += chunk
        return None

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass


def _atexit_close_backend(ref: weakref.ReferenceType["MpvBackend"]) -> None:
    backend = ref()
    if backend is not None:
        backend.close()


class MpvBackend:
    """Reproduce trozos con un único mpv (`--idle=yes`) controlado por `--input-ipc-server`.

    Reutiliza el proceso entre trozos consecutivos para evitar el silencio de arranque por trozo;
    lee `time-pos` y `duration` reales, soporta pausa, salto y corte sin procesos colgados.
    """

    def __init__(self, executable: str | None = None, extra_args: tuple[str, ...] = (),
                 idle_timeout: float = 1.5):
        self.executable = executable
        self.extra_args = tuple(extra_args)
        self._idle_timeout = float(idle_timeout)
        self._play_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._proc: subprocess.Popen | None = None
        self._ipc: _MpvIpc | None = None
        self._tmp: str | None = None
        self._owner: threading.Event | None = None
        self._idle_timer: threading.Timer | None = None
        atexit.register(_atexit_close_backend, weakref.ref(self))

    @property
    def available(self) -> bool:
        return bool(self.executable or shutil.which("mpv"))

    def _argv(self, volume: int, sock_path: str) -> list[str]:
        exe = self.executable or shutil.which("mpv")
        if not exe:
            raise RuntimeError("No hay mpv para reproducir.")
        vol = max(0, min(100, int(volume)))
        argv = [
            exe,
            "--no-video",
            "--no-config",
            "--no-terminal",
            "--really-quiet",
            "--idle=yes",
            "--keep-open=no",
            "--audio-client-name=AltR",
            f"--volume={vol}",
            f"--input-ipc-server={sock_path}",
        ]
        ao = os.environ.get("ALTR_MPV_AO", "").strip()
        if ao and not any(a.startswith("--ao=") or a == "--ao" for a in self.extra_args):
            argv.append(f"--ao={ao}")
        argv.extend(self.extra_args)
        return argv

    @staticmethod
    def _mk_socket_dir() -> tuple[str, str]:
        tmp = tempfile.mkdtemp(prefix="altr-mpv-")
        sock_path = os.path.join(tmp, "ipc.sock")
        if len(sock_path.encode("utf-8")) > 95 and os.path.isdir("/tmp"):
            shutil.rmtree(tmp, ignore_errors=True)
            tmp = tempfile.mkdtemp(prefix="altr-mpv-", dir="/tmp")
            sock_path = os.path.join(tmp, "ipc.sock")
        return tmp, sock_path

    def _cancel_idle_timer_locked(self) -> None:
        t, self._idle_timer = self._idle_timer, None
        if t is not None:
            t.cancel()

    def _schedule_idle_close(self, owner: threading.Event) -> None:
        if self._idle_timeout <= 0:
            self.close(owner=owner)
            return
        with self._state_lock:
            self._cancel_idle_timer_locked()
            if self._proc is None or self._owner is not owner:
                return
            t = threading.Timer(self._idle_timeout, self.close, kwargs={"owner": owner})
            t.daemon = True
            self._idle_timer = t
            t.start()

    def close(self, owner: threading.Event | None = None) -> None:
        """Cierra el mpv activo (si `owner` se indica, sólo si pertenece a esa lectura)."""
        with self._state_lock:
            if owner is not None and self._owner is not owner:
                return
            self._cancel_idle_timer_locked()
            proc, ipc, tmp = self._proc, self._ipc, self._tmp
            self._proc = self._ipc = self._tmp = self._owner = None
        if ipc is not None:
            try:
                ipc.command("quit", timeout=0.15)
            except OSError:
                pass
            ipc.close()
        if proc is not None:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=1.5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    try:
                        proc.wait(timeout=1.0)
                    except subprocess.TimeoutExpired:
                        pass
            else:
                try:
                    proc.wait(timeout=0.5)
                except subprocess.TimeoutExpired:
                    pass
        if tmp is not None:
            shutil.rmtree(tmp, ignore_errors=True)

    def _ensure_proc(self, volume: int, cancel: threading.Event,
                     ctl: PlayControl) -> tuple[subprocess.Popen, _MpvIpc] | None:
        with self._state_lock:
            self._cancel_idle_timer_locked()
            self._owner = cancel
            if self._proc is not None and self._proc.poll() is None and self._ipc is not None:
                return self._proc, self._ipc
        self.close()
        if cancel.is_set() or ctl.interrupt.is_set():
            return None

        tmp, sock_path = self._mk_socket_dir()
        proc = subprocess.Popen(
            self._argv(volume, sock_path),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        ipc: _MpvIpc | None = None
        connect_end = time.monotonic() + 3.0
        while proc.poll() is None and time.monotonic() < connect_end:
            if cancel.wait(0.008) or ctl.interrupt.is_set():
                break
            if os.path.exists(sock_path):
                s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                try:
                    s.settimeout(0.35)
                    s.connect(sock_path)
                    ipc = _MpvIpc(s)
                    break
                except OSError:
                    s.close()

        if ipc is None or cancel.is_set() or ctl.interrupt.is_set():
            if ipc is not None:
                ipc.close()
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=1.5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=1.0)
            rc = proc.returncode
            shutil.rmtree(tmp, ignore_errors=True)
            if not cancel.is_set() and not ctl.interrupt.is_set():
                raise RuntimeError(f"mpv terminó con error (código {rc}).")
            return None

        with self._state_lock:
            self._proc, self._ipc, self._tmp, self._owner = proc, ipc, tmp, cancel
        return proc, ipc

    def play(self, path: Path, volume: int, cancel: threading.Event,
             ctl: PlayControl | None = None, start: float = 0.0) -> None:
        ctl = ctl or PlayControl()
        ctl.length = audio_duration(path)
        if cancel.is_set() or ctl.interrupt.is_set():
            return

        vol = max(0, min(100, int(volume)))
        paused = bool(ctl.paused)

        with self._play_lock:
            if cancel.is_set() or ctl.interrupt.is_set():
                return

            proc: subprocess.Popen | None = None
            ipc: _MpvIpc | None = None
            entry_id: int | None = None
            for attempt in range(2):
                pair = self._ensure_proc(vol, cancel, ctl)
                if pair is None:
                    return
                proc, ipc = pair
                try:
                    ipc.pop_events()
                    ipc.command("set_property", "volume", vol)
                    ipc.command("set_property", "pause", paused)
                    ipc.command("set_property", "start", f"{start:.3f}" if start > 0.01 else "none")
                    res = ipc.command("loadfile", str(path), "replace")
                except OSError:
                    res = None
                if res is not None and res.get("error") == "success":
                    data = res.get("data")
                    if isinstance(data, dict) and isinstance(data.get("playlist_entry_id"), int):
                        entry_id = data["playlist_entry_id"]
                    break
                # Si el mpv persistente se había caído entre trozos, reintentar una vez con uno nuevo
                self.close(owner=cancel)
                proc = ipc = None
                if attempt == 1:
                    if not cancel.is_set() and not ctl.interrupt.is_set():
                        raise RuntimeError(f"mpv no pudo cargar {path.name}.")
                    return

            assert proc is not None and ipc is not None
            played_any = False
            got_duration = False
            finished_ok = False
            file_err: str | None = None

            def _check_end_events() -> bool:
                nonlocal finished_ok, file_err
                for ev in ipc.pop_events():
                    if ev.get("event") != "end-file":
                        continue
                    ev_id = ev.get("playlist_entry_id")
                    if entry_id is not None and isinstance(ev_id, int) and ev_id < entry_id:
                        continue
                    reason = ev.get("reason")
                    if reason == "error":
                        file_err = str(ev.get("file_error") or "error")
                    else:
                        finished_ok = True
                    return True
                return False

            while proc.poll() is None:
                if cancel.is_set():
                    self.close(owner=cancel)
                    return
                if ctl.interrupt.is_set():
                    try:
                        ipc.command("stop", timeout=0.15)
                    except OSError:
                        self.close(owner=cancel)
                    return
                try:
                    if _check_end_events():
                        break
                    seek = ctl.take_seek()
                    if seek is not None:
                        ipc.command("seek", float(seek), "absolute+exact")
                        ctl.position = float(seek)
                    if ctl.paused != paused:
                        res = ipc.command("set_property", "pause", bool(ctl.paused))
                        if res is not None:
                            paused = ctl.paused
                    if not got_duration:
                        dres = ipc.command("get_property", "duration")
                        if dres and dres.get("error") == "success" and isinstance(dres.get("data"), (int, float)):
                            if dres["data"] > 0:
                                ctl.length = float(dres["data"])
                                got_duration = True
                    pres = ipc.command("get_property", "time-pos")
                    if pres is None:
                        break
                    if _check_end_events():
                        break
                    if pres.get("error") == "success" and isinstance(pres.get("data"), (int, float)):
                        ctl.position = max(0.0, float(pres["data"]))
                        played_any = True
                except OSError:
                    break
                if cancel.wait(0.025):
                    self.close(owner=cancel)
                    return

            if cancel.is_set():
                self.close(owner=cancel)
                return
            if file_err is not None:
                raise RuntimeError(f"mpv no pudo reproducir {path.name}: {file_err}")
            if proc.poll() is not None:
                rc = proc.returncode
                self.close(owner=cancel)
                if not ctl.interrupt.is_set() and rc not in (0, 4, None) and not played_any:
                    raise RuntimeError(f"mpv terminó con error (código {rc}).")
                return
            if not finished_ok and not ctl.interrupt.is_set():
                # IPC se cortó inesperadamente: descartar el proceso para que el próximo trozo arranque limpio
                self.close(owner=cancel)
                return
            self._schedule_idle_close(cancel)


def default_backend():
    if os.name == "nt":
        from .win import MciBackend
        return MciBackend()
    if sys.platform.startswith("linux") and shutil.which("mpv"):
        return MpvBackend()
    return ExternalBackend()
