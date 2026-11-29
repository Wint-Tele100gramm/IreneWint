#!/usr/bin/env python3
"""Модель слова активации (microWakeWord) -> esp32_client/RuslanaClient/wake_model.h для прошивки с WAKE_WORD 1.

    python3 scripts/wakeword_header.py esp32_client/wakeword/ruslana.json

Берёт файл .json (как у моделей ESPHome: wake_word, model, micro.probability_cutoff, sliding_window_size,
tensor_arena_size) и лежащий рядом .tflite. Свою модель (переобученную или с другим словом) кладут так же и
запускают скрипт — заголовок перезаписывается, остаётся пересобрать прошивку.
"""
import argparse
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_OUT = os.path.join(ROOT, "esp32_client", "RuslanaClient", "wake_model.h")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("manifest", help="файл .json модели microWakeWord")
    ap.add_argument("-o", "--out", default=DEFAULT_OUT, help="куда записать заголовок")
    a = ap.parse_args()
    with open(a.manifest, encoding="utf-8") as f:
        man = json.load(f)
    if man.get("type") != "micro" or int(man.get("version", 1)) < 2:
        sys.exit("Нужна модель microWakeWord версии 2 (\"type\": \"micro\", \"version\": 2)")
    micro = man.get("micro") or {}
    model_path = os.path.join(os.path.dirname(os.path.abspath(a.manifest)), man["model"])
    with open(model_path, "rb") as f:
        data = f.read()
    if data[4:8] != b"TFL3":
        sys.exit(f"{model_path}: это не модель TensorFlow Lite")
    if int(micro.get("feature_step_size", 10)) != 10:
        sys.exit("Прошивка считает признаки с шагом 10 мс — модель обучена с другим шагом")
    word = str(man.get("wake_word") or "")
    cutoff = float(micro.get("probability_cutoff", 0.85))
    window = int(micro.get("sliding_window_size", 5))
    arena = int(micro.get("tensor_arena_size", 30000))
    lines = [", ".join(f"0x{b:02x}" for b in data[i:i + 16]) for i in range(0, len(data), 16)]
    with open(a.out, "w", encoding="utf-8") as f:
        f.write(f"// Модель слова активации «{word}» (microWakeWord). Создан scripts/wakeword_header.py из "
                f"{os.path.basename(a.manifest)} — не правьте руками.\n")
        f.write("#pragma once\n#include <stdint.h>\n\n")
        f.write(f"#define WAKE_MODEL_WORD    \"{word}\"\n")
        f.write(f"#define WAKE_MODEL_CUTOFF  {round(cutoff * 100)}      // порог, % (probability_cutoff)\n")
        f.write(f"#define WAKE_MODEL_WINDOW  {window}       // окно усреднения, выходов модели (sliding_window_size)\n")
        f.write(f"#define WAKE_MODEL_ARENA   {arena}   // память под тензоры, байт (tensor_arena_size)\n\n")
        f.write(f"alignas(16) static const uint8_t wake_model[{len(data)}] = {{\n  ")
        f.write(",\n  ".join(lines))
        f.write("\n};\n")
    print(f"{a.out}: «{word}», {len(data)} байт, порог {cutoff}, окно {window}, память {arena} байт")


if __name__ == "__main__":
    main()
