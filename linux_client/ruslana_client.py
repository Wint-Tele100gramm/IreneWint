#!/usr/bin/env python3
"""Консольный клиент Русланы для Linux (старые ТВ-приставки на Armbian, Raspberry Pi, любой компьютер).

Делает из приставки комнату — как клиент ESP32: слушает микрофон, отправляет речь на сервер Русланы,
играет ответы, а музыку получает через snapclient (мультирум). Нужен только Python 3.7+ и alsa-utils
(или PulseAudio/PipeWire) — никаких пакетов pip.

    python3 ruslana_client.py --setup          мастер настройки (сервер, комната, микрофон, динамик, слово, эхо)
    python3 ruslana_client.py                  работа (так запускает служба ruslana-client)
    python3 ruslana_client.py --devices        список микрофонов и динамиков
    python3 ruslana_client.py --test-mic       уровень микрофона 10 с
    python3 ruslana_client.py --test-speaker   короткий звук в динамик
    python3 ruslana_client.py --install-service   службы автозапуска (клиент и музыка)

Настройки — ~/.config/ruslana-client/config.json; микрофон (усиление, порог, пауза, слово активации)
меняется и из веб-интерфейса сервера, как у клиентов ESP32.

Протокол — как у прошивки ESP32 (описан в начале runva_rooms.py): hello → welcome, речь — PCM s16le 16 кГц
пакетами по 80 мс между {"type":"vad","state":"start"} и "end", ответ — tts_start/PCM/tts_end.
Слово активации — программа wake/ruslana_wake (та же модель microWakeWord, что на ESP32-S3; собирается
build_wake.sh). Эхо- и шумоподавление — модуль WebRTC в PipeWire или PulseAudio (настраивает --setup).
"""

import argparse
import array
import base64
import collections
import hashlib
import json
import math
import os
import platform
import random
import re
import shutil
import socket
import struct
import subprocess
import sys
import threading
import time
import warnings

with warnings.catch_warnings():
    warnings.simplefilter("ignore", DeprecationWarning)
    try:
        import audioop                  # быстрее на слабых процессорах; в Python 3.13 его нет — тогда считаем сами
    except ImportError:
        audioop = None

VERSION = "1.0"
HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
CONFIG = os.environ.get("RUSLANA_CLIENT_CONFIG") or os.path.expanduser("~/.config/ruslana-client/config.json")
WAKE_BIN = os.path.join(HERE, "wake", "ruslana_wake")

RATE = 16000
FRAME = 320                     # 20 мс
FRAMES_PER_PACKET = 4           # отправляем по 80 мс

# как в прошивке ESP32 (esp32_client/RuslanaClient/config.h)
VAD_START_RATIO = 3.0
VAD_START_FRAMES = 3
VAD_PREROLL_MS = 600
WAKE_KEEP_MS = 600              # после слова: звук после последней паузы за это время — уже команда
WAKE_KEEP_NOGAP_MS = 240        # паузы нет (говорят слитно) — столько последнего звука
VAD_MAX_MS = 12000
MIC_MUTE_AFTER_TTS = 0.35
WAKE_LISTEN = 6.0
AGC_TARGET = 2500
AGC_STEP_MAX_DB = 3.0
AGC_MIN_DB = 6
AGC_NOISE_MAX = 400
AGC_CLIP_LEVEL = 15000
AGC_CLIP_FRAMES = 10
DUCK = 0.2                      # громкость музыки, пока Руслана слушает и отвечает

DEFAULTS = {
    "server": "", "port": 8765, "token": "",
    "room": "", "name": "",
    "backend": "",              # "pulse" (PulseAudio/PipeWire) или "alsa"; "" — определить самому
    "mic": "", "speaker": "",   # "" — устройство по умолчанию
    "volume": 70,               # громкость голоса Русланы
    "gain": 0.0, "vad": 250, "hang": 1000, "agc": True, "agc_max": 30,
    "wake": True, "wake_cut": 85,   # слово активации (если собрано wake/ruslana_wake)
    "snap": True,               # музыка через snapclient (служба ruslana-client-snap)
    "aec": False,               # эхоподавление включено мастером настройки (только pulse)
}


def log(msg):
    sys.stdout.write(time.strftime("%H:%M:%S ") + msg + "\n")   # одной записью: строки потоков не слипаются
    sys.stdout.flush()


def load_config():
    cfg = dict(DEFAULTS)
    try:
        with open(CONFIG, encoding="utf-8") as f:
            cfg.update(json.load(f))
    except FileNotFoundError:
        pass
    except ValueError as e:
        log(f"!! {CONFIG} испорчен ({e}) — беру настройки по умолчанию")
    if not cfg["backend"]:
        cfg["backend"] = "pulse" if pulse_available() else "alsa"
    return cfg


def save_config(cfg):
    os.makedirs(os.path.dirname(CONFIG), exist_ok=True)
    tmp = CONFIG + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({k: cfg[k] for k in DEFAULTS if k in cfg}, f, ensure_ascii=False, indent=4)
    os.chmod(tmp, 0o600)            # там ключ клиентов
    os.replace(tmp, CONFIG)


def run(cmd, timeout=10):
    try:
        return subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=timeout,
                              universal_newlines=True).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def pulse_available():
    return bool(shutil.which("pactl") and shutil.which("pacat") and "Server Name" in run(["pactl", "info"], 5))


# ------------------------------------------------------------------ звук

