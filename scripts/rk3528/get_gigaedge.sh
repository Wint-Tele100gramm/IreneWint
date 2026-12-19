#!/usr/bin/env bash
# GigaEdge-LLM для Русланы (тестовый режим): собрать llama-server с патчами giga-edge-sdk и скачать модель.
#
#   bash scripts/rk3528/get_gigaedge.sh            сборка + модель (первый раз 30-60 минут на RK3528)
#   bash scripts/rk3528/get_gigaedge.sh model      только модель
#   bash scripts/rk3528/get_gigaedge.sh build      только llama-server
#
# Результат: models/gigaedge/llama-server и models/gigaedge/function_calling.gguf.
# Дальше: веб-интерфейс -> «Настройки» -> «Локальная модель умного дома GigaEdge» -> включить, перезапустить Руслану,
# проверить на вкладке «Система» -> «GigaEdge (тест)».
#
# Почему не обычный llama.cpp: модель — Qwen3 со скользящим окном внимания, своей разбивкой текста на токены
# (урезанный словарь gpt-4o) и масштабированием RoPE из GGUF; без патчей SDK она не загрузится или будет ошибаться.
# Патчи накладываются на ту же версию llama.cpp, что в SDK, и проверяются по хешу дерева из SDK.
#
# Модель на Hugging Face открыта (MIT). Если сайт требует вход: HF_TOKEN=hf_... bash get_gigaedge.sh model
# Если huggingface.co недоступен: HF_ENDPOINT=https://hf-mirror.com bash get_gigaedge.sh model

set -euo pipefail

ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
DEST="$ROOT/models/gigaedge"
WORK="${WORK:-$HOME/.cache/ruslana-gigaedge}"
SDK_REPO="https://github.com/salute-developers/giga-edge-sdk.git"
SDK_REV="2b6ffad3c4f07be7a1447f267c1e12009698c6eb"
LLAMA_REPO="https://github.com/ggml-org/llama.cpp.git"
LLAMA_REV="d81235049384534c167caea52b85a694f6103d14"
LLAMA_TREE="24671c8ee519082f67051a0450b828a9fc56d96d"     # дерево после патчей (--oss-tree в SDK)
HF_REPO="ai-sage/GigaEdge-LLM"
HF="${HF_ENDPOINT:-https://huggingface.co}"
WHAT="${1:-all}"

mkdir -p "$DEST" "$WORK"
say() { printf '\n\033[1;34m== %s\033[0m\n' "$*"; }

