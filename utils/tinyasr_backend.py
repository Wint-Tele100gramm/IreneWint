# Распознавание речи TinyASR (github.com/dkaraush/tinyasr, GPL-3.0-or-later): Zipformer2, веса int4 (~46 МБ в памяти),
# модель en-ru-uk. Библиотека на Rust, здесь — через её C API (ctypes): libtinyasr.so собирает
# scripts/rk3528/get_tinyasr.sh, он же кладёт модель в model-tinyasr/.
#
# Тот же интерфейс сессии, что у SherpaBackend (utils/asr_backends.py):
#   accept(pcm_s16le) -> (final_text | None, partial_text)
#   finish()          -> final_text
# Во время фразы — потоковый текст (жадный поиск, для «стоп» и индикатора); в конце фразы библиотека делает второй,
# полный проход по всей фразе с лучевым поиском — он и идёт в команды.
# TinyASR пишет с пунктуацией, заглавными и цифрами: командам Русланы отдаём, как у Vosk, — строчными, без знаков,
# числа словами («на 20 минут» -> «на двадцать минут»). Текст со знаками — в session.raw (журнал, будущие подсказки).

import ctypes
import json
import logging
import os
import re
import threading
import time

import numpy as np

logger = logging.getLogger(__name__)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _lib(path):
    lib = ctypes.CDLL(path)
    P, S, U, F, INT = ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint32, ctypes.c_float, ctypes.c_int
    lib.tinyasr_version.restype = U
    lib.tinyasr_load_file.argtypes = [S, S, ctypes.c_char_p, ctypes.c_size_t]
    lib.tinyasr_load_file.restype = P
    lib.tinyasr_set_threads.argtypes = [P, U]
    lib.tinyasr_free.argtypes = [P]
    lib.tinyasr_session_new.argtypes = [P, S, P, U, INT, ctypes.c_char_p, ctypes.c_size_t]
    lib.tinyasr_session_new.restype = P
    lib.tinyasr_session_push.argtypes = [P, ctypes.POINTER(F), ctypes.c_size_t]
    lib.tinyasr_session_push.restype = S
    lib.tinyasr_session_finish.argtypes = [P]
    lib.tinyasr_session_finish.restype = S
    lib.tinyasr_session_set_context.argtypes = [P, S, S, S, F]
    lib.tinyasr_session_free.argtypes = [P]
    return lib


def find_lib():
    for p in (os.environ.get("TINYASR_LIB", ""), os.path.join(ROOT, "model-tinyasr", "libtinyasr.so"),
              os.path.join(ROOT, "lib", "libtinyasr.so")):
        if p and os.path.isfile(p):
            return p
    raise FileNotFoundError("нет libtinyasr.so — запустите bash scripts/rk3528/get_tinyasr.sh")


_PUNCT = re.compile(r"[^\w\s-]|_", re.U)


def plain(text: str) -> str:
    """Как у Vosk: строчными, без знаков, числа словами."""
    from utils.all_num_to_text import all_num_to_text
    t = (text or "").replace("…", " ").replace("—", " ").replace("–", " ")
    if re.search(r"\d", t):
        t = re.sub(r"(\d)[.,:](\d)", r"\1 \2", t)              # 7:30, 2.5 — отдельными числами
        t = re.sub(r"(\d)\s*%", r"\1 процентов", t)
        t = all_num_to_text(t)
    t = _PUNCT.sub(" ", t.lower())
    t = re.sub(r"(?<!\w)-|-(?!\w)", " ", t)
    return re.sub(r"\s+", " ", t).strip()


