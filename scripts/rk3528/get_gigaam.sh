#!/usr/bin/env bash
# GigaAM v4 (Сбер, MIT) для замера распознавания речи — ТОЛЬКО ДЛЯ ЗАМЕРА, в Руслану не встраивается.
#
#   bash scripts/rk3528/get_gigaam.sh        окружение + модели (первый раз ~20-40 минут, ~2 ГБ на диске)
#   bash scripts/rk3528/get_gigaam.sh models только экспорт моделей (окружение уже есть)
#
# Что делает:
#   1. отдельное окружение Python ~/.cache/ruslana-gigaam/venv с PyTorch (CPU) и официальным пакетом gigaam —
#      окружение Русланы не трогается;
#   2. скачивает GigaAM v4 (rnnt и ctc) с сервера Сбера (cdn.chatwm.opensmodel.sberdevices.ru, ~470 МБ каждая);
#   3. переводит в ONNX и сжимает кодировщик в int8 (так же, как в GigaEdge SDK):
#      models/gigaam/v4_rnnt_int8, models/gigaam/v4_ctc_int8 (+ полные fp32 рядом).
# Экспорт берёт до ~3 ГБ памяти. Если свободной памяти с подкачкой меньше, скрипт на время экспорта
# добавит файл подкачки 4 ГБ (/var/tmp/ruslana-gigaam.swap, нужен sudo) и потом уберёт его.
# Руслану на это время лучше остановить: systemctl --user stop ruslana.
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
    # 2.8: экспорт GigaAM использует torch.jit.trace, которого в новых версиях PyTorch уже нет
    "$VENV/bin/pip" install --index-url https://download.pytorch.org/whl/cpu "torch==2.8.*" "torchaudio==2.8.*" \
        || "$VENV/bin/pip" install "torch==2.8.*" "torchaudio==2.8.*"
    say "gigaam ($GIGAAM_REV) и sherpa-onnx"
    "$VENV/bin/pip" install "gigaam @ git+https://github.com/salute-developers/GigaAM@$GIGAAM_REV"
    # та же версия sherpa-onnx, что у Русланы — чтобы при желании гонять и Vosk из этого окружения
    SV="$("$ROOT/.venv/bin/python" -c 'import sherpa_onnx; print(sherpa_onnx.__version__)' 2>/dev/null || true)"
    "$VENV/bin/pip" install -q "sherpa-onnx${SV:+==$SV}" || true
fi

# ---- временная подкачка: экспорт держит в памяти модель (~950 МБ fp32) и собранный граф ONNX (~1 ГБ)
SWAP=/var/tmp/ruslana-gigaam.swap
need_mb=4500
have_mb=$(awk '/MemAvailable/ {a=$2} /SwapFree/ {s=$2} END {print int((a+s)/1024)}' /proc/meminfo)
if [ "$have_mb" -lt "$need_mb" ] && [ ! -e "$SWAP" ]; then
    say "Свободно памяти с подкачкой ${have_mb} МБ, нужно ~${need_mb}: добавляю временную подкачку 4 ГБ ($SWAP)"
    sudo fallocate -l 4G "$SWAP" || sudo dd if=/dev/zero of="$SWAP" bs=1M count=4096 status=none
    sudo chmod 600 "$SWAP"
    sudo mkswap -q "$SWAP"
    sudo swapon -p -10 "$SWAP"          # ниже приоритетом, чем zram: сначала сжатая память, потом eMMC
    trap 'sudo swapoff "$SWAP" 2>/dev/null; sudo rm -f "$SWAP"; echo "Временная подкачка убрана"' EXIT
fi

if ! "$VENV/bin/python" -c 'import torch, sys; sys.exit(0 if hasattr(torch.jit, "trace") else 1)'; then
    echo "В окружении PyTorch $("$VENV/bin/python" -c 'import torch; print(torch.__version__)') без torch.jit.trace —" \
         "запустите без аргументов: bash scripts/rk3528/get_gigaam.sh (поставит PyTorch 2.8)" >&2
    exit 1
fi

say "Экспорт GigaAM v4 в ONNX и сжатие в int8"
"$VENV/bin/python" - "$DEST" "$WORK/weights" <<'PY'
import gc, glob, os, shutil, sys, time
dest, cache = sys.argv[1], sys.argv[2]
import gigaam
import gigaam.utils
from onnxruntime.quantization import QuantType, quantize_dynamic

# export_onnx делает deepcopy(model).float(): вторая копия модели в fp32 (~950 МБ) — на приставке это
# лишний гигабайт. Модель после экспорта нам не нужна, поэтому экспортируем её саму, без копии.
gigaam.utils.copy.deepcopy = lambda obj, memo=None: obj

for name in ("v4_rnnt", "v4_ctc"):
    fp32 = os.path.join(dest, f"{name}_fp32")
    int8 = os.path.join(dest, f"{name}_int8")
    if os.path.isfile(os.path.join(int8, "DONE")):
        print(f"{name}: уже есть, пропускаю ({int8})")
        continue
    t0 = time.time()
    print(f"{name}: загрузка весов (с сервера Сбера, первый раз ~470 МБ)…", flush=True)
    # веса в файле — fp16; в fp32 модель переводится уже при экспорте
    model = gigaam.load_model(name, device="cpu", download_root=cache)
    shutil.rmtree(fp32, ignore_errors=True)
    os.makedirs(fp32)
    print(f"{name}: экспорт в ONNX…", flush=True)
    model.to_onnx(fp32)
    del model
    gc.collect()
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
