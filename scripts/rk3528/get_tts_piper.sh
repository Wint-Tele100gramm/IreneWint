#!/usr/bin/env bash
# Лёгкий голос Русланы — Piper (VITS) через sherpa-onnx, без PyTorch. Для слабых приставок (1–2 ГБ памяти):
# ~90–140 МБ в памяти против ~300–400 МБ у Silero, звучит проще.
#     bash scripts/rk3528/get_tts_piper.sh                       # голос ru_RU-irina-medium (женский)
#     bash scripts/rk3528/get_tts_piper.sh ru_RU-denis-medium    # мужские: denis, dmitri, ruslan
# Потом: страница Русланы → «Настройки» → «Голос» → движок «Piper» → перезапуск.
# Silero можно совсем выключить («Настройки» → «Модули») — тогда PyTorch не загрузится.

set -euo pipefail
REPO="$(cd "$(dirname "$0")/../.." && pwd)"
PY="$REPO/.venv/bin/python"
VOICE="${1:-ru_RU-irina-medium}"

[ -x "$PY" ] || { echo "!! Нет $PY — сначала установите Руслану (scripts/rk3528/install.sh)"; exit 1; }

PIP=("$REPO/.venv/bin/pip" --timeout 120 --retries 5)
if env | grep -qiE '^(all|https?)_proxy=socks' && \
   env -u ALL_PROXY -u all_proxy -u HTTPS_PROXY -u https_proxy curl -sS -o /dev/null --max-time 15 https://pypi.org/simple/pip/; then
  PIP=(env -u ALL_PROXY -u all_proxy -u HTTPS_PROXY -u https_proxy -u HTTP_PROXY -u http_proxy "${PIP[@]}")
fi

# В sherpa-onnx 2.0 убрали espeak-ng, без него голоса Piper молчат. Распознаванию речи версия 1.13 подходит так же.
VER="$("$PY" -c 'import sherpa_onnx; print(sherpa_onnx.__version__)' 2>/dev/null || echo none)"
case "$VER" in
  1.1[2-9].*) echo "==> sherpa-onnx $VER — подходит" ;;
  *) echo "==> sherpa-onnx $VER: для Piper нужна 1.12–1.13, ставлю 1.13.x"
     "${PIP[@]}" install "sherpa-onnx>=1.12,<2" ;;
esac

DIR="$REPO/models/piper/$VOICE"
if ls "$DIR"/*.onnx >/dev/null 2>&1; then
  echo "==> Голос $VOICE уже есть"
else
  mkdir -p "$REPO/models/piper" "$REPO/temp"
  ARCH="$REPO/temp/vits-piper-$VOICE.tar.bz2"
  echo "==> Скачиваю голос $VOICE (~65 МБ; прерванную загрузку можно продолжить повторным запуском)"
  curl -fL -C - --retry 5 --retry-delay 5 --connect-timeout 20 -o "$ARCH" \
       "https://github.com/k2-fsa/sherpa-onnx/releases/download/tts-models/vits-piper-$VOICE.tar.bz2" || {
    echo "!! Не скачалось. Список голосов: https://github.com/k2-fsa/sherpa-onnx/releases/tag/tts-models"; exit 1; }
  rm -rf "$REPO/temp/vits-piper-$VOICE"
  tar xjf "$ARCH" -C "$REPO/temp"
  rm -rf "$DIR"
  mv "$REPO/temp/vits-piper-$VOICE" "$DIR"
  rm -f "$ARCH"
fi
du -sh "$DIR"

echo "==> Проверка"
"$PY" - "$REPO" "$VOICE" <<'PY'
import sys, time, wave
sys.path.insert(0, sys.argv[1])
from plugins import plugin_tts_piper as p
t = time.time(); tts = p.load(sys.argv[2], 2); print(f"загрузка {time.time() - t:.1f} с")
o = {"speed": 1.0}
p.synth(o, "Привет.", tts)
t = time.time(); pcm, rate = p.synth(o, "Включила свет на кухне. Сейчас без четверти восемь вечера.", tts)
took, dur = time.time() - t, len(pcm) / 2 / rate
if not pcm:
    sys.exit("!! Голос молчит — пришлите вывод выше")
print(f"{dur:.1f} с речи за {took:.2f} с (в {dur / took:.1f} раза быстрее речи)")
out = f"{sys.argv[1]}/temp/tts_bench_piper.wav"
with wave.open(out, "wb") as w:
    w.setnchannels(1); w.setsampwidth(2); w.setframerate(rate); w.writeframes(pcm)
print(f"Послушать: aplay {out}")
PY
echo "Дальше: страница Русланы → «Настройки» → «Голос» → движок «Piper» → перезапуск"
