# Руслана в режиме "сервер комнат".
#
# В каждой комнате стоит клиент (ESP32 с I2S-микрофоном и усилителем, см. esp32_client/).
# Клиент по Wi-Fi отправляет звук на сервер (WebSocket), сервер распознаёт речь (Vosk через sherpa-onnx),
# выполняет команду и озвучивает ответ (TTS) — звук ответа уходит в ту комнату, откуда пришла команда.
#
# Запуск:  python runva_rooms.py              (настройки в options/rooms.json, создаётся при первом запуске)
#          python runva_rooms.py --local-room "Гостиная"   (+ микрофон и динамик самой приставки как комната)
#
# Протокол (WebSocket, путь "/"):
#   клиент -> сервер, текст:  {"type":"hello","room":"kitchen","name":"Кухня","token":"...","rate":16000,"fw":"1.0","volume":70}
#                             {"type":"vad","state":"start"} / {"type":"vad","state":"end","level":1234}
#                             (прошивка «-wake»: {"type":"wake_word"} — клиент услышал «Руслана»; фраза после него —
#                              {"type":"vad","state":"start","wake":true}: имя в её тексте уже не нужно)
#                             {"type":"text","text":"руслана привет"}         (команда текстом; "wake":true — без имени)
#                             (клиент в браузере, /client: "caps":["text"] — ему же приходят {"type":"heard","text":..}
#                              — что распознано, и {"type":"reply","text":..} — ответ текстом, перед звуком)
#                             {"type":"meter","level":..,"noise":..,"gain":..}  {"type":"state","gain":..,"vad":..,...}
#                             (прошивка 2.0+: в hello есть "caps":["config","meter","agc"] и настройки микрофона;
#                              3.1+ на S3: "aec" — эхо- и шумоподавление, в config/state ключи "aec","ns";
#                              3.2+: "ota" — обновление прошивки через сервер, в hello "target": esp32/esp32s3;
#                              3.6-wake: "wake" — слово активации на клиенте, в config/state "wake", "wake_cut" (порог, %))
#                             {"type":"ota","state":"download","pct":40} / "done" / "error","msg":"..."  (ход обновления)
#   сервер -> клиент:         {"type":"ota","url":"http://<сервер>:8765/fw/<файл>?key=..","md5":"..","size":..,"version":".."}
#   клиент -> сервер, binary: PCM s16le mono 16 кГц (только пока клиент слышит речь)
#   сервер -> клиент, текст:  {"type":"welcome","volume":70} {"type":"wake"} {"type":"idle"}
#                             ("wake" — слушать следующую фразу без имени: сказали только «Руслана» или идёт диалог)
#                             {"type":"tts_start","rate":22050} ... {"type":"tts_end"}
#                             {"type":"volume","value":0..100} {"type":"error","message":"..."}
#                             {"type":"config","gain":..,"vad":..,"hang":..,"agc":true,"agc_max":30}
#                             {"type":"meter","enable":true|false}   (живой индикатор, пока открыт веб-интерфейс)
#                             {"type":"stop"}  — «стоп»: сразу замолчать, выбросить недоигранный ответ (прошивка 3.8+;
#                              старые доигрывают то, что уже в буфере, — около 0,3 с)
#                             (3.8+: "barge" в caps — клиент слушает и во время ответа, чтобы услышать «стоп»;
#                              в config/state ключ "barge")
#   сервер -> клиент, binary: PCM s16le mono с частотой из tts_start (ответ Русланы)
#
# Музыка (прошивка 3.0+, "snap" в caps) идёт не здесь, а через Snapcast: клиент сам подключается к snapserver
# (порт 1704) с ID = id комнаты, плагин Яндекс Музыки назначает комнатам потоки (utils/multiroom.py).
# Клиент смешивает ответы Русланы с музыкой и приглушает музыку на время ответа и после "wake".

import argparse
import asyncio
import collections
import difflib
import json
import logging
import os
import queue
import re
import threading
import time
import wave

import numpy as np

from jaa import load_options, _rss_mb
from vacore import VACore
from utils import cpu_boost

RSS_AT_IMPORT = _rss_mb()      # Python и библиотеки — до моделей и модулей (вкладка «Система» → «Память»)

logger = logging.getLogger("rooms")

DEFAULT_OPTIONS = {
    "host": "0.0.0.0",
    "port": 8765,
    "token": "",                 # общий ключ для клиентов; пустой — без проверки (не рекомендуется)
    "sherpa_model": "model-sherpa",  # папка потоковой модели Vosk для sherpa-onnx
    "asr_threads": 2,            # потоков на распознавание (sherpa)
    "asr_engine": "vosk",        # vosk | tinyasr (scripts/rk3528/get_tinyasr.sh)
    "tinyasr_beam": 4,           # ширина луча второго прохода TinyASR (1 — жадный, быстрее)
    "tinyasr_threads": 2,
    "tinyasr_low_cpu": True,     # по ходу фразы — жадный поиск, луч — только в конце
    "local_room": "",            # имя комнаты для микрофона/динамика самой приставки ("" — выключено)
    "local_device": None,        # устройство ввода sounddevice (None — по умолчанию)
    "arbitration_ms": 450,       # окно, в котором одна фраза из нескольких комнат считается одной командой
    "max_segment_sec": 15,       # максимальная длина одной фразы от клиента (у клиента — 12 с речи + до 0,6 с
                                 # звука до её начала; меньше — фраза режется надвое, хвост приходит как «тишина»)
    "default_volume": 70,        # громкость ответов на клиентах по умолчанию
    "log_heard": False,          # писать в лог все распознанные фразы, даже без имени помощника (для проверки микрофона)
    "barge_in": False,           # микрофон приставки слушает и во время ответа Русланы (нужно эхоподавление:
                                 # bash scripts/rk3528/enable_aec.sh) — ответ можно прервать словом "стоп"
    "stop_without_name": True,   # «стоп», «хватит», «выключи радио» без «Руслана» выключают музыку в комнате,
                                 # где она играет (клиенты без слова активации: сервер слышит всю речь)
    "restart_at": "",            # перезапуск по расписанию: время "04:30" ("" — выключен)
    "restart_days": [],          # дни недели 0=пн … 6=вс; пусто — каждый день
    "restart_when_quiet": True,  # не прерывать музыку и разговор: отложить, пока не станет тихо (до 3 ч)
    "tts_chunk_bytes": 4096,
    "dump_audio": "",            # папка: сохранять каждую фразу из комнат в WAV (отладка распознавания); "" — выключено
    "dump_keep": 300,            # сколько последних WAV хранить в этой папке
    "tts_cache_max_mb": 300,     # кэш озвучки: не больше стольких МБ...
    "tts_cache_max_days": 90,    # ...и без фраз, не звучавших столько дней (0 — без ограничения)
    "web_ui": True,              # веб-интерфейс http://<IP приставки>:<port>/
    "ui_password": "",           # пароль страницы; пусто — ключ клиентов (token)
    "room_names": {},            # id клиента -> комната (зона HA), назначается на странице; важнее имени из клиента
    "local_volume": 100,         # громкость голоса на динамике приставки/ноутбука, % (поверх системной)
    "local_mic_gain_db": 0,      # усиление микрофона приставки/ноутбука, дБ (тихие встроенные микрофоны: 10–20)
    "cpu_boost": True,           # максимальная частота процессора на время распознавания и озвучки (Linux)
    "cpu_boost_hold_sec": 3,     # ...и ещё столько секунд после (фраза -> команда -> ответ без провалов)
    "snap_host": "127.0.0.1",    # snapserver для музыки в браузере (/snap — мост к его TCP-порту)
    "snap_stream_port": 1704,
    "fw_port": 8767,             # отдача прошивок клиентам ESP32 при обновлении по Wi-Fi (простой HTTP); 0 — через port
    "https_port": 8766,          # тот же сервер по HTTPS (свой сертификат): браузер даёт микрофон только защищённой
                                 # странице — клиент в браузере https://<IP>:8766/client; 0 — выключено
}
ROOT = os.path.dirname(os.path.abspath(__file__))
OPTIONS_FILE = os.path.join(ROOT, "options", "rooms.json")   # все настройки Русланы — в папке options
OLD_OPTIONS_FILE = os.path.join(ROOT, "runva_rooms.json")    # здесь они лежали до версии с одной папкой
# настройки микрофона клиента (2.0+; aec/ns — 3.1+ на S3; wake/wake_cut — прошивка «-wake»)
MIC_KEYS = ("gain", "vad", "hang", "agc", "agc_max", "aec", "ns", "wake", "wake_cut", "wake_word", "barge",
            # 3.9: фильтр снизу, шумоподавление для сервера, его сила, точное эхоподавление, задержка эха
            "hpf", "ns_asr", "ns_level", "aec_hq", "aec_hq_on", "echo_ms", "echo_corr")
