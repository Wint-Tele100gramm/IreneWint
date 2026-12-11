#!/usr/bin/env bash
# Модели узнавания по голосу (CAM++ из 3D-Speaker в формате sherpa-onnx) -> models/speaker/
#   zh_en_16k-common_advanced — 28 МБ, вектор 192 (обучена на 200 тыс. голосов, китайский и английский)
#   en_voxceleb               — 30 МБ, вектор 512 (VoxCeleb)
# Голос от языка почти не зависит; какая лучше на русском и ваших клиентах — покажет scripts/speaker_bench.py
set -euo pipefail
DIR="$(cd "$(dirname "$0")/../.." && pwd)/models/speaker"
URL=https://github.com/k2-fsa/sherpa-onnx/releases/download/speaker-recongition-models
mkdir -p "$DIR"
for m in 3dspeaker_speech_campplus_sv_zh_en_16k-common_advanced 3dspeaker_speech_campplus_sv_en_voxceleb_16k; do
  if [ -s "$DIR/$m.onnx" ]; then echo "есть: $m"; continue; fi
  echo "==> $m"
  curl -fL --retry 3 -o "$DIR/$m.onnx.part" "$URL/$m.onnx" && mv "$DIR/$m.onnx.part" "$DIR/$m.onnx"
done
ls -la "$DIR"
