#!/usr/bin/env bash
# Установка консольного клиента Русланы на слабую приставку / Raspberry Pi / компьютер с Linux (Debian, Armbian).
#
#   git clone --depth 1 -b rk3528 https://github.com/Wint-Tele100gramm/IreneWint.git ~/ruslana
#   bash ~/ruslana/linux_client/install.sh
#
# Что делает: ставит пакеты (alsa-utils, snapclient, PipeWire с эхоподавлением, компилятор для слова активации),
# собирает слово активации, запускает мастер настройки (сервер, комната, микрофон, динамик) и службы автозапуска.
# Параметры: --no-snap (без музыки), --no-aec (без PipeWire и эхоподавления), --no-wake (без слова активации).
# Повторный запуск безопасен: обновляет пакеты и службы, настройки спрашивает заново (Enter — оставить).
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
WITH_SNAP=1; WITH_AEC=1; WITH_WAKE=1
for a in "$@"; do
  case "$a" in
    --no-snap) WITH_SNAP=0 ;;
    --no-aec) WITH_AEC=0 ;;
    --no-wake) WITH_WAKE=0 ;;
    *) echo "Неизвестный параметр $a"; exit 1 ;;
  esac
done
if [ "$(id -u)" -eq 0 ]; then
  echo "Запустите от обычного пользователя (sudo будет вызван сам)"; exit 1
fi
export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
MEM_MB=$(awk '/MemTotal/ {print int($2/1024)}' /proc/meminfo)
echo "==> Клиент Русланы: $(uname -m), памяти ${MEM_MB} МБ, $(. /etc/os-release && echo "$PRETTY_NAME")"

PKGS="python3 alsa-utils"
[ $WITH_SNAP = 1 ] && PKGS="$PKGS snapclient"
[ $WITH_WAKE = 1 ] && PKGS="$PKGS git g++"
if [ $WITH_AEC = 1 ]; then
  if apt-cache show pipewire-pulse >/dev/null 2>&1; then
    # PipeWire: эхо- и шумоподавление WebRTC (libspa-0.2-modules), общий доступ к динамику для голоса и музыки
    PKGS="$PKGS pipewire pipewire-pulse pipewire-alsa wireplumber pulseaudio-utils libspa-0.2-modules"
  else
    # старые системы (Debian 10/11 без PipeWire): PulseAudio, в нём тоже есть эхоподавление WebRTC
    PKGS="$PKGS pulseaudio pulseaudio-utils libasound2-plugins"
  fi
fi
echo "==> Пакеты: $PKGS"
sudo apt-get update || echo "!! apt-get update с ошибкой — если «not valid yet», исправьте время: sudo timedatectl set-ntp true"
AVAILABLE=""; MISSING=""
for p in $PKGS; do
  if apt-cache show "$p" >/dev/null 2>&1; then AVAILABLE="$AVAILABLE $p"; else MISSING="$MISSING $p"; fi
done
# shellcheck disable=SC2086
sudo apt-get install -y --no-install-recommends $AVAILABLE
if [ -n "$MISSING" ]; then echo "!! Нет в репозиториях:$MISSING — эти функции работать не будут"; fi
# у пакета snapclient своя системная служба (ищет сервер сам) — музыку запускает наша служба с ID комнаты
sudo systemctl disable --now snapclient 2>/dev/null || true
python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 7) else 1)' || { echo "Нужен Python 3.7 или новее"; exit 1; }

# доступ к звуковым картам; службам пользователя группа нужна сразу, поэтому перезапускаем его менеджер служб
if ! id -nG | grep -qw audio; then
  sudo usermod -aG audio "$USER"
  echo "==> Добавил $USER в группу audio"
  NEW_GROUP=1
fi
# службы работают и без входа по SSH, сразу после включения приставки
sudo loginctl enable-linger "$USER"
if [ "${NEW_GROUP:-0}" = 1 ]; then
  sudo systemctl restart "user@$(id -u).service" || true
  sleep 2
fi
if command -v pipewire >/dev/null && [ $WITH_AEC = 1 ]; then
  # PulseAudio и PipeWire вместе не уживаются: оставляем PipeWire
  systemctl --user disable --now pulseaudio.service pulseaudio.socket 2>/dev/null || true
  systemctl --user enable --now pipewire pipewire-pulse wireplumber 2>/dev/null || true
elif command -v pulseaudio >/dev/null && [ $WITH_AEC = 1 ]; then
  systemctl --user enable --now pulseaudio.service pulseaudio.socket 2>/dev/null || pulseaudio --start || true
fi
sleep 2

if [ $WITH_WAKE = 1 ] && command -v c++ >/dev/null; then
  if [ ! -x "$HERE/wake/ruslana_wake" ] || [ "$HERE/wake/ruslana_wake.cpp" -nt "$HERE/wake/ruslana_wake" ] \
     || [ "$HERE/../esp32_client/RuslanaClient/wake_model.h" -nt "$HERE/wake/ruslana_wake" ]; then
    echo "==> Слово активации (сборка один раз; на слабой приставке — до 20 минут)"
    bash "$HERE/build_wake.sh" || echo "!! Не собралось — клиент будет работать без слова активации"
  fi
fi

echo "==> Настройка"
# группа audio в этом сеансе ещё не действует — мастер запускаем уже с ней
if [ "${NEW_GROUP:-0}" = 1 ]; then
  sg audio -c "python3 '$HERE/ruslana_client.py' --setup" < /dev/tty
else
  python3 "$HERE/ruslana_client.py" --setup < /dev/tty
fi
python3 "$HERE/ruslana_client.py" --install-service
cat <<EOF

Готово. Комната появится на вкладке «Комнаты» веб-интерфейса сервера: там же громкость, порог микрофона,
слово активации. Сказать: «Руслана, который час».
  Журнал:       journalctl --user-unit ruslana-client -f
  Перенастроить: python3 $HERE/ruslana_client.py --setup && python3 $HERE/ruslana_client.py --install-service
EOF
