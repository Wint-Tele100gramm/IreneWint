#!/usr/bin/env bash
# Распознавание речи TinyASR (github.com/dkaraush/tinyasr, GPL-3.0-or-later) — для сравнения с Vosk и работы вместо него.
#     bash scripts/rk3528/get_tinyasr.sh
# Ставит Rust (в ~/.cargo, если его нет или он старше 1.85), собирает libtinyasr.so (C API) и кладёт в model-tinyasr/
# библиотеку, модель en-ru-uk (~38 МБ) и Silero VAD. Сборка на RK3528 — 5–15 минут, памяти ~1 ГБ.
# Потом:
#     .venv/bin/python scripts/asr_bench.py          — замер против Vosk на ваших записях
#     «Настройки» → «Сервер и клиенты» → «Распознавание речи» → «Модель: TinyASR» → перезапуск — в боевых условиях
set -euo pipefail
REPO="$(cd "$(dirname "$0")/../.." && pwd)"
PY="$REPO/.venv/bin/python"
REV="8bdecc4d2bdd3eb53f3c7961372f8b102ea86dd0"     # проверенная версия (API 10)
SRC="$HOME/.cache/ruslana-tinyasr/src"
OUT="$REPO/model-tinyasr"
MODEL="${TINYASR_MODEL:-en-ru-uk}"

[ -x "$PY" ] || { echo "!! Нет $PY — сначала установите Руслану (scripts/rk3528/install.sh)"; exit 1; }

# ---- Rust
export PATH="$HOME/.cargo/bin:$PATH"
need_rust=1
if command -v cargo >/dev/null 2>&1; then
  v="$(rustc --version | awk '{print $2}')"
  if [ "$(printf '%s\n1.85.0\n' "$v" | sort -V | head -1)" = "1.85.0" ]; then need_rust=0; fi
  [ $need_rust = 1 ] && echo "==> Rust $v старый (нужен 1.85+)"
fi
if [ $need_rust = 1 ]; then
  echo "==> Ставлю Rust в ~/.cargo (rustup, ~400 МБ)"
  curl -sSf --retry 5 https://sh.rustup.rs | sh -s -- -y --profile minimal --default-toolchain stable
  . "$HOME/.cargo/env"
fi
echo "==> $(rustc --version)"

# ---- исходники: только код и нужная модель (в репозитории модели всех языков — больше гигабайта)
if [ ! -d "$SRC/.git" ]; then
  rm -rf "$SRC"; mkdir -p "$(dirname "$SRC")"
  git clone --filter=blob:none --no-checkout https://github.com/dkaraush/tinyasr "$SRC"
fi
cd "$SRC"
git fetch -q origin "$REV" 2>/dev/null || git fetch -q origin
git sparse-checkout init --no-cone
git sparse-checkout set "/src/" "/include/" "/Cargo.toml" "/Cargo.lock" "/LICENSE*" "/README.md" \
                        "/models/$MODEL.tzf.gz" "/models/silero_vad.onnx.gz"
git checkout -q "$REV"

# ---- сборка
echo "==> Собираю libtinyasr.so (на RK3528 — 5–15 минут)"
nice -n 10 cargo rustc --release --features c-api --crate-type cdylib -j "$(nproc)"
mkdir -p "$OUT"
cp target/release/libtinyasr.so "$OUT/"
gzip -dc "models/$MODEL.tzf.gz" > "$OUT/$MODEL.tzf.tmp" && mv "$OUT/$MODEL.tzf.tmp" "$OUT/$MODEL.tzf"
gzip -dc models/silero_vad.onnx.gz > "$OUT/silero_vad.onnx"
cp LICENSE "$OUT/LICENSE-tinyasr"
du -sh "$OUT"

# ---- проверка
echo "==> Проверка"
"$PY" - "$REPO" <<'PY'
import sys, time, glob, wave, os
sys.path.insert(0, sys.argv[1])
from utils.tinyasr_backend import TinyAsrBackend
def rss(): return int(open('/proc/self/statm').read().split()[1]) * 4096 // 2**20
r0 = rss()
t = time.time(); b = TinyAsrBackend(os.path.join(sys.argv[1], "model-tinyasr"), threads=2)
print(f"загрузка {time.time() - t:.1f} с, память +{rss() - r0} МБ")
wavs = sorted(glob.glob(os.path.join(sys.argv[1], "data", "voices", "*", "*.wav")))[:3]
for f in wavs:
    w = wave.open(f); pcm = w.readframes(w.getnframes()); dur = w.getnframes() / 16000
    s = b.session(endpointing=False); t = time.time()
    for i in range(0, len(pcm), 3200): s.accept(pcm[i:i + 3200])
    t1 = time.time(); txt = s.finish()
    print(f"{os.path.basename(f)}: {dur:.1f} с речи, счёт {time.time() - t:.2f} с, после конца {time.time() - t1:.2f} с — «{txt}»")
if not wavs:
    print("записей data/voices нет — замер: .venv/bin/python scripts/asr_bench.py")
PY
echo
echo "Готово. Замер против Vosk:  .venv/bin/python scripts/asr_bench.py"
echo "В работе: «Настройки» → «Сервер и клиенты» → «Распознавание речи» → «Модель: TinyASR» → перезапуск"
