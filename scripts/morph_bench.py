#!/usr/bin/env python3
"""Сколько памяти и времени берёт словарь форм слов (pymorphy3) на этой машине.

    .venv/bin/python scripts/morph_bench.py

Показывает: память процесса до и после загрузки словаря, время загрузки, время разбора одного слова
и как Руслана будет сравнивать слова (начальная форма и ключ для названий комнат и устройств).
"""
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def rss_mb():
    with open("/proc/self/status") as f:
        for line in f:
            if line.startswith("VmRSS:"):
                return int(line.split()[1]) / 1024
    return 0.0


before = rss_mb()
from utils import morph  # noqa: E402

t0 = time.time()
ok = morph.load()
load_s = time.time() - t0
after = rss_mb()
if not ok:
    print(f"Словарь не загрузился ({morph.status()}): .venv/bin/pip install pymorphy3")
    sys.exit(1)
print(f"Загрузка словаря: {load_s:.1f} с, память процесса {before:.0f} -> {after:.0f} МБ (+{after - before:.0f} МБ)")

words = ("включите выключи поставьте расскажите погоду окон окна спальне кухне гостиной детской люстру "
         "светильники шторы таймер минут градусов музыку песню исполнителя радио жанр следующий громче").split()
t0 = time.time()
n = 0
for _ in range(20):
    for w in words:
        morph.lemma.__wrapped__(w)          # без кэша: честное время разбора
        n += 1
per_ms = (time.time() - t0) / n * 1000
print(f"Разбор слова: {per_ms:.2f} мс (команда из 5 слов — {per_ms * 5:.1f} мс; повторные слова — из кэша)")
print(f"Память после разбора: {rss_mb():.0f} МБ")
print()
for w in ["включите", "поставьте", "окон", "в", "спальне", "гостиной", "душе", "люстру", "светильники"]:
    print(f"  {w:12} -> {morph.lemma(w):12} ключ {morph.stem(w)}")