SNAP_RATE = 22050            # частота потоков Snapcast (scripts/rk3528/snapserver.conf) — на ней играют клиенты 3.0+


# ------------------------------------------------------------------ комнаты

class Room:
    """Источник звука и получатель ответов: ESP32-клиент или локальный микрофон приставки."""

    def __init__(self, server: "RoomServer", room_id: str, name: str, ws=None, local=False):
        self.server = server
        self.id = room_id
        self.name = name                      # "Кухня" — совпадает с зоной (area) в Home Assistant
        self.ws = ws
        self.local = local
        self.connected = True
        self.speaking = False                 # сейчас звучит ответ — микрофон этой комнаты игнорируем
        self.epoch = 0                        # растёт на каждом «стоп»: всё, что начато раньше, отменяется
        self.last_cmd = 0.0                   # когда в комнате была последняя команда (ответ может ещё готовиться)
        self.stopped_at = 0.0
        self.barge_audio_at = 0.0             # когда приходил звук во время ответа (клиент 3.8+ слушает «стоп»)
        self.mute_until = 0.0
        self.volume = server.options["default_volume"]
        self.level = 0                        # громкость последней фразы (для выбора комнаты)
        self.audio_q: "queue.Queue" = queue.Queue(maxsize=400)
        self.wake_sent = False
        self.armed_until = 0.0
        self.fragment = None                  # (текст, время) — короткий обрывок фразы без имени
        self.dump = bytearray() if server.options.get("dump_audio") else None
        self.client_name = name               # имя комнаты из настроек клиента (name — может переназначить сервер)
        self.info = {}                        # прошивка, Wi-Fi, IP — для веб-интерфейса
        self.levels = collections.deque(maxlen=20)   # уровни последних фраз
        self.caps = set()                     # возможности прошивки клиента: config, meter, agc
        self.mute_voice = False               # клиент в браузере с выключенным голосом: ответы только текстом
        self.live_level = None                # живой уровень микрофона (индикатор веб-интерфейса)
        self.meter_enabled = False
        self.thread = threading.Thread(target=self._recognize_loop, name=f"asr-{room_id}", daemon=True)
        self.thread.start()

    def __repr__(self):
        return f"<Room {self.id} '{self.name}'>"

    # --- приём звука (вызывается из asyncio) ---
    def feed(self, pcm: bytes):
        # во время ответа слушаем только приставку с эхоподавлением и клиентов 3.8+, которые сами шлют звук
        # во время ответа (чтобы услышать «стоп»)
        barge_in = (self.local and self.server.options.get("barge_in")) or (not self.local and self.info.get("barge"))
        if not barge_in and (self.speaking or time.time() < self.mute_until):
            return
        if barge_in and not self.local and (self.speaking or time.time() < self.mute_until):
            self.barge_audio_at = time.time()
        try:
            self.audio_q.put_nowait(pcm)
        except queue.Full:
            logger.warning(f"{self}: распознавание не успевает, кусок звука пропущен")

    def end_segment(self, level=0):
        self.level = level
        self.levels.append(level)
        self.audio_q.put("END")

    def close(self):
        self.connected = False
        self.audio_q.put(None)

    # --- распознавание (отдельный поток на комнату; sherpa-onnx отпускает GIL) ---
    def _recognize_loop(self):
        # у клиентов ESP32 конец фразы определяет их VAD, у микрофона приставки — сам распознаватель
        rec = self.server.asr.session(endpointing=self.local)
        max_bytes = int(self.server.options["max_segment_sec"] * 16000 * 2)
        seg_bytes = 0
        parts = []   # у клиентов с VAD фраза собирается целиком до конца сегмента
        woken = False   # фраза после слова активации, которое услышал сам клиент
        while True:
            item = self.audio_q.get()
            if item is None:
                return
            if item == "WAKE":
                woken = True
                continue
            if item == "END" or seg_bytes > max_bytes:
                text = rec.finish()
                parts.append(text)
                full = " ".join(p for p in parts if p)
                parts, seg_bytes, self.wake_sent = [], 0, False
                self._dump_segment(full)
                if "text" in self.caps:
                    self.send_json({"type": "heard", "text": full})   # клиент в браузере показывает, что услышано
                if full:
                    self._phrase(full, woken)
                woken = False
                if item == "END":
                    continue
            if isinstance(item, bytes):
                if not self.local:
                    self.server.boost.pulse()     # клиент шлёт звук только во время фразы (его VAD)
                seg_bytes += len(item)
                if self.dump is not None:
                    self.dump += item
                    if len(self.dump) > max_bytes:
                        del self.dump[:len(self.dump) - max_bytes]
                text, partial = rec.accept(item)
                if self.local and (text or partial):
                    self.server.boost.pulse()     # микрофон приставки слушает всегда — ускоряем, когда есть речь
                if text is not None:
                    seg_bytes = 0 if self.local else seg_bytes
                    if self.local:
                        self.wake_sent = False
                        if text:
                            self.levels.append(self.level)
                            self._dump_segment(text)
                            self._phrase(text)
                    elif text:
                        parts.append(text)
                else:
                    if self.speaking and partial and self.server.is_stop_phrase(partial) and \
                            time.time() - self.stopped_at > 3:
                        self.server.stop_room(self, partial)
                    if partial and not self.wake_sent and self.server.has_name(partial):
                        self.wake_sent = True
                        self.send_json({"type": "wake"})
                        self.server.on_wake(self, partial)

    def _dump_segment(self, text):
        """Сохраняет звук фразы в WAV (опция dump_audio): слышно, что на самом деле пришло с микрофона."""
        if self.dump is None:
            return
        pcm, self.dump = bytes(self.dump), bytearray()
        if not pcm or (self.local and not text):
            return
        try:
            folder = self.server.options["dump_audio"]
            os.makedirs(folder, exist_ok=True)
            safe = "".join(c if c.isalnum() else "_" for c in (text or "тишина"))[:40]
            path = os.path.join(folder, f"{time.strftime('%Y%m%d-%H%M%S')}_{self.id}_{self.level}_{safe}.wav")
            with wave.open(path, "wb") as w:
                w.setnchannels(1)
                w.setsampwidth(2)
                w.setframerate(16000)
                w.writeframes(pcm)
            files = sorted(f for f in os.listdir(folder) if f.endswith(".wav"))
            for old in files[:-int(self.server.options.get("dump_keep", 300))]:
                os.unlink(os.path.join(folder, old))
        except Exception as e:
            logger.warning(f"Не удалось сохранить звук фразы: {e}")

    def _phrase(self, text, woken=False):
        if woken and not self.server.has_name(text):
            # клиент сам услышал «Руслана» и прислал только команду после слова. Если слово сказано слитно с
            # командой, клиент оставляет немного звука до команды — туда попадает хвост имени («она привет»)
            words = text.split()
            if len(words) >= 2 and self.server.is_name_tail(words[0]) and not self.server.starts_command(text):
                logger.info(f"{self.name}: «{words[0]}» — хвост имени, убираю")
                text = " ".join(words[1:])
            text = self.server.core.voiceAssNames[0] + " " + text
        if self.server.is_stop_command(text):
            # «стоп», «хватит», «остановись», «довольно» — прервать всё в этой комнате: ответ, музыку, сигнал
            # таймера, диалог, ещё не готовые ответы. С именем — всегда; без имени — если здесь что-то происходит
            if time.time() - self.stopped_at < 3:
                return                          # уже остановили по началу фразы
            named = self.server.has_name(text)
            if named or (self.server.options.get("stop_without_name", True) and self.server.room_busy(self)):
                if self.server.stop_room(self, text) or not named:
                    return
                # «Руслана, стоп», а здесь ничего не происходит — команде «стоп» музыки (вдруг играет в другой
                # комнате); «довольно», «остановись» — тем же словом, чтобы не ушло нейросети
                text = f"{self.server.core.voiceAssNames[0]} стоп"
        elif not self.local and time.time() - self.barge_audio_at < 2.5:
            # фраза начата, пока звучал ответ: клиент слушает в это время только ради «стоп». Остальное —
            # скорее всего, сама Руслана из динамика (вдруг она произнесёт своё имя)
            logger.info(f"{self.name}: «{text}» — сказано во время ответа, не команда")
            return
        # тихо сказанное имя детектор речи клиента иногда режет надвое: «ири» + «на привет» -> «руслана привет»
        now = time.time()
        if self.fragment and now - self.fragment[1] < 2.5 and not self.server.has_name(text):
            for joined in (self.fragment[0] + text, self.fragment[0] + " " + text):
                if self.server.has_name(joined):
                    logger.info(f"{self.name}: склеила «{self.fragment[0]}» + «{text}»")
                    text = joined
                    break
        self.fragment = None
        if not self.server.has_name(text) and len(text.split()) <= 3:
            self.fragment = (text, now)
        words = text.split()
        names = self.server.core.voiceAssNames
        if words and all(w in names for w in words):
            # сказали только "Руслана" — ждём команду следующей фразой
            self.armed_until = time.time() + 6
            self.send_json({"type": "wake"})
            return
        if time.time() < self.armed_until and not self.server.has_name(text):
            text = names[0] + " " + text
        self.armed_until = 0.0
        self.server.submit(self, text)

    # --- отправка клиенту (из любых потоков) ---
    def send_json(self, obj):
        if self.local or not self.connected or self.ws is None:
            return
        self.server.run_coro(self.ws.send(json.dumps(obj, ensure_ascii=False)), wait=False)

    def play_pcm(self, rate: int, pcm: bytes):
        """Отправляет ответ клиенту и ждёт, пока он уйдёт (клиент читает со скоростью воспроизведения)."""
        if not self.connected or self.ws is None:
            return
        if "snap" in self.caps and rate != SNAP_RATE:
            # прошивка 3.0+ смешивает голос с музыкой Snapcast — усилитель всё время на частоте музыки
            rate, pcm = resample(rate, pcm, SNAP_RATE)
        self.speaking = True
        try:
            self.server.run_coro(self._send_audio(rate, pcm, self.epoch), wait=True, timeout=len(pcm) / (rate * 2) + 15)
        except Exception as e:
            logger.warning(f"{self}: не удалось отправить звук: {e}")
        finally:
            self.speaking = False
            self.mute_until = time.time() + 0.4   # хвост эха в комнате

    def play_stream(self, pieces):
        """Озвучка по предложениям: первое уходит клиенту, пока синтезируются следующие.
        pieces — итератор (частота, PCM); отдаём в темпе воспроизведения с запасом 0,3 с впереди."""
        if not self.connected or self.ws is None:
            if hasattr(pieces, "close"):
                pieces.close()
            return
        chunk = self.server.options["tts_chunk_bytes"]
        rate0 = None
        sent = 0.0                               # секунд звука уже отдано
        t0 = 0.0
        epoch = self.epoch
        self.speaking = True
        try:
            for rate, pcm in pieces:
                if self.epoch != epoch:
                    break                        # «стоп»: дальше не синтезируем и не отправляем
                if not pcm:
                    continue
                if "snap" in self.caps and rate != SNAP_RATE:
                    rate, pcm = resample(rate, pcm, SNAP_RATE)
                if rate0 is None:
                    rate0 = rate
                    self.server.run_coro(self.ws.send(json.dumps({"type": "tts_start", "rate": rate0})), wait=True)
                    t0 = time.monotonic()
                elif rate != rate0:
                    rate, pcm = resample(rate, pcm, rate0)
                bps = rate0 * 2
                if sent - (time.monotonic() - t0) < 0:
                    # синтез отстал и клиент доиграл всё — отсчёт заново, иначе завалим его буфер
                    t0 = time.monotonic() - sent
                for i in range(0, len(pcm), chunk):
                    ahead = sent - (time.monotonic() - t0)
                    if ahead > 0.3:
                        time.sleep(ahead - 0.3)
                    if not self.connected:
                        return
                    if self.epoch != epoch:
                        break
                    part = pcm[i:i + chunk]
                    self.server.run_coro(self.ws.send(part), wait=True, timeout=10)
                    sent += len(part) / bps
        except Exception as e:
            logger.warning(f"{self}: не удалось отправить звук: {e}")
        finally:
            if hasattr(pieces, "close"):
                pieces.close()
            if rate0 is not None and self.connected:
                try:
                    self.server.run_coro(self.ws.send(json.dumps({"type": "tts_end"})), wait=True, timeout=10)
                except Exception:
                    pass
            self.speaking = False
            self.mute_until = time.time() + 0.4

    async def _send_audio(self, rate, pcm, epoch=None):
        # отдаём звук в темпе воспроизведения (с запасом 0,3 с впереди): буфер клиента невелик,
        # а если его переполнить, клиент перестаёт обслуживать сеть и соединение рвётся
        chunk = self.server.options["tts_chunk_bytes"]
        bytes_per_sec = rate * 2
        lead = 0.3
        await self.ws.send(json.dumps({"type": "tts_start", "rate": rate}))
        loop = asyncio.get_running_loop()
        started = loop.time()
        for i in range(0, len(pcm), chunk):
            ahead = i / bytes_per_sec - (loop.time() - started)
            if ahead > lead:
                await asyncio.sleep(ahead - lead)
            if epoch is not None and self.epoch != epoch:
                break                                # «стоп»
            await self.ws.send(pcm[i:i + chunk])
        await self.ws.send(json.dumps({"type": "tts_end"}))