def pulse_devices(kind):
    """[(имя, описание)] источников ("sources") или выходов ("sinks") PulseAudio/PipeWire."""
    out, name = [], None
    for line in run(["pactl", "list", kind]).splitlines():
        line = line.strip()
        if line.startswith("Name:") or line.startswith("Имя:"):
            name = line.split(":", 1)[1].strip()
        elif (line.startswith("Description:") or line.startswith("Описание:")) and name:
            if not name.endswith(".monitor"):
                out.append((name, line.split(":", 1)[1].strip()))
            name = None
    return out


def alsa_devices(capture):
    """[(устройство, описание)] звуковых карт ALSA. default:CARD=… — с общим доступом (dmix/dsnoop): музыка
    snapclient и голос Русланы играют одновременно."""
    out = []
    for line in run(["arecord" if capture else "aplay", "-l"]).splitlines():
        m = re.match(r"(?:card|карта) (\d+): (\S+) \[(.*?)\], (?:device|устройство) (\d+): .*?\[(.*?)\]", line)
        if not m:
            continue
        card, cid, cname, dev, dname = m.groups()
        desc = f"{cname} — {dname}" if dname.strip() else f"{cname} (устройство {dev})"
        if dev == "0":
            out.append((f"default:CARD={cid}", desc))
        out.append((f"plughw:CARD={cid},DEV={dev}", desc + " (без общего доступа)"))
    return out


def list_devices(cfg, capture):
    if cfg["backend"] == "pulse":
        return pulse_devices("sources" if capture else "sinks")
    return alsa_devices(capture)


def capture_cmd(cfg):
    if cfg["backend"] == "pulse":
        cmd = ["parec", "--raw", "--format=s16le", f"--rate={RATE}", "--channels=1", "--latency-msec=40",
               "--client-name=Руслана", "--stream-name=Микрофон"]
        if cfg["mic"]:
            cmd.append("--device=" + cfg["mic"])
        return cmd
    cmd = ["arecord", "-q", "-t", "raw", "-f", "S16_LE", "-r", str(RATE), "-c", "1", "--buffer-time=200000"]
    if cfg["mic"]:
        cmd += ["-D", cfg["mic"]]
    return cmd


def playback_cmd(cfg, rate):
    if cfg["backend"] == "pulse":
        cmd = ["pacat", "--raw", "--format=s16le", f"--rate={rate}", "--channels=1", "--client-name=Руслана",
               "--stream-name=Голос", "--property=media.role=phone"]
        if cfg["speaker"]:
            cmd.append("--device=" + cfg["speaker"])
        return cmd
    cmd = ["aplay", "-q", "-t", "raw", "-f", "S16_LE", "-r", str(rate), "-c", "1"]
    if cfg["speaker"]:
        cmd += ["-D", cfg["speaker"]]
    return cmd


def scale(pcm, k):
    """Умножить звук на k (громкость, усиление) с ограничением. Возвращает (bytes, сколько отсчётов в перегрузе)."""
    if audioop:
        out = audioop.mul(pcm, 2, k) if k != 1.0 else pcm
        return out, (5 if audioop.max(out, 2) >= 32000 else 0)
    a = array.array("h")
    a.frombytes(pcm)
    if sys.byteorder == "big":
        a.byteswap()
    if k != 1.0:
        a = array.array("h", [max(-32768, min(32767, int(x * k))) for x in a])
    clipped = sum(1 for x in a if x > 32000 or x < -32000)
    if sys.byteorder == "big":
        a.byteswap()
    return a.tobytes(), clipped


def rms(pcm):
    if audioop:
        return float(audioop.rms(pcm, 2))
    a = array.array("h")
    a.frombytes(pcm)
    if sys.byteorder == "big":
        a.byteswap()
    return math.sqrt(sum(x * x for x in a) / max(1, len(a)))


class Ducker:
    """Приглушает музыку snapclient (PulseAudio/PipeWire), пока Руслана слушает и отвечает — как ESP32."""

    def __init__(self, enabled):
        self.enabled = enabled and bool(shutil.which("pactl"))
        self.want = False
        self.state = False
        if self.enabled:
            threading.Thread(target=self._loop, daemon=True).start()

    def _inputs(self):
        ids, cur = [], None
        for line in run(["pactl", "list", "sink-inputs"], 3).splitlines():
            line = line.strip()
            m = re.match(r"(?:Sink Input|Вход аудиоприёмника) #(\d+)", line)
            if m:
                cur = m.group(1)
            elif cur and "application.process.binary" in line and "snapclient" in line:
                ids.append(cur)
        return ids

    def _loop(self):
        while True:
            time.sleep(0.15)
            if self.want != self.state:
                self.state = self.want
                vol = f"{int(DUCK * 100)}%" if self.state else "100%"
                for i in self._inputs():
                    run(["pactl", "set-sink-input-volume", i, vol], 3)


# ------------------------------------------------------------------ WebSocket (без сторонних пакетов)