need_tools() {
    local miss=()
    for t in git cmake g++ curl python3; do command -v "$t" >/dev/null || miss+=("$t"); done
    if [ ${#miss[@]} -gt 0 ]; then
        say "Ставлю инструменты сборки: ${miss[*]}"
        sudo apt-get update
        sudo apt-get install -y git cmake g++ curl python3 ca-certificates
    fi
}

jobs_by_memory() {
    # ~1 ГБ на поток компилятора: на 1 ГБ RAM — 1 поток, на 4 ГБ — 3
    local mem_mb; mem_mb=$(awk '/MemTotal/ {print int($2/1024)}' /proc/meminfo)
    local j=$(( mem_mb / 1100 )); local cpus; cpus=$(nproc)
    [ "$j" -lt 1 ] && j=1; [ "$j" -gt "$cpus" ] && j=$cpus
    echo "${JOBS:-$j}"
}

build() {
    need_tools
    say "Патчи из giga-edge-sdk ($SDK_REV)"
    if [ ! -d "$WORK/sdk/.git" ]; then
        git init -q "$WORK/sdk"
        git -C "$WORK/sdk" remote add origin "$SDK_REPO"
    fi
    git -C "$WORK/sdk" fetch -q --depth 1 --filter=blob:none origin "$SDK_REV"
    git -C "$WORK/sdk" sparse-checkout set tools/dependencies/patches-oss/llama.cpp
    git -C "$WORK/sdk" checkout -q FETCH_HEAD
    local patches="$WORK/sdk/tools/dependencies/patches-oss/llama.cpp"
    ls "$patches"/*.patch >/dev/null

    say "llama.cpp $LLAMA_REV"
    local src="$WORK/llama.cpp"
    if [ ! -d "$src/.git" ]; then
        git init -q "$src"
        git -C "$src" remote add origin "$LLAMA_REPO"
    fi
    if [ "$(git -C "$src" write-tree 2>/dev/null || true)" != "$LLAMA_TREE" ]; then
        git -C "$src" fetch -q --depth 1 origin "$LLAMA_REV"
        git -C "$src" checkout -q -f FETCH_HEAD
        git -C "$src" reset -q --hard FETCH_HEAD
        git -C "$src" clean -q -fdx -e build
        for p in "$patches"/*.patch; do
            git -C "$src" apply --index --whitespace=nowarn "$p" || { echo "Не наложился $(basename "$p")" >&2; exit 1; }
        done
        local tree; tree=$(git -C "$src" write-tree)
        if [ "$tree" != "$LLAMA_TREE" ]; then
            echo "После патчей дерево $tree, а SDK ждёт $LLAMA_TREE — сборка была бы не той" >&2
            exit 1
        fi
    fi
    echo "Патчи наложены, дерево совпадает с SDK"

    local j; j=$(jobs_by_memory)
    say "Сборка llama-server (потоков: $j; на RK3528 — 30-60 минут, можно оставить и уйти)"
    # Веб-страница llama-server не нужна: без этого cmake скачивает с Hugging Face её последнюю версию,
    # которая не подходит к этой версии llama.cpp («UI: missing required asset(s)»)
    rm -rf "$src/build/tools/ui"
    cmake -S "$src" -B "$src/build" -DCMAKE_BUILD_TYPE=Release -DBUILD_SHARED_LIBS=OFF -DGGML_NATIVE=ON \
        -DLLAMA_CURL=OFF -DLLAMA_OPENSSL=OFF -DLLAMA_BUILD_TESTS=OFF -DLLAMA_BUILD_EXAMPLES=OFF \
        -DLLAMA_BUILD_UI=OFF -DLLAMA_USE_PREBUILT_UI=OFF >/dev/null
    cmake --build "$src/build" -j "$j" --target llama-server
    install -m 755 "$src/build/bin/llama-server" "$DEST/llama-server"
    echo "llama.cpp $LLAMA_REV + патчи giga-edge-sdk $SDK_REV" > "$DEST/BUILD"
    "$DEST/llama-server" --version 2>&1 | head -3 || true
    echo "Готово: $DEST/llama-server"
}

hf_get() {   # hf_get <путь в репозитории> <файл>
    local auth=()
    [ -n "${HF_TOKEN:-}" ] && auth=(-H "Authorization: Bearer $HF_TOKEN")
    curl -fL --retry 5 --retry-delay 3 -C - "${auth[@]}" -o "$2" "$HF/$HF_REPO/resolve/main/$1"
}

model() {
    need_tools
    say "Список файлов $HF_REPO"
    local auth=()
    [ -n "${HF_TOKEN:-}" ] && auth=(-H "Authorization: Bearer $HF_TOKEN")
    local list
    if ! list=$(curl -fsSL "${auth[@]}" "$HF/api/models/$HF_REPO/tree/main?recursive=true"); then
        echo "Не получить список файлов с $HF. Нужен вход — задайте HF_TOKEN; сайт недоступен — HF_ENDPOINT=https://hf-mirror.com" >&2
        exit 1
    fi
    # GGUF: предпочитаем файл в function_calling/ (так его ищет SDK), затем Q4_0
    local files gguf cfg
    files=$(printf '%s' "$list" | python3 -c 'import json,sys; [print(f["path"], f.get("size",0)) for f in json.load(sys.stdin) if f.get("type")=="file"]')
    echo "$files"
    gguf=$(printf '%s\n' "$files" | awk '$1 ~ /\.gguf$/ {print $1}' | python3 -c '
import sys
fs = [l.strip() for l in sys.stdin if l.strip()]
fs.sort(key=lambda f: (0 if "function_calling" in f else 1, 0 if "q4_0" in f.lower() else 1, len(f)))
print(fs[0] if fs else "")')
    if [ -z "$gguf" ]; then echo "В репозитории нет .gguf" >&2; exit 1; fi
    say "Скачиваю $gguf"
    hf_get "$gguf" "$DEST/function_calling.gguf.part"
    mv "$DEST/function_calling.gguf.part" "$DEST/function_calling.gguf"
    cfg=$(printf '%s\n' "$files" | awk '$1 ~ /function_calling\/.*config\.yaml$/ {print $1}' | head -1)
    if [ -n "$cfg" ]; then
        hf_get "$cfg" "$DEST/config.yaml" || true
        # Руслана повторяет формат из SDK; если в модели он другой — предупредим
        if [ -f "$DEST/config.yaml" ]; then
            for marker in 'assistant<|role_sep|>' 'function results<|role_sep|>' '<start_function_call>' '<arg_sep>' 'suffix: "<sep>"'; do
                grep -qF "$marker" "$DEST/config.yaml" || echo "ВНИМАНИЕ: в config.yaml модели нет «$marker» — формат мог измениться"
            done
        fi
    fi
    echo "$gguf" > "$DEST/MODEL"
    ls -la "$DEST"
}

case "$WHAT" in
    all) build; model ;;
    build) build ;;
    model) model ;;
    *) echo "Использование: $0 [all|build|model]" >&2; exit 2 ;;
esac

say "Дальше"
cat <<EOF
1. Веб-интерфейс -> «Настройки» -> «Локальная модель умного дома GigaEdge (тест)»: включить, режим «Запасной»,
   для начала отметить «Не выполнять в Home Assistant». Сохранить и перезапустить Руслану.
2. «Система» -> «GigaEdge (тест)»: проверить, как модель видит дом, и задать фразы.
3. Замер скорости без Русланы: python3 scripts/gigaedge_bench.py
EOF