# ------------------------------------------------------------------ сервер

WEEKDAYS = ("пн", "вт", "ср", "чт", "пт", "сб", "вс")


def next_restart_time(at, days=None, after=None):
    """Ближайшее время (unix) «at» = "ЧЧ:ММ" в один из дней days (0=пн; пусто — любой) позже after."""
    m = re.fullmatch(r"\s*(\d{1,2})[:.](\d{2})\s*", str(at or ""))
    if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59:
        return None
    days = {int(d) for d in (days or []) if str(d).isdigit() and 0 <= int(d) <= 6} or set(range(7))
    after = time.time() if after is None else after
    base = time.localtime(after)
    for add in range(8):
        lt = time.localtime(time.mktime((base.tm_year, base.tm_mon, base.tm_mday + add,
                                         int(m.group(1)), int(m.group(2)), 0, 0, 0, -1)))
        t = time.mktime(lt)
        if t > after and lt.tm_wday in days:
            return t
    return None


class RoomServer:
    def __init__(self, options):
        self.options = options
        self.rooms = {}                           # id -> Room
        self.loop: asyncio.AbstractEventLoop = None
        self.cmd_q: "queue.Queue" = queue.Queue()
        self.pending = []                         # кандидаты одной команды из разных комнат
        self.pending_timer = None
        self.pending_lock = threading.Lock()
        self.context_room = None
        self.cur_token = (None, 0)                # (комната, epoch) задачи в потоке команд — для «стоп»
        self.say_everywhere = False               # отложенное событие, а его комната отключилась — во все комнаты
        self._in_broadcast = False

        from utils.asr_backends import create_backend
        rss = _rss_mb()
        self.asr = create_backend(options)
        self.asr_memory = max(0, (_rss_mb() or 0) - (rss or 0)) if rss is not None else None
        logger.warning(f"Распознавание речи: {self.asr.name}")

        if hasattr(self.asr, "context_fn"):
            self.asr.context_fn = self._asr_context  # TinyASR: подсказки — имя и названия комнат и устройств
        self.boost = cpu_boost.get(options)
        logger.warning("Загружаю плагины и модель голоса (на слабой приставке — до полуминуты)")
        self.core = VACore()
        with self.boost:                          # загрузка модели — тоже быстрее на максимальной частоте
            self.core.init_with_plugins()
        logger.warning("Модель голоса загружена")
        self.core.current_room = None
        self.core.rooms_server = self
        self._install_tts_router()
        self._install_room_timers()
        # таймаут диалога приходит из потока таймера — выполняем его в потоке команд, в комнате диалога
        self.core.run_in_main = lambda fn: self.cmd_q.put(("call", self.context_room, fn))

        threading.Thread(target=self._command_loop, name="commands", daemon=True).start()
        threading.Thread(target=self._ticker, name="timers", daemon=True).start()
        threading.Thread(target=self._cache_cleaner, name="tts-cache", daemon=True).start()
        threading.Thread(target=self._restart_scheduler, name="restart", daemon=True).start()

        self.ui = None
        if options.get("web_ui", True):
            from web_ui import WebUI
            self.ui = WebUI(self)

    def run_in_commands(self, room, fn, wait=False, timeout=60, token=None):
        """Выполнить fn в потоке команд (ядро не потокобезопасно) от имени комнаты room (None — приставка).
        token — task_token(room) в начале задачи: если с тех пор сказали «стоп», fn не выполнится."""
        if token is not None:
            if self.cancelled(room, token):
                return None
            inner = fn

            def fn():
                if self.cancelled(room, token):
                    return None
                return inner()
            fn._token = token
        if not wait:
            self.cmd_q.put(("call", room, fn))
            return
        done, box = threading.Event(), {}

        def run():
            try:
                box["result"] = fn()
            except Exception as e:
                box["error"] = e
            finally:
                done.set()
        self.cmd_q.put(("call", room, run))
        if not done.wait(timeout):
            raise TimeoutError("Руслана занята — команда не выполнилась")
        if "error" in box:
            raise box["error"]
        return box.get("result")

    # --- перезапуск ---
    def restart(self, reason=""):
        """Перезапустить Руслану: процесс выходит с кодом 3, служба (systemd, дополнение HA, run_windows.bat)
        запускает его заново — около минуты."""
        logger.warning(f"Перезапуск{': ' + reason if reason else ''}")

        def bye():
            time.sleep(0.7)                # ответ странице и строка журнала успеют уйти
            os._exit(3)
        threading.Thread(target=bye, daemon=True).start()

    def next_restart(self, after=None):
        """Время следующего перезапуска по расписанию (unix) или None."""
        return next_restart_time(self.options.get("restart_at"), self.options.get("restart_days"), after)

    def is_quiet(self):
        """Ничего не играет и не идёт разговор — перезапуск никому не помешает."""
        if any(r.connected and r.speaking for r in self.rooms.values()):
            return False
        if self.core.context is not None or not self.cmd_q.empty() or self.pending:
            return False
        status = getattr(self.core, "music_status", None)
        if status is not None:
            try:
                for ln in status().get("lines") or []:
                    if ln.get("playing") and not ln.get("paused"):
                        return False
            except Exception as e:
                logger.debug(e)
        return True

    def _restart_scheduler(self):
        # ищем время перезапуска после floor: сразу после запуска — не раньше чем через 2 минуты (не перезапуститься
        # снова в ту же минуту), после пропуска — после момента пропуска. Каждый раз заново: правка расписания
        # на странице применяется сразу.
        floor = time.time() + 120
        while True:
            time.sleep(20)
            now = time.time()
            due = self.next_restart(after=floor)
            if due is None or now < due:
                continue
            if self.options.get("restart_when_quiet", True) and not self.is_quiet():
                if now - due < 3 * 3600:
                    continue                   # подождём, пока станет тихо
                logger.warning("Перезапуск по расписанию пропущен: 3 часа не было тишины")
                floor = now
                continue
            self.restart("по расписанию")
            return

    def save_options(self):
        with open(OPTIONS_FILE, "w", encoding="utf-8") as f:
            json.dump(self.options, f, sort_keys=True, indent=4, ensure_ascii=False)

    def apply_live_options(self):
        """Настройки, которые можно применить без перезапуска."""
        self.boost.enabled = bool(self.options.get("cpu_boost", True))
        self.boost.hold = float(self.options.get("cpu_boost_hold_sec", 3) or 0)
        dump = bool(self.options.get("dump_audio"))
        for room in self.rooms.values():
            if dump and room.dump is None:
                room.dump = bytearray()
            elif not dump:
                room.dump = None

    # --- утилиты ---
    def has_name(self, text: str) -> bool:
        words = text.split()
        return any(n in words for n in self.core.voiceAssNames)

    def run_coro(self, coro, wait=False, timeout=30):
        fut = asyncio.run_coroutine_threadsafe(coro, self.loop)
        if wait:
            return fut.result(timeout)
        return fut

    STOP_WORDS = {"стоп", "хватит", "остановись", "остановитесь", "стой", "довольно", "замолчи", "помолчи",
                  "перестань", "прекрати", "тихо", "заткнись", "отмена", "отмени", "отбой", "умолкни", "цыц"}
    STOP_FILLER = {"пожалуйста", "всё", "все", "уже", "ну", "же", "давай", "слышишь", "эй", "ой", "так", "а",
                   "говорить", "болтать", "играть", "это"}

    def is_stop_phrase(self, text: str) -> bool:
        """Начало фразы во время ответа: в последних словах есть «стоп» (быстро, по промежуточному тексту)."""
        words = text.split()
        return any(w in self.STOP_WORDS for w in words[-3:])

    def is_stop_command(self, text: str) -> bool:
        """Вся фраза — «стоп» («Руслана, хватит», «стоп, стоп», «довольно уже», «перестань говорить»)."""
        names = set(self.core.voiceAssNames)
        words = [w for w in text.replace("ё", "е").split() if w not in names]
        words = [w.replace("е", "ё") if w == "все" else w for w in words]
        return 0 < len(words) <= 4 and any(w in self.STOP_WORDS for w in words) and \
            all(w in self.STOP_WORDS or w in self.STOP_FILLER for w in words)

    def room_busy(self, room) -> bool:
        """В комнате что-то происходит — «стоп» без имени относится к Руслане."""
        if room.speaking or time.time() - room.last_cmd < 30:
            return True
        if self.core.context is not None and self.context_room in (room, None):
            return True
        return self._music_of(room.id)["playing"]

    def stop_room(self, room, heard="", source="голос"):
        """«Стоп»: замолчать и отменить всё, что начато в комнате (из любого потока, не ждёт поток команд)."""
        room.epoch += 1
        room.stopped_at = time.time()
        what = []
        if room.speaking:
            what.append("ответ")
            if room.local:
                self.interrupt(room, heard)
            else:
                room.send_json({"type": "stop"})     # клиент 3.8+ выбрасывает недоигранное; поток отправки — сам
        if self.core.context is not None and self.context_room in (room, None):
            what.append("разговор")
            self.cmd_q.put(("call", room, self.core.context_clear))
        try:
            music = self._music_of(room.id)["playing"]
        except Exception:
            music = False
        stop_music = getattr(self.core, "music_stop", None)
        if music and stop_music is not None:
            what.append("музыку")
            self.cmd_q.put(("call", room, lambda: stop_music(self.core)))
        if time.time() - room.last_cmd < 30:
            what.append("начатые команды")
        if what:
            room.send_json({"type": "idle"})
            logger.warning(f"{room.name}: «{heard}» ({source}) — стоп: {', '.join(what)}")
            if self.ui:
                self.ui.on_phrase(room, heard or "стоп", True)
        else:
            logger.info(f"{room.name}: «{heard}» ({source}) — здесь нечего останавливать")
        return what

    def _asr_context(self):
        """Подсказки распознаванию (TinyASR): имя помощника и слова из названий зон и устройств Home Assistant."""
        names = " ".join(n.capitalize() for n in self.core.voiceAssNames[:1])
        words = []
        try:
            import plugins.plugin_homeassistant as ha
            for e in ha._entities:
                for w in f"{e.get('area', '')} {e.get('name', '')}".split():
                    w = w.strip(".,()\"'«»").lower()
                    if len(w) > 2 and w.isalpha() and w not in words:
                        words.append(w)
        except Exception:
            pass
        for r in self.rooms.values():
            for w in (r.name or "").lower().split():
                if len(w) > 2 and w.isalpha() and w not in words:
                    words.append(w)
        return names, " ".join(words)[:2000]

    def task_token(self, room):
        """Метка начатой задачи: передать в run_in_commands(token=…) — после «стоп» её ответ не прозвучит."""
        return getattr(room, "epoch", 0) if room is not None else 0

    def cancelled(self, room, token) -> bool:
        return room is not None and token is not None and getattr(room, "epoch", 0) != token

    def starts_command(self, text: str) -> bool:
        """Фраза начинается с одной из команд как есть («на паузу») — первое слово не трогаем."""
        for keyall in getattr(self.core, "commands", {}) or {}:
            for key in str(keyall).split("|"):
                key = key.strip()
                if key and (text == key or text.startswith(key + " ")):
                    return True
        return False

    def is_name_tail(self, word: str) -> bool:
        """Слово похоже на конец имени помощника: «на», «ана», «лана», «она» (так часто слышится «-на»)."""
        word = word.lower().replace("ё", "е")
        if not 2 <= len(word) <= 6:
            return False
        for name in self.core.voiceAssNames:
            name = name.lower().replace("ё", "е")
            if len(name) <= len(word):
                continue
            for k in (len(word) - 1, len(word), len(word) + 1):
                if 2 <= k < len(name) and difflib.SequenceMatcher(None, word, name[-k:]).ratio() >= 0.66:
                    return True
        return False

    BARE_STOP = {"стоп", "хватит", "выключи", "останови", "музыку", "музыка", "музыки", "радио", "песню", "пожалуйста"}

    def is_bare_stop(self, text: str) -> bool:
        """Фраза — только «стоп» / «хватит» / «выключи музыку» / «стоп радио» (до 3 слов, без других слов)."""
        words = text.split()
        return 0 < len(words) <= 3 and set(words) <= self.BARE_STOP and \
            bool(set(words) & {"стоп", "хватит", "выключи", "останови"}) and words != ["выключи"]

    def interrupt(self, room, heard=""):
        """Прервать ответ Русланы в комнате (только приставка: ESP32 не слушает, пока говорит)."""
        if not (room.local and room.speaking):
            return
        try:
            import plugins.plugin_playwav_aplay as aplay_plugin
            if aplay_plugin.stop_playback(self.core):
                logger.warning(f"{room.name}: ответ прерван («{heard}»)")
        except Exception as e:
            logger.debug(e)

    def on_wake(self, room, partial):
        # "Руслана, ..." во время ответа — замолкаем и слушаем новую команду
        if room.local and room.speaking and self.options.get("barge_in"):
            self.interrupt(room, partial)
        # приглушить музыку на приставке, если имя прозвучало в комнате с приставкой
        if room.local and hasattr(self.core, "on_partial"):
            try:
                self.core.on_partial(partial)
            except Exception as e:
                logger.debug(e)

    # --- выбор комнаты: одну фразу могли услышать несколько клиентов ---
    def submit(self, room: Room, text: str):
        in_context = self.core.context is not None
        if self.ui:
            self.ui.on_phrase(room, text, in_context or self.has_name(text))
        if in_context or self.has_name(text):
            logger.info(f"{room.name}: «{text}» (уровень {room.level})")
        elif self.options.get("log_heard"):
            logger.info(f"{room.name}: услышала «{text}» (без имени — не команда)")
        if in_context:
            # в режиме контекста (игра, диалог) слушаем только комнату, где он начался
            if self.context_room is None or room is self.context_room:
                self.cmd_q.put(("cmd", room, text))
            return
        if not self.has_name(text):
            if self.options.get("stop_without_name", True) and self.is_bare_stop(text) and \
                    self._music_of(room.id)["playing"]:
                logger.info(f"{room.name}: «{text}» — здесь играет музыка, выключаю")
                self.cmd_q.put(("cmd", room, f"{self.core.voiceAssNames[0]} {text}"))
            return
        with self.pending_lock:
            self.pending.append((time.time(), room, text, room.level))
            if self.pending_timer is None:
                self.pending_timer = threading.Timer(self.options["arbitration_ms"] / 1000, self._resolve_pending)
                self.pending_timer.start()

    def _resolve_pending(self):
        with self.pending_lock:
            items, self.pending, self.pending_timer = self.pending, [], None
        groups = []   # похожие фразы — одна команда
        for item in items:
            for g in groups:
                if difflib.SequenceMatcher(None, g[0][2], item[2]).ratio() > 0.6:
                    g.append(item)
                    break
            else:
                groups.append([item])
        for g in groups:
            best = max(g, key=lambda it: it[3])
            if len(g) > 1:
                logger.info(f"Фразу услышали в {[it[1].name for it in g]}, отвечаю в {best[1].name}")
            self.cmd_q.put(("cmd", best[1], best[2]))

    # --- выполнение команд: ядро Русланы не потокобезопасно, поэтому один поток ---
    def _command_loop(self):
        core = self.core
        while True:
            kind, room, text = self.cmd_q.get()
            try:
                if kind == "tick":
                    core._update_timers()
                    continue
                core.current_room = room
                if room is not None:
                    # ответы этой задачи не звучат, если в комнате с тех пор сказали «стоп»
                    self.cur_token = (room, getattr(text, "_token", room.epoch) if kind == "call" else room.epoch)
                    if kind == "cmd":
                        room.last_cmd = time.time()
                if kind == "call":
                    text()           # здесь text — функция (продолжение диалога после таймаута)
                else:
                    core.run_input_str(text)
                self.context_room = room if core.context is not None else None
                if hasattr(core, "on_phrase_done"):
                    core.on_phrase_done()
            except Exception as e:
                logger.exception(e)
            finally:
                if kind == "cmd":
                    if self.context_room is room and ("wake" in room.caps or "text" in room.caps):
                        # диалог продолжается (игра, вопрос): клиент со словом активации иначе не услышит ответ
                        # без «Руслана» — просим его послушать следующую фразу, как только договорит
                        room.send_json({"type": "wake"})
                    else:
                        room.send_json({"type": "idle"})

    def _ticker(self):
        while True:
            time.sleep(0.5)
            self.cmd_q.put(("tick", None, None))

    # --- ответы: в ту комнату, откуда пришла команда ---
    def _install_tts_router(self):
        core = self.core
        local_say = core.play_voice_assistant_speech   # уже с приглушением музыки из плагина Яндекс Музыки
        local_wav = core.play_wav
        self._local_say, self._local_wav = local_say, local_wav

        def routed(text):
            if self.say_everywhere and not self._in_broadcast:
                self.broadcast(text)
                return
            room = core.current_room
            if self._stopped(room):
                logger.info(f"{room.name}: «{text}» не озвучиваю — сказали «стоп»")
                return
            if room is None or room.local:
                return self._play_local(room, local_say, text)
            if not room.connected:
                logger.warning(f"{room} отключилась, ответ «{text}» не озвучен")
                return
            core.lastSay = text
            if "text" in room.caps:
                room.send_json({"type": "reply", "text": text})   # клиент в браузере: ответ и текстом
            if room.mute_voice:
                return                                              # в браузере выключен голос — только текст
            room.play_stream(self.synth_stream(text))

        def routed_wav(path):
            # звуки плагинов (сигнал таймера и т.п.) — тоже в комнату, а не в динамик приставки
            if self.say_everywhere and not self._in_broadcast:
                self._broadcast_audio(*limit_rate(*read_wav_mono16(path)),
                                      local_fn=lambda: self._local_wav_volume(path))
                return
            room = core.current_room
            if self._stopped(room):
                return
            if room is None or room.local:
                return self._play_local(room, self._local_wav_volume, path)
            if room.connected:
                room.play_pcm(*limit_rate(*read_wav_mono16(path)))

        core.play_voice_assistant_speech = routed
        core.play_wav = routed_wav
        core.say_in_all_rooms = self.broadcast

    def _stopped(self, room):
        tok_room, tok = self.cur_token
        return room is not None and tok_room is room and room.epoch != tok

    def _local_wav_volume(self, path):
        """Проиграть WAV на динамике приставки с громкостью local_volume."""
        volume = max(0, min(100, int(self.options.get("local_volume", 100))))
        if volume >= 100:
            return self._local_wav(path)
        tmp = os.path.join(self.core.tmpdir, f"vol_{threading.get_ident()}.wav")
        try:
            rate, pcm = read_wav_mono16(path)
            a = (np.frombuffer(pcm, dtype="<i2").astype(np.float32) * (volume / 100.0) ** 2).astype("<i2")
            with wave.open(tmp, "wb") as w:
                w.setnchannels(1)
                w.setsampwidth(2)
                w.setframerate(rate)
                w.writeframes(a.tobytes())
        except Exception as e:
            logger.debug(f"громкость: {e}")
            return self._local_wav(path)
        try:
            return self._local_wav(tmp)
        finally:
            try:
                os.unlink(tmp)
            except OSError:
                pass

    @staticmethod
    def _play_local(room, fn, arg):
        if room is not None:
            room.speaking = True
        try:
            return fn(arg)
        finally:
            if room is not None:
                room.speaking = False
                room.mute_until = time.time() + 0.4

    def synth(self, text):
        """Текст -> (частота, PCM s16le mono) через выбранный TTS Русланы (с кэшем)."""
        core = self.core
        if core.useTTSCache:
            path = core.get_tts_cache_file(text)
            os.makedirs(os.path.dirname(path), exist_ok=True)
        else:
            path = core.get_tempfilename() + ".wav"
        if not (core.useTTSCache and os.path.exists(path)):
            with self.boost:
                core.tts_to_filewav(text, path)
        elif core.useTTSCache:
            core.touch_cache_file(path)
        try:
            return read_wav_mono16(path)
        except Exception as e:
            logger.error(f"TTS не создал wav для «{text}»: {e}")
            return 16000, b""
        finally:
            if not core.useTTSCache and os.path.exists(path):
                os.unlink(path)

    def synth_stream(self, text):
        """Ответ по предложениям: (частота, PCM) кусками. Следующее предложение синтезируется,
        пока звучит предыдущее, — длинный ответ начинается почти так же быстро, как короткий."""
        parts = split_speech(text)
        if len(parts) <= 1:
            yield self.synth(text)
            return
        q = queue.Queue(maxsize=2)
        stop = threading.Event()

        def put(item):
            while not stop.is_set():
                try:
                    q.put(item, timeout=0.5)
                    return True
                except queue.Full:
                    pass
            return False

        def producer():
            try:
                for p in parts:
                    if stop.is_set() or not put(self.synth(p)):
                        return
            except Exception as e:
                logger.error(f"Озвучка «{text}»: {e}")
            finally:
                put(None)
        threading.Thread(target=producer, name="tts", daemon=True).start()
        first = True
        try:
            while True:
                item = q.get()
                if item is None:
                    return
                rate, pcm = item
                if not first and pcm:
                    yield rate, b"\x00\x00" * int(rate * 0.12)     # пауза между предложениями
                first = False
                yield rate, pcm
        finally:
            stop.set()          # клиент отключился посреди ответа — остальное не синтезируем

    def broadcast(self, text):
        """Озвучить во всех комнатах сразу (объявления)."""
        rate, pcm = self.synth(text)
        return self._broadcast_audio(rate, pcm, local_fn=lambda: self._local_say(text))

    def _broadcast_audio(self, rate, pcm, local_fn):
        rooms = [r for r in self.rooms.values() if r.connected]
        threads = [threading.Thread(target=r.play_pcm, args=(rate, pcm)) for r in rooms if not r.local]
        for t in threads:
            t.start()
        local = [r for r in rooms if r.local]
        if local:
            self._in_broadcast = True
            try:
                self._play_local(local[0], lambda _: local_fn(), None)
            finally:
                self._in_broadcast = False
        for t in threads:
            t.join()
        return len(rooms)

    # --- отложенные события (таймеры) звучат в той комнате, где их поставили ---
    def _install_room_timers(self):
        core = self.core
        orig_set_timer = core.set_timer

        def set_timer(duration, func_end, func_upd=None):
            room = core.current_room
            return orig_set_timer(duration, (self._fire_in_room, (room.id if room else None, func_end)), func_upd)

        core.set_timer = set_timer

    def _fire_in_room(self, core, arg):
        room_id, func = arg
        room = self.rooms.get(room_id) if room_id else None
        everywhere = False
        if room is None or not room.connected:
            others = [r for r in self.rooms.values() if r.connected]
            if room_id and others:
                logger.warning(f"Комната «{room_id}» отключилась — событие таймера озвучу во всех комнатах")
                everywhere = True
            room = None
        prev = core.current_room
        core.current_room, self.say_everywhere = room, everywhere
        try:
            core.call_ext_func(func)
        finally:
            core.current_room, self.say_everywhere = prev, False

    # --- кэш озвучки не должен съесть eMMC ---
    def _cache_cleaner(self):
        from utils.tts_cache_cleanup import cleanup
        while True:
            try:
                deleted, freed = cleanup(self.core.tts_cache_dir, self.options.get("tts_cache_max_mb", 0),
                                         self.options.get("tts_cache_max_days", 0))
                if deleted:
                    logger.info(f"Кэш озвучки: удалено {deleted} фраз, освобождено {freed / 1e6:.1f} МБ")
            except Exception as e:
                logger.warning(f"Очистка кэша озвучки: {e}")
            time.sleep(6 * 3600)

    # --- WebSocket ---
    async def handle_client(self, ws):
        path = ws.request.path.split("?")[0]
        if self.ui and path == "/ui":
            await self.ui.handle(ws)              # страница веб-интерфейса
            return
        if path == "/snap":
            await self._snap_bridge(ws)           # музыка для клиента в браузере
            return
        room = None
        try:
            hello = json.loads(await asyncio.wait_for(ws.recv(), timeout=10))
            if hello.get("type") != "hello":
                raise ValueError("первым сообщением должен быть hello")
            if self.options["token"] and hello.get("token") != self.options["token"]:
                await ws.send(json.dumps({"type": "error", "message": "bad token"}))
                logger.warning(f"Неверный токен от {ws.remote_address}")
                return
            if int(hello.get("rate", 16000)) != 16000:
                await ws.send(json.dumps({"type": "error", "message": "rate must be 16000"}))
                return
            room_id = str(hello.get("room") or ws.remote_address[0])
            client_name = str(hello.get("name") or room_id)
            name = (self.options.get("room_names") or {}).get(room_id) or client_name
            old = self.rooms.get(room_id)
            if old:
                old.close()
            room = Room(self, room_id, name, ws=ws)
            room.client_name = client_name
            room.info = {"fw": hello.get("fw"), "rssi": hello.get("rssi"), "reset": hello.get("reset"),
                         "drops": hello.get("drops"), "ip": ws.remote_address[0], "since": time.time(),
                         "client_name": client_name, "chip": hello.get("chip"), "psram": hello.get("psram"),
                         "mics": hello.get("mics")}
            room.caps = set(hello.get("caps") or [])
            room.mute_voice = bool(hello.get("text_only"))        # клиент в браузере: ответы только текстом
            room.info["target"] = str(hello.get("target") or "")      # esp32 / esp32s3 — для обновления прошивки
            try:
                room.server_ip = ws.local_address[0]                    # адрес сервера, который видит клиент
            except Exception:
                room.server_ip = ""
            room.info.update({k: hello[k] for k in MIC_KEYS if k in hello})
            if isinstance(hello.get("volume"), int):
                room.volume = max(0, min(100, hello["volume"]))
            self.rooms[room_id] = room
            await ws.send(json.dumps({"type": "welcome", "volume": room.volume, "name": name}, ensure_ascii=False))
            extra = ""
            if "rssi" in hello:
                extra = f", Wi-Fi {hello['rssi']} дБм, запуск: {hello.get('reset', '?')}, обрывов Wi-Fi: {hello.get('drops', 0)}"
            logger.warning(f"Подключилась комната «{name}» ({room_id}) с {ws.remote_address[0]}, "
                           f"прошивка {hello.get('fw')}{extra}")
            if isinstance(hello.get("rssi"), int) and hello["rssi"] < -75:
                logger.warning(f"«{name}»: слабый сигнал Wi-Fi ({hello['rssi']} дБм) — возможны обрывы")
            if "ПРОСАДКА" in str(hello.get("reset", "")):
                logger.warning(f"«{name}»: клиент перезагрузился из-за просадки питания — проверьте блок питания")

            async for msg in ws:
                if isinstance(msg, bytes):
                    room.feed(msg)
                    continue
                data = json.loads(msg)
                t = data.get("type")
                if t == "vad" and data.get("state") == "end":
                    room.end_segment(int(data.get("level", 0)))
                elif t == "vad" and data.get("state") == "start" and data.get("wake"):
                    room.audio_q.put("WAKE")
                elif t == "wake_word":
                    logger.info(f"{room.name}: клиент услышал слово активации")
                elif t == "music_status":
                    # клиент в браузере: что играет на его линии музыки (для строки плеера)
                    # в отдельном потоке: опрос mpv и snapserver занимает время, а этот цикл обслуживает всех
                    # клиентов и мост музыки — пока он стоит, звук в браузер не идёт
                    st = await asyncio.get_running_loop().run_in_executor(None, self._music_of, room.id)
                    await ws.send(json.dumps(st, ensure_ascii=False))
                elif t == "text":
                    room.level = int(data.get("level", 1 << 30))
                    room._phrase(str(data.get("text", "")).lower().strip(), bool(data.get("wake")))
                elif t == "meter":
                    room.live_level = int(data.get("level", 0))
                    room.info["noise"] = int(data.get("noise", 0))
                    room.info["gain"] = data.get("gain", room.info.get("gain"))
                    if "dsp" in data:                       # 3.9: нагрузка обработки звука, задержка эха
                        room.info["dsp"] = int(data["dsp"])
                    if "echo" in data:
                        room.info["echo_ms"] = data["echo"]
                elif t == "state":
                    room.info.update({k: data[k] for k in MIC_KEYS if k in data})
                    if "text_only" in data:
                        room.mute_voice = bool(data["text_only"])
                elif t == "ota":
                    # ход обновления прошивки: start / download (pct) / done / error (msg)
                    st = {"state": data.get("state"), "pct": int(data.get("pct") or 0),
                          "msg": str(data.get("msg") or ""), "version": (room.info.get("ota") or {}).get("version"),
                          "t": time.time()}
                    room.info["ota"] = st
                    if st["state"] == "done":
                        logger.warning(f"«{room.name}»: прошивка записана, клиент перезагружается")
                    elif st["state"] == "error":
                        logger.warning(f"«{room.name}»: обновление не удалось — {st['msg']}")
        except Exception as e:
            logger.info(f"Клиент {getattr(ws, 'remote_address', '?')}: {e}")
        finally:
            if room is not None:
                room.close()
                if self.rooms.get(room.id) is room:
                    del self.rooms[room.id]
                logger.warning(f"Комната «{room.name}» отключилась")

    def _music_of(self, room_id):
        st = {"type": "music", "playing": False, "paused": False, "what": ""}
        status = getattr(self.core, "music_status", None)
        if status is None:
            return st
        try:
            info = status()
            line = (info.get("rooms") or {}).get(room_id)
            for ln in info.get("lines") or []:
                if ln["id"] == line and ln.get("playing"):
                    st.update(playing=True, paused=bool(ln.get("paused")), what=ln.get("what") or "")
        except Exception as e:
            logger.debug(f"music_status: {e}")
        return st

    async def _snap_bridge(self, ws):
        """Мост WebSocket <-> TCP snapserver для клиента в браузере: браузер не умеет TCP, а snapserver
        по WebSocket (порт 1780) без HTTPS страница с HTTPS не откроет. Сообщения Snapcast идут как есть —
        по одному в кадре WebSocket; ключ — тот же, что у клиентов (?key=)."""
        import hmac
        import urllib.parse
        key = urllib.parse.parse_qs(urllib.parse.urlsplit(ws.request.path).query).get("key", [""])[0]
        token = self.options.get("token") or ""
        if token and not hmac.compare_digest(key.encode(), token.encode()):
            await ws.close(4001, "bad token")
            return
        try:
            reader, writer = await asyncio.wait_for(asyncio.open_connection(
                self.options.get("snap_host", "127.0.0.1"), int(self.options.get("snap_stream_port", 1704))), 5)
        except Exception as e:
            logger.info(f"Музыка в браузер: нет snapserver ({e})")
            await ws.close(4004, "no snapserver")
            return

        async def to_browser():
            while True:
                head = await reader.readexactly(26)
                size = int.from_bytes(head[22:26], "little")
                body = await reader.readexactly(size) if size else b""
                await ws.send(head + body)

        async def to_server():
            async for msg in ws:
                if isinstance(msg, bytes):
                    writer.write(msg)
                    await writer.drain()

        tasks = [asyncio.ensure_future(to_browser()), asyncio.ensure_future(to_server())]
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for t in tasks:
                t.cancel()
            writer.close()

    def _ssl_context(self):
        """Сертификат для HTTPS-порта: свой, на 10 лет (options/https.crt, .key). Браузер один раз предупредит."""
        import ssl
        import subprocess
        crt, key = os.path.join(ROOT, "options", "https.crt"), os.path.join(ROOT, "options", "https.key")
        if not (os.path.isfile(crt) and os.path.isfile(key)):
            try:
                subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "3650",
                                "-subj", "/CN=ruslana", "-keyout", key, "-out", crt],
                               check=True, capture_output=True, timeout=120)
                os.chmod(key, 0o600)
                logger.warning("Создан сертификат для HTTPS: options/https.crt")
            except Exception as e:
                logger.warning(f"HTTPS выключен: не удалось создать сертификат (нужен openssl): {e}")
                return None
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(crt, key)
        return ctx

    async def serve(self):
        from websockets.asyncio.server import serve
        self.loop = asyncio.get_running_loop()
        if self.options.get("local_room"):
            self._start_local_room(self.options["local_room"])
        kw = dict(max_size=2 ** 20, ping_interval=20, ping_timeout=20,
                  process_request=self.ui.process_request if self.ui else None)
        https = int(self.options.get("https_port") or 0)
        ctx = self._ssl_context() if https and self.ui else None
        if ctx is not None:
            try:
                await serve(self.handle_client, self.options["host"], https, ssl=ctx, **kw)
                logger.warning(f"Клиент в браузере (с микрофоном): https://<IP приставки>:{https}/client")
            except OSError as e:
                logger.warning(f"HTTPS-порт {https} занят: {e}")
        async with serve(self.handle_client, self.options["host"], self.options["port"], **kw) as srv:
            print(f"Сервер комнат Русланы слушает ws://{self.options['host']}:{self.options['port']}/")
            if self.ui:
                asyncio.ensure_future(self.ui.ticker())
                logger.warning(f"Веб-интерфейс: http://<IP приставки>:{self.options['port']}/")
            if not self.options["token"]:
                print("ВНИМАНИЕ: token не задан в options/rooms.json — подключиться может любой в сети")
            await srv.serve_forever()

    # --- микрофон самой приставки как ещё одна комната ---
    def _start_local_room(self, name):
        import sounddevice as sd
        name = (self.options.get("room_names") or {}).get("local") or name
        room = Room(self, "local", name, local=True)
        room.info = {"fw": "микрофон и динамик этого компьютера", "since": time.time()}
        room.volume = int(self.options.get("local_volume", 100))
        self.rooms["local"] = room
        levels = []

        def callback(indata, frames, t, status):
            samples = np.frombuffer(bytes(indata), dtype=np.int16).astype(np.float32)
            gain_db = float(self.options.get("local_mic_gain_db", 0) or 0)
            if gain_db:
                samples = np.clip(samples * 10 ** (gain_db / 20), -32768, 32767)
            pcm = samples.astype("<i2").tobytes()
            rms = int(np.sqrt(np.mean(samples ** 2)))
            room.live_level = rms                  # для индикатора в веб-интерфейсе
            levels.append(rms)
            del levels[:-12]                       # ~3 секунды по 0.25 с
            room.level = max(levels)
            room.feed(pcm)

        def run():
            try:
                with sd.RawInputStream(samplerate=16000, blocksize=4000, device=self.options.get("local_device"),
                                       dtype="int16", channels=1, callback=callback):
                    logger.warning(f"Локальный микрофон слушает как комната «{name}» "
                                   f"(устройство: {sd.query_devices(self.options.get('local_device'), 'input')['name']})")
                    while True:
                        time.sleep(1)
            except Exception as e:
                logger.error(f"Не удалось открыть микрофон приставки: {e}. Устройства ввода:\n"
                             + "\n".join(f"  {i}: {d['name']}" for i, d in enumerate(sd.query_devices())
                                          if d["max_input_channels"] > 0)
                             + "\nУкажите номер или часть имени в options/rooms.json -> \"local_device\"")

        threading.Thread(target=run, name="local-mic", daemon=True).start()


