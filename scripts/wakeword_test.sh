#!/usr/bin/env bash
# Собирает scripts/wakeword_test.cpp (проверка модели слова активации на компьютере). Аргумент — папка
# библиотеки Chirale_TensorFlowLite (git clone https://github.com/spaziochirale/Chirale_TensorFlowLite.git).
# Необязательные: 2-й — куда положить программу, 3-й — другой main (так собирается linux_client/wake/ruslana_wake).
set -euo pipefail
LIB="${1:?укажите папку Chirale_TensorFlowLite}/src"
REPO="$(cd "$(dirname "$0")/.." && pwd)"
OUT="${2:-$REPO/wakeword_test}"
MAIN="${3:-$REPO/scripts/wakeword_test.cpp}"
# компилятор на файл TensorFlow — до ~200 МБ памяти: на слабой приставке параллельно не больше, чем влезет
MEM_MB=$(awk '/MemAvailable/ {print int($2/1024)}' /proc/meminfo 2>/dev/null || echo 1024)
JOBS=$(nproc 2>/dev/null || echo 2)
[ $((MEM_MB / 250)) -lt "$JOBS" ] && JOBS=$((MEM_MB / 250))
[ "$JOBS" -lt 1 ] && JOBS=1
BUILD="$(mktemp -d)"
trap 'rm -rf "$BUILD"' EXIT
# всё, кроме привязки к Arduino
mapfile -t SRC < <(find "$LIB/tensorflow" "$LIB/third_party" \( -name '*.c' -o -name '*.cpp' \) \
                   ! -name system_setup.cpp ! -path '*/kissfft/tools/*' 2>/dev/null)
FLAGS=(-O2 ${EXTRA_CFLAGS:-} -I"$LIB" -I"$LIB/third_party/flatbuffers/include" -I"$LIB/third_party/gemmlowp" -I"$LIB/third_party/ruy"
       -I"$LIB/third_party/kissfft" -DTF_LITE_STATIC_MEMORY -DARDUINO=100 -DARDUINO_EXCLUDE_CODE -w)
objs=()
i=0
for f in "${SRC[@]}"; do
  o="$BUILD/$i.o"; i=$((i + 1))
  case "$f" in
    *.c) cc "${FLAGS[@]}" -c "$f" -o "$o" ;;
    *)   c++ -std=c++17 "${FLAGS[@]}" -c "$f" -o "$o" ;;
  esac || { echo "!! не собрался $f"; exit 1; } &
  objs+=("$o")
  [ $((i % JOBS)) -eq 0 ] && wait
done
wait
c++ -std=c++17 "${FLAGS[@]}" -I"$REPO/esp32_client/RuslanaClient" "$MAIN" "${objs[@]}" -o "$OUT"
echo "Готово: $OUT"
