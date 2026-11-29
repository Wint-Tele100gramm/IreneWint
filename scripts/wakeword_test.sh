#!/usr/bin/env bash
# Собирает scripts/wakeword_test.cpp (проверка модели слова активации на компьютере). Аргумент — папка
# библиотеки Chirale_TensorFlowLite (git clone https://github.com/spaziochirale/Chirale_TensorFlowLite.git).
set -euo pipefail
LIB="${1:?укажите папку Chirale_TensorFlowLite}/src"
REPO="$(cd "$(dirname "$0")/.." && pwd)"
OUT="${2:-$REPO/wakeword_test}"
BUILD="$(mktemp -d)"
trap 'rm -rf "$BUILD"' EXIT
# всё, кроме привязки к Arduino
mapfile -t SRC < <(find "$LIB/tensorflow" "$LIB/third_party" \( -name '*.c' -o -name '*.cpp' \) \
                   ! -name system_setup.cpp ! -path '*/kissfft/tools/*' 2>/dev/null)
FLAGS=(-O2 -I"$LIB" -I"$LIB/third_party/flatbuffers/include" -I"$LIB/third_party/gemmlowp" -I"$LIB/third_party/ruy"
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
  [ $((i % 8)) -eq 0 ] && wait
done
wait
c++ -std=c++17 "${FLAGS[@]}" -I"$REPO/esp32_client/RuslanaClient" "$REPO/scripts/wakeword_test.cpp" "${objs[@]}" -o "$OUT"
echo "Готово: $OUT"