def read_wav_mono16(path):
    with wave.open(path, "rb") as w:
        rate, ch, width = w.getframerate(), w.getnchannels(), w.getsampwidth()
        raw = w.readframes(w.getnframes())
    if width == 2:
        a = np.frombuffer(raw, dtype=np.int16).astype(np.int32)
    elif width == 4:
        a = (np.frombuffer(raw, dtype=np.int32) >> 16).astype(np.int32)
    elif width == 1:
        a = (np.frombuffer(raw, dtype=np.uint8).astype(np.int32) - 128) << 8
    else:
        raise ValueError(f"неподдерживаемая разрядность {width * 8} бит")
    if ch > 1:
        a = a.reshape(-1, ch).mean(axis=1).astype(np.int32)
    return rate, np.clip(a, -32768, 32767).astype("<i2").tobytes()


def split_speech(text, min_len=25, first_max=60):
    """Ответ -> куски для озвучки по частям.
    Первый кусок — как можно короче: от его синтеза зависит, через сколько Руслана начнёт говорить
    («Правила игры.» — отдельно; длинное первое предложение режется по запятой).
    Дальше короткие предложения склеиваются со следующим, чтобы не дробить интонацию."""
    parts = [p.strip() for p in re.split(r"(?<=[.!?…])\s+", (text or "").strip()) if p.strip()]
    out = []
    for p in parts:
        # первое склеиваем, только если оно совсем короткое («Да.», «Хорошо.»)
        limit = 8 if len(out) == 1 else min_len
        if out and len(out[-1]) < limit:
            out[-1] += " " + p
        else:
            out.append(p)
    if out and len(out[0]) > first_max:
        first = out[0]
        cut = -1
        for m in re.finditer(r"[,;:—–]\s", first):
            if 15 <= m.end() <= first_max:
                cut = m.end()
        if cut > 0 and len(first) - cut >= 10:
            out[0:1] = [first[:cut].strip(), first[cut:].strip()]
    return out