class TinyAsrBackend:
    name = "tinyasr"

    def __init__(self, model_dir="model-tinyasr", threads=2, beam=4, low_cpu=True, lang="ru"):
        model_dir = model_dir if os.path.isabs(model_dir) else os.path.join(ROOT, model_dir)
        asr = next((os.path.join(model_dir, f) for f in sorted(os.listdir(model_dir)) if f.endswith(".tzf")), None) \
            if os.path.isdir(model_dir) else None
        vad = os.path.join(model_dir, "silero_vad.onnx")
        if not asr or not os.path.isfile(vad):
            raise FileNotFoundError(f"в {model_dir} нет модели .tzf и silero_vad.onnx — bash scripts/rk3528/get_tinyasr.sh")
        self.lib = _lib(find_lib())
        err = ctypes.create_string_buffer(512)
        t0 = time.time()
        self.m = self.lib.tinyasr_load_file(asr.encode(), vad.encode(), err, len(err))
        if not self.m:
            raise RuntimeError(f"TinyASR не загрузил модель: {err.value.decode(errors='replace')}")
        if threads > 1:
            self.lib.tinyasr_set_threads(self.m, int(threads))
        self.lang, self.beam, self.low_cpu = lang.encode(), int(beam), bool(low_cpu)
        self.context = ("", "")                    # (имена ассистента, слова дома) — подсказки распознаванию
        self.context_fn = None                     # () -> (имена, слова): сервер комнат даёт имя и названия из HA
        self._ctx_t = 0.0
        self.lock = threading.Lock()               # декодируем по очереди, как у Vosk
        self.model_file = os.path.basename(asr)
        logger.info(f"TinyASR {self.lib.tinyasr_version()}: {self.model_file} за {time.time() - t0:.1f} с, "
                    f"потоков {threads}, луч {beam}{', экономно' if low_cpu else ''}")

    def set_context(self, names="", words=""):
        """Подсказки: имя ассистента (самый высокий приоритет) и слова дома (зоны, устройства)."""
        self.context = (names or "", words or "")

    def get_context(self):
        if self.context_fn is not None and time.time() - self._ctx_t > 600:
            self._ctx_t = time.time()
            try:
                self.context = self.context_fn()
            except Exception as e:
                logger.info(f"TinyASR: подсказки не собраны ({e})")
        return self.context

    def session(self, endpointing=True):
        return _TinySession(self, endpointing)


class _TinySession:
    def __init__(self, backend, endpointing):
        self.b = backend
        self.endpointing = endpointing
        self.s = None
        self.words = []                            # окончательные слова этой фразы (со знаками)
        self.raw = ""
        self._new()

    def _new(self):
        if self.s:
            self.b.lib.tinyasr_session_free(self.s)
        err = ctypes.create_string_buffer(512)
        self.s = self.b.lib.tinyasr_session_new(self.b.m, self.b.lang, None, self.b.beam, int(self.b.low_cpu),
                                                err, len(err))
        if not self.s:
            raise RuntimeError(f"TinyASR: {err.value.decode(errors='replace')}")
        names, words = self.b.get_context()
        if names or words:
            self.b.lib.tinyasr_session_set_context(self.s, names.encode(), words.encode(), None, 0.0)
        self.words = []

    def _events(self, out):
        """JSON событий -> (окончательный текст или None, частичный текст)."""
        if not out:
            return None, ""
        try:
            ev = json.loads(out)
        except ValueError:
            return None, ""
        partial, ended = None, False
        for e in ev:
            t = e.get("type")
            if t == "commit":
                self.words += [w.get("text", "") for w in e.get("words", [])]
            elif t == "replace":
                self.words = [w.get("text", "") for w in e.get("words", [])]
            elif t == "partial":
                partial = [w.get("text", "") for w in e.get("open", []) + e.get("tail", [])]
            elif t == "eou" and float(e.get("p", 0)) > 0.5:
                ended = True
        text = " ".join(self.words + (partial or []))
        return ended, text

    def accept(self, pcm: bytes):
        x = (np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0)
        with self.b.lock:
            out = self.b.lib.tinyasr_session_push(self.s, x.ctypes.data_as(ctypes.POINTER(ctypes.c_float)), len(x))
        ended, text = self._events(out)
        # конец фразы по паузе нужен только микрофону приставки; клиентам ESP32 его сообщает их VAD
        if self.endpointing and ended and self.words:
            return self._final(), ""
        return None, plain(text)

    def _final(self):
        self.raw = " ".join(w for w in self.words if w).strip()
        self._new()
        return plain(self.raw)

    def finish(self):
        with self.b.lock:
            out = self.b.lib.tinyasr_session_finish(self.s)
        self._events(out)
        return self._final()

    def __del__(self):
        try:
            if self.s:
                self.b.lib.tinyasr_session_free(self.s)
        except Exception:
            pass
