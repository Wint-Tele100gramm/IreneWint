# Минимальный клиент mpv через JSON IPC, без сторонних зависимостей.
# Linux: unix-сокет. Windows: именованный канал \\.\pipe\ruslana-mpv — в синхронном режиме Windows не даёт
# одновременно читать и писать, поэтому там всё делается под одной блокировкой, а события mpv
# (конец трека) забираются опросом раз в полсекунды.
# mpv запускается в режиме --idle при первой команде; на одной линии — всегда ровно один процесс mpv.

import collections
import json
import os
import socket
import subprocess
import threading
import time
import logging

logger = logging.getLogger(__name__)
IS_WIN = os.name == "nt"


class MpvPlayer:
    def __init__(self, socket_path=None, extra_args=None, on_event=None):
        self.socket_path = socket_path or (r"\\.\pipe\ruslana-mpv" if IS_WIN else "/tmp/ruslana-mpv.sock")
        self.extra_args = extra_args or []
        self.on_event = on_event
        self._proc = None
        self._sock = None
        self._lock = threading.Lock()
        self._start_lock = threading.RLock()   # две команды сразу не должны запустить два mpv
        self._req_id = 0
        self._pending = {}
        self._reader = None
        self.errors = collections.deque(maxlen=20)   # последние предупреждения и ошибки mpv (stderr)

    # ---------- процесс ----------
    def start(self):
        with self._start_lock:
            self._start()

    def _kill_strays(self):
        """Убить mpv с этим же сокетом: от прошлого запуска Русланы или потерявший связь. Два mpv, пишущих
        в один fifo snapserver, — это прерывания звука и лишние десятки мегабайт памяти."""
        if self._proc is not None and self._proc.poll() is None:
            self._proc.kill()
            try:
                self._proc.wait(3)
            except Exception:
                pass
        self._proc = None
        if IS_WIN:
            return
        mark = ("--input-ipc-server=" + self.socket_path).encode()
        for pid in os.listdir("/proc"):
            if not pid.isdigit() or int(pid) == os.getpid():
                continue
            try:
                with open(f"/proc/{pid}/cmdline", "rb") as f:
                    cmd = f.read().split(b"\0")
                if mark in cmd and any(os.path.basename(c) == b"mpv" for c in cmd[:2]):
                    os.kill(int(pid), 9)
                    logger.warning(f"Закрыл лишний mpv (pid {pid}) на {self.socket_path}")
            except (OSError, ValueError):
                pass

    def _start(self):
        if self._proc and self._proc.poll() is None and self._sock:
            return
        self._kill_strays()
        if not IS_WIN and os.path.exists(self.socket_path):
            try:
                os.remove(self.socket_path)
            except OSError:
                pass
        # сообщения mpv (не открылся адрес, нет звукового устройства…) — в журнал Русланы, без строки состояния
        args = ["mpv", "--idle=yes", "--no-video", "--ytdl=no", "--input-terminal=no", "--msg-level=all=warn,statusline=no",
                "--audio-display=no",
                "--input-ipc-server=" + self.socket_path, "--cache=yes",
                # память: без этих ограничений mpv держит до 50 МБ уже сыгранного эфира (радио часами — растёт)
                "--demuxer-max-bytes=8MiB", "--demuxer-max-back-bytes=512KiB"] + self.extra_args
        logger.info("Запуск mpv: " + " ".join(args))
        try:
            self._proc = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                          stderr=subprocess.PIPE)
            threading.Thread(target=self._stderr_loop, args=(self._proc,), daemon=True).start()
        except FileNotFoundError:
            raise RuntimeError("Не найден mpv: " + ("положите mpv.exe в папку mpv рядом с Русланой"
                                                   if IS_WIN else "sudo apt install mpv"))
        if IS_WIN:
            return self._start_windows()
        for _ in range(50):
            if os.path.exists(self.socket_path):
                try:
                    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                    s.connect(self.socket_path)
                    self._sock = s
                    break
                except OSError:
                    pass
            time.sleep(0.1)
        if not self._sock:
            raise RuntimeError("mpv не запустился (установлен ли пакет mpv?)")
        self._reader = threading.Thread(target=self._read_loop, daemon=True)
        self._reader.start()

    def _stderr_loop(self, proc):
        for raw in iter(proc.stderr.readline, b""):
            line = raw.decode("utf-8", "replace").strip()
            if line:
                self.errors.append((time.time(), line))
                logger.debug(f"mpv: {line}")

    def last_error(self, since=0.0):
        """Последнее сообщение mpv после момента since (time.time()) или ""."""
        for t, line in reversed(self.errors):
            if t >= since:
                return line
        return ""

    def _start_windows(self):
        for _ in range(50):
            try:
                self._sock = open(self.socket_path, "r+b", buffering=0)
                break
            except OSError:
                time.sleep(0.1)
        if not self._sock:
            raise RuntimeError("mpv не запустился")
        self._rbuf = b""
        self._reader = threading.Thread(target=self._poll_loop, daemon=True)
        self._reader.start()

    def _poll_loop(self):
        # события mpv приходят только когда мы читаем канал — опрашиваем его
        while self._sock is not None:
            time.sleep(0.5)
            try:
                self._win_command(["get_property", "idle-active"])
            except Exception:
                self._sock = None
                break

    def _win_command(self, args):
        with self._lock:
            self._req_id += 1
            rid = self._req_id
            self._sock.write(json.dumps({"command": list(args), "request_id": rid}).encode("utf-8") + b"\n")
            while True:
                while b"\n" not in self._rbuf:
                    chunk = self._sock.read(65536)
                    if not chunk:
                        raise OSError("mpv закрыл канал")
                    self._rbuf += chunk
                line, self._rbuf = self._rbuf.split(b"\n", 1)
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                if msg.get("request_id") == rid:
                    return msg
                if "event" in msg and self.on_event:
                    # обработчик — в отдельном потоке: он сам может звать mpv
                    threading.Thread(target=self.on_event, args=(msg,), daemon=True).start()

    def _read_loop(self):
        buf = b""
        sock = self._sock
        while True:
            try:
                chunk = sock.recv(65536)
            except OSError:
                break
            if not chunk:
                break
            buf += chunk
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                if "request_id" in msg and msg["request_id"] in self._pending:
                    holder = self._pending[msg["request_id"]]
                    holder["resp"] = msg
                    holder["ev"].set()
                elif "event" in msg and self.on_event:
                    try:
                        self.on_event(msg)
                    except Exception as e:
                        logger.exception(e)
        self._sock = None

    # ---------- команды ----------
    def command(self, *args, timeout=3.0):
        self.start()
        if IS_WIN:
            resp = self._win_command(args) or {}
            return resp.get("data")
        with self._lock:
            self._req_id += 1
            rid = self._req_id
            holder = {"ev": threading.Event(), "resp": None}
            self._pending[rid] = holder
            data = json.dumps({"command": list(args), "request_id": rid}).encode("utf-8") + b"\n"
            self._sock.sendall(data)
        holder["ev"].wait(timeout)
        self._pending.pop(rid, None)
        resp = holder["resp"] or {}
        if resp.get("error") not in (None, "success"):
            logger.debug(f"mpv {args}: {resp.get('error')}")
        return resp.get("data")

    def running(self):
        return self._proc is not None and self._proc.poll() is None

    def quit(self):
        """Закрыть mpv совсем (освободить память); следующая команда запустит его снова."""
        with self._start_lock:
            self._quit()

    def _quit(self):
        proc = self._proc
        if proc is None or proc.poll() is not None:
            return
        if self._sock:                       # без связи command() запустил бы mpv заново
            try:
                self.command("quit", timeout=1.0)
            except Exception:
                pass
        try:
            proc.wait(3)
        except Exception:
            proc.kill()
        self._proc = None
        logger.info("mpv закрыт — музыка на этой линии не играет")

    def get(self, prop, default=None):
        if not self.running():
            return default          # не запускать mpv ради вопроса «что играет»
        try:
            v = self.command("get_property", prop)
            return default if v is None else v
        except Exception:
            return default

    def set(self, prop, value):
        return self.command("set_property", prop, value)

    def load(self, url):
        self.command("loadfile", url, "replace")
        self.set("pause", False)

    def stop(self):
        self.command("stop")