class WebSocket:
    def __init__(self, host, port, path="/", timeout=10):
        self.sock = socket.create_connection((host, port), timeout=timeout)
        key = base64.b64encode(os.urandom(16)).decode()
        req = (f"GET {path} HTTP/1.1\r\nHost: {host}:{port}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
               f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\nUser-Agent: ruslana-linux/{VERSION}\r\n\r\n")
        self.sock.sendall(req.encode())
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = self.sock.recv(1024)
            if not chunk:
                raise ConnectionError("сервер закрыл соединение")
            head += chunk
            if len(head) > 16384:
                raise ConnectionError("неверный ответ сервера")
        head, self.buf = head.split(b"\r\n\r\n", 1)
        status = head.split(b"\r\n")[0].decode(errors="replace")
        if " 101" not in status:
            raise ConnectionError(f"сервер ответил «{status}» — это точно сервер Русланы и порт 8765?")
        accept = base64.b64encode(hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest())
        if accept not in head:
            raise ConnectionError("неверное подтверждение WebSocket")
        self.lock = threading.Lock()
        self.sock.settimeout(60)        # сервер пингует каждые 20 с: тишина 60 с — связь пропала

    def _send(self, op, data):
        n = len(data)
        if n < 126:
            hdr = struct.pack("!BB", 0x80 | op, 0x80 | n)
        elif n < 65536:
            hdr = struct.pack("!BBH", 0x80 | op, 0x80 | 126, n)
        else:
            hdr = struct.pack("!BBQ", 0x80 | op, 0x80 | 127, n)
        mask = os.urandom(4)
        a = bytearray(data)
        m = (mask * (n // 4 + 1))[:n]
        masked = (int.from_bytes(a, "big") ^ int.from_bytes(m, "big")).to_bytes(n, "big") if n else b""
        with self.lock:
            self.sock.sendall(hdr + mask + masked)

    def send_text(self, obj):
        self._send(1, json.dumps(obj, ensure_ascii=False).encode())

    def send_binary(self, data):
        self._send(2, data)

    def _read(self, n):
        while len(self.buf) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise ConnectionError("соединение закрыто")
            self.buf += chunk
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def recv(self):
        """(тип, данные): 1 — текст, 2 — двоичные. Пинги отвечаются сами."""
        msg, op0 = b"", None
        while True:
            b1, b2 = self._read(2)
            fin, op, n = b1 & 0x80, b1 & 0x0F, b2 & 0x7F
            if n == 126:
                n = struct.unpack("!H", self._read(2))[0]
            elif n == 127:
                n = struct.unpack("!Q", self._read(8))[0]
            mask = self._read(4) if b2 & 0x80 else None
            data = self._read(n)
            if mask:
                data = bytes(c ^ mask[i % 4] for i, c in enumerate(data))
            if op == 9:
                self._send(10, data)
                continue
            if op == 10:
                continue
            if op == 8:
                raise ConnectionError("сервер закрыл соединение")
            if op in (1, 2):
                op0, msg = op, data
            else:
                msg += data
            if fin:
                return op0, msg

    def close(self):
        try:
            self._send(8, b"")
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass


# ------------------------------------------------------------------ слово активации

class Wake:
    """Процесс wake/ruslana_wake: получает звук, сообщает о слове."""

    def __init__(self, cutoff):
        self.ready = False
        self.word = ""
        self.hit = False
        self.proc = None
        self.cutoff = cutoff
        if os.access(WAKE_BIN, os.X_OK):
            self.start()

    def start(self):
        self.stop()
        try:
            self.proc = subprocess.Popen([WAKE_BIN, "-c", str(self.cutoff)], stdin=subprocess.PIPE,
                                         stdout=subprocess.PIPE, universal_newlines=False)
        except OSError as e:
            log(f"!! Слово активации не запустилось: {e}")
            return
        line = self.proc.stdout.readline().decode("utf-8", "replace").split()
        if not line or line[0] != "READY":
            log(f"!! Слово активации: {' '.join(line[1:]) or 'программа не ответила'}")
            self.proc = None
            return
        self.word, self.ready = line[1], True
        threading.Thread(target=self._reader, args=(self.proc,), daemon=True).start()

    def _reader(self, proc):
        for raw in proc.stdout:
            p = raw.decode("utf-8", "replace").split()
            if p and p[0] == "WAKE":
                self.hit = True
            elif p and p[0] == "PEAK" and float(p[1]) >= self.cutoff / 2:
                # модель подходила близко к слову: помогает подобрать порог (тишину не пишем)
                log(f"Слово активации: максимум {p[1]}% при пороге {self.cutoff}%, модель {p[2]} мс")

    def feed(self, pcm):
        if self.proc is None:
            return
        try:
            self.proc.stdin.write(pcm)
            self.proc.stdin.flush()
        except (BrokenPipeError, OSError):
            log("!! Программа слова активации завершилась — перезапускаю")
            self.start()

    def set_cutoff(self, cut):
        if cut != self.cutoff:
            self.cutoff = cut
            if self.ready:
                self.start()

    def stop(self):
        if self.proc:
            try:
                self.proc.kill()
            except OSError:
                pass
        self.proc = None


# ------------------------------------------------------------------ клиент

class Client:
    def __init__(self, cfg):
        self.cfg = cfg
        self.ws = None
        self.connected = False
        self.gain_db = float(cfg["gain"])
        self.noise = 150.0
        self.preroll = collections.deque(maxlen=VAD_PREROLL_MS // 20)
        self.loud = 0
        self.in_speech = False
        self.packet = []
        self.speech_ms = self.silence_ms = 0
        self.level_sum = self.level_n = self.voiced_sum = self.voiced_n = self.clip_frames = 0
        self.wake_heard = False
        self.wake_until = 0.0
        self.wake_after_play = False
        self.playing = False
        self.play_end = 0.0
        self.player = None
        self.player_rate = 0
        self.play_gen = 0               # номер ответа: доигрывание старого не закроет плеер нового
        self.meter_on = False
        self.meter_peak = 0.0
        self.meter_at = 0.0
        self.last_noise_log = time.time()
        self.wake = Wake(int(cfg["wake_cut"]))
        self.ducker = Ducker(cfg["snap"] and cfg["backend"] == "pulse")
        self.lock = threading.Lock()

    # ---- что умеет клиент и его настройки (для веб-интерфейса сервера)
    def wake_mode(self):
        return self.wake.ready and bool(self.cfg["wake"])

    def mic_state(self):
        d = {"gain": round(self.gain_db, 1), "vad": self.cfg["vad"], "hang": self.cfg["hang"],
             "agc": bool(self.cfg["agc"]), "agc_max": self.cfg["agc_max"]}
        if self.wake.ready:
            d.update(wake=bool(self.cfg["wake"]), wake_cut=self.wake.cutoff, wake_word=self.wake.word)
        return d

    def hello(self):
        caps = ["config", "meter", "agc"]
        if self.cfg["snap"]:
            caps.append("snap")         # музыка — через snapclient (ID = id комнаты)
        if self.wake.ready:
            caps.append("wake")
        d = {"type": "hello", "room": self.cfg["room"], "name": self.cfg["name"] or self.cfg["room"],
             "token": self.cfg["token"], "rate": RATE, "fw": "linux-" + VERSION + ("-wake" if self.wake.ready else ""),
             "volume": int(self.cfg["volume"]), "chip": f"Linux {platform.machine()}", "mics": 1, "caps": caps,
             "reset": "запуск программы", "aec": bool(self.cfg["aec"])}
        d.update(self.mic_state())
        return d

    def send(self, obj):
        ws = self.ws
        if ws and self.connected:
            try:
                ws.send_text(obj)
            except OSError:
                pass

    # ---- связь с сервером
    def net_loop(self):
        delay = 3
        while True:
            try:
                host = self.cfg["server"]
                log(f"Подключаюсь к ws://{host}:{self.cfg['port']}/ (комната {self.cfg['name']}, {self.cfg['room']})")
                ws = WebSocket(host, int(self.cfg["port"]))
                ws.send_text(self.hello())
                self.ws, self.connected, delay = ws, True, 3
                while True:
                    op, data = ws.recv()
                    if op == 1:
                        self.on_text(json.loads(data.decode("utf-8", "replace")))
                    elif op == 2:
                        self.on_audio(data)
            except (OSError, ValueError, ConnectionError) as e:
                if self.connected:
                    log(f"Отключено от сервера: {e}")
                else:
                    log(f"Нет связи с сервером: {e}")
            self.connected = False
            self.meter_on = False
            self.in_speech = False
            if self.ws:
                self.ws.close()
                self.ws = None
            self.finish_playback()
            time.sleep(delay + random.random())
            delay = min(delay * 2, 30)

    def on_text(self, msg):
        t = msg.get("type")
        if t == "welcome":
            log(f"Подключено: комната «{msg.get('name') or self.cfg['name']}», громкость голоса {msg.get('volume')}")
        elif t == "tts_start":
            self.start_playback(int(msg.get("rate") or 22050))
        elif t == "tts_end":
            self.finish_playback()
        elif t == "wake":
            if self.wake_mode() and self.playing:
                self.wake_after_play = True
            self.wake_until = time.time() + WAKE_LISTEN
        elif t == "idle":
            self.wake_until = 0
            self.wake_after_play = False
        elif t == "volume":
            self.cfg["volume"] = max(0, min(100, int(msg.get("value", self.cfg["volume"]))))
            save_config(self.cfg)
            log(f"Громкость голоса {self.cfg['volume']}")
        elif t == "config":
            self.apply_config(msg)
        elif t == "meter":
            self.meter_on = bool(msg.get("enable"))
        elif t == "error":
            log(f"Ошибка от сервера: {msg.get('message')}")

    def apply_config(self, msg):
        c = self.cfg
        if isinstance(msg.get("gain"), (int, float)):
            self.set_gain(float(msg["gain"]))
        if isinstance(msg.get("vad"), int):
            c["vad"] = max(30, min(5000, msg["vad"]))
        if isinstance(msg.get("hang"), int):
            c["hang"] = max(300, min(3000, msg["hang"]))
        if isinstance(msg.get("agc"), bool):
            c["agc"] = msg["agc"]
        if isinstance(msg.get("agc_max"), int):
            c["agc_max"] = max(0, min(30, msg["agc_max"]))
        if isinstance(msg.get("wake"), bool):
            c["wake"] = msg["wake"]
        if isinstance(msg.get("wake_cut"), int):
            c["wake_cut"] = max(30, min(99, msg["wake_cut"]))
            self.wake.set_cutoff(c["wake_cut"])
        if c["agc"] and self.gain_db > c["agc_max"]:
            self.set_gain(c["agc_max"])
        c["gain"] = round(self.gain_db, 1)
        save_config(c)
        log(f"Настройки с сервера: усиление {self.gain_db:.1f} дБ{' (авто)' if c['agc'] else ''}, порог {c['vad']}, "
            f"пауза {c['hang']} мс" + (f", слово {'вкл' if c['wake'] else 'выкл'} ({self.wake.cutoff}%)"
                                         if self.wake.ready else ""))
        self.send(dict(type="state", **self.mic_state()))

    def set_gain(self, db):
        self.gain_db = max(0.0, min(30.0, float(db)))

    # ---- ответ Русланы
    def start_playback(self, rate):
        with self.lock:
            self.play_gen += 1
            if self.player and self.player_rate != rate:
                self._close_player()
            if not self.player:
                try:
                    self.player = subprocess.Popen(playback_cmd(self.cfg, rate), stdin=subprocess.PIPE)
                    self.player_rate = rate
                except OSError as e:
                    log(f"!! Не запустился вывод звука: {e}")
                    self.player = None
            self.playing = True
            self.ducker.want = True

    def on_audio(self, data):
        p = self.player
        if not p:
            return
        v = int(self.cfg["volume"])
        pcm, _ = scale(data, (v * v) / 10000.0)
        try:
            p.stdin.write(pcm)
        except (BrokenPipeError, OSError, ValueError):
            log("!! Вывод звука завершился — проверьте динамик (--test-speaker)")
            with self.lock:
                self.player = None

    def _close_player(self):
        p, self.player = self.player, None
        if p:
            try:
                p.stdin.close()
                p.wait(30)              # доигрывает буфер
            except (OSError, subprocess.SubprocessError):
                p.kill()

    def finish_playback(self):
        gen = self.play_gen

        def done():
            with self.lock:
                if gen != self.play_gen:
                    return              # уже начался следующий ответ
                self._close_player()
                self.playing = False
                self.play_end = time.time()
                if self.wake_after_play:
                    self.wake_after_play = False
                    self.wake_until = time.time() + WAKE_LISTEN
        threading.Thread(target=done, daemon=True).start()

    # ---- микрофон
    def mic_loop(self):
        while True:
            cmd = capture_cmd(self.cfg)
            log("Микрофон: " + (self.cfg["mic"] or "по умолчанию") + f" ({self.cfg['backend']})")
            try:
                proc = subprocess.Popen(cmd, stdout=subprocess.PIPE)
            except OSError as e:
                log(f"!! Не запустилась запись: {e}")
                time.sleep(10)
                continue
            frame_bytes = FRAME * 2
            while True:
                data = proc.stdout.read(frame_bytes)
                if not data or len(data) < frame_bytes:
                    break
                self.process(data)
            proc.kill()
            log("!! Запись с микрофона прервалась — перезапуск через 3 с (проверьте --test-mic)")
            time.sleep(3)

    def process(self, raw):
        now = time.time()
        frame, clipped = scale(raw, 10 ** (self.gain_db / 20.0))
        level = rms(frame)
        muted = self.playing or now - self.play_end < MIC_MUTE_AFTER_TTS
        if not muted and level > self.meter_peak:
            self.meter_peak = level
        if self.meter_on and now - self.meter_at >= 0.1:
            self.meter_at = now
            self.send({"type": "meter", "level": int(self.meter_peak), "noise": int(self.noise),
                       "gain": round(self.gain_db, 1), "speech": self.in_speech})
            self.meter_peak = 0
        listening_now = self.in_speech or now < self.wake_until
        self.ducker.want = self.playing or listening_now
        # пока звучит ответ (и чуть после) — не слушаем, иначе Руслана услышит саму себя
        if muted:
            if self.in_speech:
                self.end_speech()
            self.preroll.clear()
            return
        if not self.connected:
            return

        if self.wake_mode() and not self.in_speech and now >= self.wake_until:
            self.wake.feed(frame)
            if self.wake.hit:
                self.wake.hit = False
                self.wake_until = now + WAKE_LISTEN
                self.keep_after_wake(frame, level)
                self.send({"type": "wake_word"})
                return

        if not self.in_speech:
            if now - self.last_noise_log > 600:
                self.last_noise_log = now
                log(f"Тишина: шум {self.noise:.0f}, речь начнётся с уровня "
                    f"{max(self.noise * VAD_START_RATIO, self.cfg['vad']):.0f}, усиление {self.gain_db:.1f} дБ")
            if level < self.noise * 2 or self.noise < 50:
                self.noise = 0.97 * self.noise + 0.03 * level
            self.noise = max(self.noise, 30.0)
            self.preroll.append((frame, level))
            threshold = max(self.noise * VAD_START_RATIO, self.cfg["vad"])
            self.loud = self.loud + 1 if level > threshold else 0
            listening = not self.wake_mode() or now < self.wake_until
            if self.loud >= VAD_START_FRAMES and listening:
                self.in_speech = True
                self.wake_heard = self.wake_mode()
                self.speech_ms = self.silence_ms = 0
                self.level_sum = self.level_n = self.voiced_sum = self.voiced_n = self.clip_frames = 0
                self.packet = []
                vad = {"type": "vad", "state": "start"}
                if self.wake_heard:
                    vad["wake"] = True
                self.send(vad)
                for f, _ in self.preroll:
                    self.queue(f)
                self.preroll.clear()
            return

        self.queue(frame)
        self.speech_ms += 20
        self.level_sum += level
        self.level_n += 1
        if clipped > 4:
            self.clip_frames += 1
        if level < max(self.noise * 2, self.cfg["vad"] * 0.6):
            self.silence_ms += 20
        else:
            self.silence_ms = 0
            self.voiced_sum += level
            self.voiced_n += 1
        hang = self.cfg["hang"] * (2 if (not self.wake_mode() and now < self.wake_until) else 1)
        if self.silence_ms >= hang or self.speech_ms >= VAD_MAX_MS:
            self.end_speech()

    def keep_after_wake(self, frame, level):
        """Само слово на сервер не уходит, но сказанное сразу после него (пока модель решала, 0,1–0,4 с) — да:
        в предзаписи остаётся звук после последней паузы (≥ 40 мс тише порога речи)."""
        self.preroll.append((frame, level))
        thr = max(self.noise * VAD_START_RATIO, self.cfg["vad"])
        recent = list(self.preroll)[::-1]            # от свежего кадра к старым
        keep = min(len(recent), WAKE_KEEP_NOGAP_MS // 20)
        quiet = loud = 0
        trailing = True
        for k, (_, lv) in enumerate(recent[:WAKE_KEEP_MS // 20]):
            if trailing and lv > thr:
                loud += 1
            else:
                trailing = False
            if lv < thr * 0.6:
                quiet += 1
                if quiet >= 2:
                    keep = k
                    break
            else:
                quiet = 0
        kept = recent[:keep][::-1]
        self.preroll.clear()
        self.preroll.extend(kept)
        self.loud = min(loud, VAD_START_FRAMES - 1)  # говорят прямо сейчас — речь начнётся со следующего кадра
        log(f"Слово «{self.wake.word}» — слушаю команду (сохранено {keep * 20} мс после слова)")

    def queue(self, frame):
        self.packet.append(frame)
        if len(self.packet) >= FRAMES_PER_PACKET:
            self.flush()

    def flush(self):
        if self.packet and self.ws and self.connected:
            try:
                self.ws.send_binary(b"".join(self.packet))
            except OSError:
                pass
        self.packet = []

    def end_speech(self):
        self.flush()
        level = int(self.level_sum / self.level_n) if self.level_n else 0
        self.send({"type": "vad", "state": "end", "level": level})
        self.in_speech = False
        self.loud = 0
        if self.wake_mode():
            self.wake_until = 0
        if self.cfg["agc"]:
            self.agc()

    def agc(self):
        """Автоусиление по каждой фразе — как в прошивке: речь к уровню ~2500, шум не выше 400."""
        before = self.gain_db
        voiced = self.voiced_sum / self.voiced_n if self.voiced_n else 0
        if self.clip_frames >= AGC_CLIP_FRAMES or voiced > AGC_CLIP_LEVEL:
            target = before - AGC_STEP_MAX_DB
        elif self.voiced_n >= 10 and voiced > 0:
            step = 20 * math.log10(AGC_TARGET / voiced)
            target = before + max(-AGC_STEP_MAX_DB, min(AGC_STEP_MAX_DB, step))
        else:
            return
        ceil = before + 20 * math.log10(AGC_NOISE_MAX / max(self.noise, 1.0))
        target = max(AGC_MIN_DB, min(target, ceil, float(self.cfg["agc_max"])))
        if abs(target - before) < 0.5:
            return
        self.set_gain(target)
        self.noise *= 10 ** ((self.gain_db - before) / 20)
        log(f"Автоусиление: речь {voiced:.0f}, усиление {before:.1f} → {self.gain_db:.1f} дБ")
        self.cfg["gain"] = round(self.gain_db, 1)
        save_config(self.cfg)
        self.send(dict(type="state", **self.mic_state()))

    def run(self):
        log(f"Клиент Русланы для Linux {VERSION}")
        if self.wake.ready:
            log(f"Слово активации «{self.wake.word}» (порог {self.wake.cutoff}%)" +
                ("" if self.cfg["wake"] else " — выключено в настройках, вся речь идёт на сервер"))
        elif os.path.exists(WAKE_BIN):
            log("!! Слово активации не запустилось — вся речь идёт на сервер")
        else:
            log("Слово активации не собрано (linux_client/build_wake.sh) — вся речь идёт на сервер")
        threading.Thread(target=self.net_loop, daemon=True).start()
        self.mic_loop()


# ------------------------------------------------------------------ проверки и мастер настройки

def test_mic(cfg, seconds=10, quiet=False):
    proc = subprocess.Popen(capture_cmd(cfg), stdout=subprocess.PIPE)
    peak_all, t_end = 0.0, time.time() + seconds
    k = 10 ** (float(cfg["gain"]) / 20.0)
    try:
        while time.time() < t_end:
            peak = 0.0
            for _ in range(10):                  # 0,2 с
                data = proc.stdout.read(FRAME * 2)
                if not data:
                    print("!! Микрофон не отдаёт звук — неверное устройство?")
                    return 0
                peak = max(peak, rms(scale(data, k)[0]))
            peak_all = max(peak_all, peak)
            if not quiet:
                bar = "#" * min(50, int(peak / 100))
                print(f"\r  {int(peak):5d} {bar:<50}", end="", flush=True)
    finally:
        proc.kill()
    print()
    return peak_all


def test_speaker(cfg):
    rate = 22050
    tone = array.array("h", [int(8000 * math.sin(2 * math.pi * f * i / rate) * min(1, i / 400, (rate * 0.25 - i) / 400))
                             for f in (660, 880) for i in range(int(rate * 0.25))])
    if sys.byteorder == "big":
        tone.byteswap()
    try:
        p = subprocess.Popen(playback_cmd(cfg, rate), stdin=subprocess.PIPE)
        p.communicate(tone.tobytes(), timeout=10)
        return p.returncode == 0
    except (OSError, subprocess.SubprocessError) as e:
        print(f"!! {e}")
        return False


def ask(prompt, default=""):
    s = input(f"{prompt}" + (f" [{default}]" if default != "" else "") + ": ").strip()
    return s or str(default)


def ask_yes(prompt, default=True):
    s = input(f"{prompt} [{'Д/н' if default else 'д/Н'}]: ").strip().lower()
    return default if not s else s[0] in "дyд"


def choose(title, items, current):
    print(f"\n{title}:")
    print("  0. по умолчанию")
    for i, (name, desc) in enumerate(items, 1):
        mark = "  ← сейчас" if name == current else ""
        print(f"  {i}. {desc}  [{name}]{mark}")
    cur = next((str(i) for i, (n, _) in enumerate(items, 1) if n == current), "0")
    while True:
        s = ask("Номер или имя устройства", cur)
        if s.isdigit() and int(s) <= len(items):
            return items[int(s) - 1][0] if int(s) else ""
        if not s.isdigit():
            return s


TRANSLIT = dict(zip("абвгдеёжзийклмнопрстуфхцчшщъыьэюя",
                    "a b v g d e e zh z i y k l m n o p r s t u f h ts ch sh sch _ y _ e yu ya".split()))


def room_id(name):
    s = "".join(TRANSLIT.get(c, c) for c in name.lower())
    return re.sub(r"[^a-z0-9]+", "_", s).strip("_") or "room"


AEC_PW = os.path.expanduser("~/.config/pipewire/pipewire.conf.d/50-ruslana-aec.conf")
AEC_PA = os.path.expanduser("~/.config/pulse/default.pa")
PA_BEGIN, PA_END = "### ruslana-aec begin", "### ruslana-aec end"


def is_pipewire():
    return "PipeWire" in run(["pactl", "info"], 5)


def aec_off():
    changed = False
    if os.path.exists(AEC_PW):
        os.remove(AEC_PW)
        changed = True
    if os.path.exists(AEC_PA):
        txt = open(AEC_PA, encoding="utf-8").read()
        if PA_BEGIN in txt:
            txt = re.sub(re.escape(PA_BEGIN) + r".*?" + re.escape(PA_END) + r"\n?", "", txt, flags=re.S)
            if txt.strip() == ".include /etc/pulse/default.pa":
                os.remove(AEC_PA)
            else:
                open(AEC_PA, "w", encoding="utf-8").write(txt)
            changed = True
    return changed


def restart_sound():
    if is_pipewire() or os.path.exists(AEC_PW):
        run(["systemctl", "--user", "restart", "pipewire", "pipewire-pulse", "wireplumber"], 30)
    else:
        run(["systemctl", "--user", "restart", "pulseaudio"], 30) or run(["pulseaudio", "-k"], 10)
    for _ in range(20):
        time.sleep(0.5)
        if pulse_available():
            break
    time.sleep(1.5)


def aec_on(mic, speaker):
    """Эхо- и шумоподавление WebRTC между выбранными микрофоном и динамиком. True — получилось."""
    aec_off()
    if is_pipewire():
        tpl = open(os.path.join(REPO, "scripts", "rk3528", "50-ruslana-aec.conf"), encoding="utf-8").read()
        tpl = tpl.replace("capture.props = { ", "capture.props = { " + (f'target.object = "{mic}" ' if mic else ""))
        tpl = tpl.replace("playback.props = { ", "playback.props = { " + (f'target.object = "{speaker}" ' if speaker else ""))
        os.makedirs(os.path.dirname(AEC_PW), exist_ok=True)
        open(AEC_PW, "w", encoding="utf-8").write(tpl)
    else:
        args = ['aec_method=webrtc',
                'aec_args="analog_gain_control=0 digital_gain_control=1 noise_suppression=1 high_pass_filter=1 '
                'extended_filter=1"', "source_name=ruslana_aec_source", "sink_name=ruslana_aec_sink"]
        if mic:
            args.append("source_master=" + mic)
        if speaker:
            args.append("sink_master=" + speaker)
        txt = open(AEC_PA, encoding="utf-8").read() if os.path.exists(AEC_PA) else ".include /etc/pulse/default.pa\n"
        txt += (f"{PA_BEGIN}\n.nofail\nload-module module-echo-cancel {' '.join(args)}\n"
                f"set-default-sink ruslana_aec_sink\nset-default-source ruslana_aec_source\n.fail\n{PA_END}\n")
        os.makedirs(os.path.dirname(AEC_PA), exist_ok=True)
        open(AEC_PA, "w", encoding="utf-8").write(txt)
    restart_sound()
    if not any(n == "ruslana_aec_sink" for n, _ in pulse_devices("sinks")):
        aec_off()
        restart_sound()
        return False
    run(["pactl", "set-default-sink", "ruslana_aec_sink"])
    run(["pactl", "set-default-source", "ruslana_aec_source"])
    return True


def setup(cfg):
    print("Настройка клиента Русланы (Enter — оставить как есть)\n")
    cfg["server"] = ask("Адрес сервера Русланы (IP приставки с сервером)", cfg["server"])
    cfg["port"] = int(ask("Порт", cfg["port"]))
    cfg["token"] = ask("Ключ клиентов (из веб-интерфейса или конца установки сервера)", cfg["token"])
    old_name = cfg["name"]
    cfg["name"] = ask("Название комнаты — как зона в Home Assistant", cfg["name"] or "Гостиная")
    # ID по умолчанию — из названия; если ID был выведен из прежнего названия — из нового
    keep = cfg["room"] and cfg["room"] != room_id(old_name or "")
    cfg["room"] = ask("ID комнаты латиницей", cfg["room"] if keep else room_id(cfg["name"]))

    if pulse_available():
        print("\nЗвук: найден " + ("PipeWire" if is_pipewire() else "PulseAudio") +
              " — эхоподавление и общий доступ к динамику есть.")
        cfg["backend"] = "pulse"
    else:
        print("\nЗвук: PulseAudio/PipeWire не запущен — работаю напрямую с ALSA (без эхоподавления).")
        cfg["backend"] = "alsa"
    if cfg["aec"] and cfg["backend"] == "pulse":
        print("Сейчас включено эхоподавление; для выбора устройств временно выключаю его.")
        aec_off()
        restart_sound()
        cfg["aec"] = False
        if cfg["mic"] == "ruslana_aec_source":
            cfg["mic"] = ""
        if cfg["speaker"] == "ruslana_aec_sink":
            cfg["speaker"] = ""

    while True:
        cfg["mic"] = choose("Микрофоны", list_devices(cfg, True), cfg["mic"])
        print("Скажите что-нибудь — 5 секунд, уровень речи должен быть 1000–5000:")
        peak = test_mic(cfg, 5)
        if peak > 300 or not ask_yes(f"Максимум {int(peak)} — тихо. Выбрать другой микрофон?"):
            break
    while True:
        cfg["speaker"] = choose("Динамики", list_devices(cfg, False), cfg["speaker"])
        test_speaker(cfg)
        if ask_yes("Слышен короткий звук?"):
            break

    if cfg["backend"] == "pulse":
        if ask_yes("\nВключить эхо- и шумоподавление (WebRTC)? Руслана будет слышать команды поверх музыки",
                   True):
            print("Включаю...")
            if aec_on(cfg["mic"], cfg["speaker"]):
                cfg["aec"] = True
                cfg["mic"], cfg["speaker"] = "ruslana_aec_source", "ruslana_aec_sink"
                cfg["agc"] = False           # громкость выравнивает WebRTC
                print("Эхоподавление включено.")
            else:
                print("!! Модуль эхоподавления не загрузился. PipeWire: sudo apt install libspa-0.2-modules;\n"
                      "   PulseAudio: нужна сборка с webrtc (пакет pulseaudio из Debian её содержит).")
    if os.access(WAKE_BIN, os.X_OK):
        cfg["wake"] = ask_yes("\nСлушать слово «Руслана» здесь, на приставке (на сервер уйдёт только команда)?",
                              bool(cfg["wake"]))
    else:
        print("\nСлово активации не собрано: вся речь будет уходить на сервер. Собрать: bash linux_client/build_wake.sh")
    cfg["snap"] = bool(shutil.which("snapclient")) and ask_yes("Играть здесь музыку и радио (мультирум)?", cfg["snap"])
    save_config(cfg)
    print(f"\nНастройки сохранены: {CONFIG}")


SERVICE = """[Unit]
Description=Ruslana voice assistant client
After=network-online.target sound.target pipewire-pulse.service pulseaudio.service

[Service]
ExecStart={python} {script}
Restart=always
RestartSec=5
Nice=-5

[Install]
WantedBy=default.target
"""

SNAP_SERVICE = """[Unit]
Description=Ruslana multiroom music (snapclient)
After=network-online.target sound.target pipewire-pulse.service pulseaudio.service

[Service]
ExecStart={cmd}
Restart=always
RestartSec=5

[Install]
WantedBy=default.target
"""


def snapclient_cmd(cfg):
    exe = shutil.which("snapclient") or "/usr/bin/snapclient"
    helptext = run([exe, "--help"])
    # старые snapclient — --host, новые (0.28+) понимают и адрес tcp://
    cmd = [exe, "--hostID", cfg["room"]]
    cmd += ["--host", cfg["server"]] if "--host" in helptext or not helptext else [f"tcp://{cfg['server']}"]
    if cfg["backend"] == "pulse" and "pulse" in helptext:
        cmd += ["--player", "pulse"]
        if cfg["speaker"]:
            cmd += ["-s", cfg["speaker"]]
    elif cfg["backend"] == "alsa" and cfg["speaker"]:
        cmd += ["-s", cfg["speaker"]]
    return " ".join(cmd)


def install_service(cfg):
    d = os.path.expanduser("~/.config/systemd/user")
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, "ruslana-client.service"), "w") as f:
        f.write(SERVICE.format(python=sys.executable, script=os.path.abspath(__file__)))
    units = ["ruslana-client"]
    snap_unit = os.path.join(d, "ruslana-client-snap.service")
    if cfg["snap"] and shutil.which("snapclient"):
        with open(snap_unit, "w") as f:
            f.write(SNAP_SERVICE.format(cmd=snapclient_cmd(cfg)))
        units.append("ruslana-client-snap")
    elif os.path.exists(snap_unit):
        run(["systemctl", "--user", "disable", "--now", "ruslana-client-snap"])
        os.remove(snap_unit)
    run(["systemctl", "--user", "daemon-reload"])
    for u in units:
        run(["systemctl", "--user", "enable", u])
        run(["systemctl", "--user", "restart", u])
    print("Службы: " + ", ".join(units) + " — запущены и будут стартовать сами при включении приставки.")
    print("Журнал: journalctl --user-unit ruslana-client -f")


def main():
    ap = argparse.ArgumentParser(description="Консольный клиент Русланы")
    ap.add_argument("--setup", action="store_true", help="мастер настройки")
    ap.add_argument("--devices", action="store_true", help="список микрофонов и динамиков")
    ap.add_argument("--test-mic", action="store_true", help="уровень микрофона 10 с")
    ap.add_argument("--test-speaker", action="store_true", help="короткий звук в динамик")
    ap.add_argument("--install-service", action="store_true", help="службы автозапуска")
    ap.add_argument("--aec-off", action="store_true", help="выключить эхоподавление")
    a = ap.parse_args()
    cfg = load_config()
    if a.setup:
        setup(cfg)
        return
    if a.devices:
        print(f"Звук: {cfg['backend']}")
        for title, cap in (("Микрофоны", True), ("Динамики", False)):
            print(f"\n{title}:")
            for name, desc in list_devices(cfg, cap):
                print(f"  {name}    {desc}")
        return
    if a.test_mic:
        print(f"Микрофон {cfg['mic'] or 'по умолчанию'}, усиление {cfg['gain']} дБ. Говорите:")
        print(f"Максимум: {int(test_mic(cfg))}")
        return
    if a.test_speaker:
        print("Звук: " + ("есть" if test_speaker(cfg) else "не воспроизвёлся"))
        return
    if a.aec_off:
        if aec_off():
            restart_sound()
        cfg["aec"] = False
        if cfg["mic"] == "ruslana_aec_source":
            cfg["mic"] = ""
        if cfg["speaker"] == "ruslana_aec_sink":
            cfg["speaker"] = ""
        save_config(cfg)
        print("Эхоподавление выключено; устройства — по умолчанию (поменять: --setup)")
        return
    if a.install_service:
        install_service(cfg)
        return
    if not cfg["server"] or not cfg["room"]:
        print(f"Сначала настройка: {sys.executable} {os.path.abspath(__file__)} --setup")
        sys.exit(1)
    try:
        Client(cfg).run()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
