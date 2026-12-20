#!/usr/bin/env bash
# GigaAM v4 (Сбер, MIT) для замера распознавания речи — ТОЛЬКО ДЛЯ ЗАМЕРА, в Руслану не встраивается.
#
#   bash scripts/rk3528/get_gigaam.sh        окружение + модели (первый раз ~20-40 минут, ~2 ГБ на диске)
#   bash scripts/rk3528/get_gigaam.sh models только экспорт моделей (окружение уже есть)
#
# Что делает:
#   1. отдельное окружение Python ~/.cache/ruslana-gigaam/venv с PyTorch (CPU) и официальным пакетом gigaam —
#      окружение Русланы не трогается;
#   2. скачивает GigaAM v4 (rnnt и ctc) с сервера Сбера (cdn.chatwm.opensmodel.sberdevices.ru, ~1 ГБ каждая);
#   3. переводит в ONNX и сжимает кодировщик в int8 (так же, как в GigaEdge SDK):
#      models/gigaam/v4_rnnt_int8, models/gigaam/v4_ctc_int8 (+ полные fp32 рядом).
# Экспорт берёт до ~2,5 ГБ памяти: на 4 ГБ лучше на это время остановить Руслану (systemctl --user stop ruslana).
#
# Потом: python3 scripts/asr_bench.py --prepare  и  python3 scripts/asr_bench.py

set -euo pipefail
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
WORK="${WORK:-$HOME/.cache/ruslana-gigaam}"
VENV="$WORK/venv"
DEST="$ROOT/models/gigaam"
GIGAAM_REV="323ca6982c2238f9a7dd728e769dce09e1bcb908"
WHAT="${1:-all}"

say() { printf '\n\033[1;34m== %s\033[0m\n' "$*"; }
mkdir -p "$WORK" "$DEST"

if [ "$WHAT" = "all" ]; then
    PY="$(command -v python3)"
    if ! "$PY" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)'; then
        echo "Нужен Python 3.10 или новее (у вас $("$PY" -V))" >&2; exit 1
    fi
    if ! "$PY" -c 'import venv, ensurepip' 2>/dev/null; then
        say "Ставлю python3-venv"
        sudo apt-get update && sudo apt-get install -y python3-venv
    fi
    command -v git >/dev/null || { sudo apt-get update && sudo apt-get install -y git; }
    say "Окружение $VENV"
    [ -x "$VENV/bin/python" ] || "$PY" -m venv "$VENV"
    "$VENV/bin/pip" install -q --upgrade pip
    say "PyTorch для процессора (~200 МБ)"
    "$VENV/bin/pip" install --index-url https://download.pytorch.org/whl/cpu "torch>=2.6" "torchaudio>=2.6" \
        || "$VENV/bin/pip" install "torch>=2.6" "torchaudio>=2.6"
    say "gigaam ($GIGAAM_REV) и sherpa-onnx"
    "$VENV/bin/pip" install "gigaam @ git+https://github.com/salute-developers/GigaAM@$GIGAAM_REV"
    # та же версия sherpa-onnx, что у Русланы — чтобы при желании гонять и Vosk из этого окружения
    SV="$("$ROOT/.venv/bin/python" -c 'import sherpa_onnx; print(sherpa_onnx.__version__)' 2>/dev/null || true)"
    "$VENV/bin/pip" install -q "sherpa-onnx${SV:+==$SV}" || true
fi

say "Экспорт GigaAM v4 в ONNX и сжатие в int8"
"$VENV/bin/python" - "$DEST" "$WORK/weights" <<'PY'
import glob, os, shutil, sys, time
dest, cache = sys.argv[1], sys.argv[2]
import gigaam
from onnxruntime.quantization import QuantType, quantize_dynamic

for name in ("v4_rnnt", "v4_ctc"):
    fp32 = os.path.join(dest, f"{name}_fp32")
    int8 = os.path.join(dest, f"{name}_int8")
    if os.path.isfile(os.path.join(int8, "DONE")):
        print(f"{name}: уже есть, пропускаю ({int8})")
        continue
    t0 = time.time()
    print(f"{name}: загрузка весов (с сервера Сбера, первый раз ~1 ГБ)…", flush=True)
    model = gigaam.load_model(name, fp16_encoder=False, device="cpu", download_root=cache)
    shutil.rmtree(fp32, ignore_errors=True)
    os.makedirs(fp32)
    print(f"{name}: экспорт в ONNX…", flush=True)
    model.to_onnx(fp32)
    del model
    onnx_files = sorted(glob.glob(os.path.join(fp32, "*.onnx")), key=os.path.getsize)
    if not onnx_files:
        sys.exit(f"{name}: экспорт не создал .onnx")
    encoder = onnx_files[-1]                      # кодировщик — самый большой файл
    shutil.rmtree(int8, ignore_errors=True)
    shutil.copytree(fp32, int8)
    target = os.path.join(int8, os.path.basename(encoder))
    os.remove(target)
    print(f"{name}: сжатие {os.path.basename(encoder)} в int8…", flush=True)
    quantize_dynamic(encoder, target, weight_type=QuantType.QInt8, op_types_to_quantize=["MatMul", "Gemm"])
    open(os.path.join(int8, "DONE"), "w").write(time.strftime("%Y-%m-%d %H:%M\n"))
    mb = lambda p: sum(os.path.getsize(f) for f in glob.glob(os.path.join(p, "*"))) // 2**20  # noqa: E731
    print(f"{name}: готово за {time.time() - t0:.0f} с — fp32 {mb(fp32)} МБ, int8 {mb(int8)} МБ", flush=True)
PY

say "Готово"
ls -la "$DEST"
cat <<EOF

Дальше:
  python3 scripts/asr_bench.py --prepare   — собрать список записей с текстом (data/asr_refs.tsv), поправить текст
  python3 scripts/asr_bench.py             — замер: Vosk против GigaAM v4
EOF