def resample(rate, pcm, to_rate):
    if rate == to_rate or not pcm:
        return rate, pcm
    a = np.frombuffer(pcm, dtype="<i2").astype(np.float32)
    n = int(len(a) * to_rate / rate)
    out = np.interp(np.arange(n) * (rate / to_rate), np.arange(len(a)), a)
    return to_rate, np.clip(out, -32768, 32767).astype("<i2").tobytes()


def limit_rate(rate, pcm, max_rate=22050):
    """44,1/48 кГц -> 22,05 кГц: клиенту хватает, а поток вдвое меньше (буфер ESP32 небольшой)."""
    if rate <= max_rate or not pcm:
        return rate, pcm
    a = np.frombuffer(pcm, dtype="<i2").astype(np.float32)
    n = int(len(a) * max_rate / rate)
    out = np.interp(np.arange(n) * (rate / max_rate), np.arange(len(a)), a)
    return max_rate, np.clip(out, -32768, 32767).astype("<i2").tobytes()


def main():
    parser = argparse.ArgumentParser(description="Руслана: сервер для клиентов в комнатах")
    parser.add_argument("--local-room", help="использовать микрофон приставки как комнату с этим именем")
    parser.add_argument("--port", type=int)
    parser.add_argument("--dump-audio", metavar="ПАПКА", help="сохранять звук каждой фразы в WAV (отладка)")
    args = parser.parse_args()

    os.makedirs(os.path.dirname(OPTIONS_FILE), exist_ok=True)
    if not os.path.exists(OPTIONS_FILE) and os.path.exists(OLD_OPTIONS_FILE):
        os.replace(OLD_OPTIONS_FILE, OPTIONS_FILE)    # переезд из корня в options/
    options = load_options(options_file=OPTIONS_FILE, default_options=DEFAULT_OPTIONS)
    try:
        os.chmod(OPTIONS_FILE, 0o600)                 # там ключ клиентов
    except OSError:
        pass
    # до 3.7.2 у клиентов было 0,4 с звука перед фразой, предел 12 с совпадал с их пределом; теперь 0,6 с —
    # фразу на пределе резало надвое (хвост — «тишина»). Старый сохранённый предел поднимаем.
    if int(options.get("max_segment_sec") or 0) < 15:
        options["max_segment_sec"] = 15
    if args.local_room is not None:
        options["local_room"] = args.local_room
    if args.port:
        options["port"] = args.port
    if args.dump_audio:
        options["dump_audio"] = args.dump_audio

    # ядро Русланы настраивает свои логи само; у сервера комнат — свой вывод, чтобы видеть распознанные фразы
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter("%(asctime)s [комнаты] %(message)s", "%H:%M:%S"))
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    logger.propagate = False
    server = RoomServer(options)
    try:
        asyncio.run(server.serve())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
