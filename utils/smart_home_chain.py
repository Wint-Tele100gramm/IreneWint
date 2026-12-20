# Цепочка «кто ещё может понять фразу», когда правила не справились:
#   правила плагинов -> Assist из Home Assistant -> GigaEdge -> Gemini (или «Извини, я не поняла»).
#
# Звено — функция handler(core, text, fallback, source) -> bool:
#   False — фраза не для меня (выключен, не тот режим, не про дом) — сразу пробуем следующее звено;
#   True  — взял фразу (отвечает в фоне). Не справился — вызывает fallback() (в потоке команд комнаты),
#           и фраза идёт следующему звену.
# source: "unknown" — правила не поняли фразу, "miss" — Home Assistant не нашёл устройство,
#         "primary" — основной режим (команда дому сначала идёт в звено), "followup" — ответ на уточнение.
#
# Звенья регистрируются плагинами (register), порядок — по priority. Плагины грузятся по алфавиту,
# поэтому обработчик незнакомых фраз Gemini к моменту первой регистрации уже установлен — его и оборачиваем.

import logging
import re

logger = logging.getLogger(__name__)

# слова, по которым незнакомая фраза похожа на команду дому
HOME_WORDS = re.compile(
    r"\b(включ|выключ|отключ|зажг|погас|откр|закр|опуст|подним|сделай|постав|убав|прибав|уменьш|увелич|"
    r"ярче|темнее|тепл|холодн|потепл|похолод|прохлад|громче|тише|свет|ламп|люстр|торшер|бра|подсветк|лент|"
    r"штор|жалюзи|занавес|ворот|кондиционер|обогрев|батаре|отоплен|термостат|вентилятор|увлажнител|пылесос|"
    r"розетк|телевизор|чайник|бойлер|температур|влажност|яркост|сценари|кран|клапан|датчик)\w*", re.I)


def looks_like_home(text: str) -> bool:
    return len(text) > 3 and bool(HOME_WORDS.search(text))


def register(core, name: str, priority: int, handler):
    handlers = core.__dict__.setdefault("smart_home_handlers", [])
    handlers[:] = [h for h in handlers if h[1] != name] + [(priority, name, handler)]
    handlers.sort(key=lambda h: h[0])
    if not getattr(core, "_chain_wrapped", False):
        core._chain_wrapped = True
        prev = getattr(core, "unknown_command_handler", None)     # Gemini (если модуль включён)

        def unknown(core_, text):
            def final():
                if prev is None or not prev(core_, text):
                    core_.say(core_.plugin_options("core")["replyNoCommandFound"])
            if run(core_, text, "unknown", final):
                return True
            return prev(core_, text) if prev is not None else False
        core.unknown_command_handler = unknown


def run(core, text: str, source: str, final=None) -> bool:
    """Отдать фразу первому звену, которое её возьмёт. False — никто не взял (вызывающий решает сам).
    Если звено взяло и не справилось, фраза идёт дальше; после последнего — final()."""
    handlers = list(getattr(core, "smart_home_handlers", []))

    def step(i, top):
        while i < len(handlers):
            _, name, handler = handlers[i]
            try:
                if handler(core, text, (lambda j=i + 1: step(j, False)), source):
                    return True
            except Exception as e:
                logger.warning(f"{name}: {e}")
            i += 1
        if not top and final is not None:
            final()
        return False

    return step(0, True)
