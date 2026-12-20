# Голос Русланы: Piper (VITS) через sherpa-onnx — лёгкая замена Silero для слабых приставок.
# Без PyTorch: библиотека sherpa-onnx уже стоит для распознавания речи, добавляется только модель
# (~65 МБ на диске, ~90–140 МБ в памяти против ~300–400 МБ у Silero). Звучит проще Silero.
#
# Модель ставит scripts/rk3528/get_tts_piper.sh (по умолчанию ru_RU-irina-medium) в models/piper/<голос>/.
# Включается так: «Настройки» → «Голос» → «Движок озвучки: Piper», и перезапуск.
# Piper в sherpa-onnx 2.x работает только с версиями до 2.0 (в 2.0 убрали espeak-ng) — скрипт это проверит.

import glob
import logging
import os
import re
import threading
import time
import wave

from vacore import VACore

modname = os.path.basename(__file__)[:-3]
logger = logging.getLogger(__name__)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MODEL_DIR = os.path.join(ROOT, "models", "piper")
VOICES = ["ru_RU-irina-medium", "ru_RU-denis-medium", "ru_RU-dmitri-medium", "ru_RU-ruslan-medium"]

_tts = None
_lock = threading.Lock()


def start(core: VACore):
    return {
        "name": "TTS Piper",
        "version": "1.0",
        "require_online": False,
        "description": "Лёгкая озвучка Piper через sherpa-onnx, без PyTorch. ID: piper.",
        "default_options": {
            "voice": "ru_RU-irina-medium",
            "speed": 1.0,              # 1.0 — обычная; 1.15 — быстрее
            "threads": max(1, min(2, (os.cpu_count() or 2) - 1)),
        },
        "tts": {
            "piper": (init, None, towavfile),
        },
    }


def start_with_options(core: VACore, manifest: dict):
    pass


def installed_voices():
    return sorted(os.path.basename(os.path.dirname(p)) for p in glob.glob(os.path.join(MODEL_DIR, "*", "*.onnx")))


def load(voice: str, threads: int):
    import sherpa_onnx
    d = os.path.join(MODEL_DIR, voice)
    onnx = sorted(glob.glob(os.path.join(d, "*.onnx")))
    if not onnx:
        raise FileNotFoundError(f"нет голоса {d} — запустите bash scripts/rk3528/get_tts_piper.sh {voice}")
    cfg = sherpa_onnx.OfflineTtsConfig(
        model=sherpa_onnx.OfflineTtsModelConfig(
            vits=sherpa_onnx.OfflineTtsVitsModelConfig(
                model=onnx[0], tokens=os.path.join(d, "tokens.txt"), data_dir=os.path.join(d, "espeak-ng-data")),
            num_threads=max(1, int(threads)), provider="cpu"),
        max_num_sentences=2)
    return sherpa_onnx.OfflineTts(cfg)


def init(core: VACore):
    global _tts
    o = core.plugin_options(modname)
    t0 = time.time()
    _tts = load(o.get("voice") or VOICES[0], o.get("threads", 2))
    pcm, _ = synth(o, "Привет.")
    if not pcm:
        raise RuntimeError("Piper не озвучил текст: sherpa-onnx 2.x без espeak-ng — "
                           "запустите bash scripts/rk3528/get_tts_piper.sh (поставит подходящую версию)")
    logger.info(f"Голос Piper {o.get('voice')} загружен за {time.time() - t0:.1f} с")


def clean_text(text: str) -> str:
    text = (text or "").replace("+", "").replace("—", ",").replace("–", ",").replace("…", ".")
    text = re.sub(r"[^ЁА-Яа-яё,.?!;:()\- ]", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def synth(options: dict, text: str, tts=None):
    """Текст -> (PCM 16 бит моно, частота)."""
    import numpy as np
    tts = tts or _tts
    with _lock:
        audio = tts.generate(text, sid=0, speed=float(options.get("speed", 1.0) or 1.0))
    a = np.asarray(audio.samples, dtype=np.float32)
    return np.clip(a * 32767.0, -32768, 32767).astype("<i2").tobytes(), int(audio.sample_rate or 22050)


def towavfile(core: VACore, text_to_speech: str, wavfile: str):
    o = core.plugin_options(modname)
    text = clean_text(core.normalize(text_to_speech)) or "."
    t0 = time.time()
    pcm, rate = synth(o, text)
    if not pcm:
        rate, pcm = 22050, b"\x00\x00" * 4410
    with wave.open(wavfile, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm)
    took = time.time() - t0
    dur = len(pcm) / 2 / rate
    logger.info(f"Piper: {dur:.1f} с речи за {took:.2f} с (в {dur / max(took, 1e-3):.1f} раза быстрее речи)")
