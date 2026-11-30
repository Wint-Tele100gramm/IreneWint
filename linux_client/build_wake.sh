#!/usr/bin/env bash
# Собирает слово активации для консольного клиента: linux_client/wake/ruslana_wake.
# Нужны git и g++ (sudo apt install git g++). На слабой приставке — 5–20 минут, один раз.
# Модель — та же, что в прошивке ESP32-S3 (esp32_client/RuslanaClient/wake_model.h); свою модель
# сначала превратите в заголовок: python3 scripts/wakeword_header.py модель.tflite модель.json
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
REPO="$(cd "$HERE/.." && pwd)"
LIB="${TFLM_DIR:-$HOME/.cache/ruslana/Chirale_TensorFlowLite}"
for t in git c++ cc; do
  command -v $t >/dev/null || { echo "Нужен $t: sudo apt install git g++"; exit 1; }
done
if [ ! -d "$LIB/src/tensorflow" ]; then
  echo "==> Скачиваю TensorFlow Lite Micro (библиотека Chirale_TensorFlowLite 2.0.0)"
  mkdir -p "$(dirname "$LIB")"
  git clone --depth 1 -b v2.0.0 https://github.com/spaziochirale/Chirale_TensorFlowLite.git "$LIB" \
    || git clone --depth 1 https://github.com/spaziochirale/Chirale_TensorFlowLite.git "$LIB"
fi
echo "==> Сборка (на слабой приставке — до 20 минут)"
# armv7 (32-бит): быстрые инструкции NEON, если процессор их умеет
case "$(uname -m)" in
  armv7*) grep -qw neon /proc/cpuinfo && export EXTRA_CFLAGS="-mfpu=neon -mfloat-abi=hard" ;;
esac
bash "$REPO/scripts/wakeword_test.sh" "$LIB" "$HERE/wake/ruslana_wake" "$HERE/wake/ruslana_wake.cpp"
echo "Проверка:"
"$HERE/wake/ruslana_wake" < /dev/null | head -1
