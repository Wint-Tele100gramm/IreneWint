# Нечёткое сравнение команд: «вкличи свет», «играй больше меньше», «поставь тайгер» — находит ближайшую команду,
# если распознавание чуть ошиблось или команда сказана другой формой слова.
# Срабатывает только когда точного совпадения нет (точное и «начало фразы» ищет ядро до нечётких сравнителей).
# Сравнение — difflib из стандартной библиотеки Python. Если установлен pymorphy3 (options "morph"), фраза ещё и
# приводится к начальным формам слов: «включите свет», «включила бы свет», «поставьте таймер» = «включи свет»,
# «поставь таймер» — даже когда буквы различаются сильно (utils/morph.py).

import difflib
import logging
import os
from functools import lru_cache

from vacore import VACore
from utils import morph

modname = os.path.basename(__file__)[:-3]
logger = logging.getLogger(__name__)
_options = {}


def start(core: VACore):
    return {
        "name": "Нечёткое сравнение команд",
        "version": "1.1",
        "require_online": False,
        "description": "Находит ближайшую команду при ошибках распознавания и других формах слов "
                       "(difflib; формы слов — pymorphy3, если установлен).",
        "default_options": {
            "threshold": 0.78,     # насколько похоже (0..1): ниже — «не поняла»
            "ambiguity": 0.06,     # две разные команды почти одинаково похожи — не угадываем, переспросим
            "min_key_len": 4,      # команды короче (например «да») — только точное совпадение
            "sure": 0.93,          # почти точное совпадение: из таких берём команду, покрывающую больше слов
                                   # («включи мою вону» -> «включи мою волну», а не «включи» + «мою вону»)
            "morph": True,         # формы слов по словарю pymorphy3 (~15–20 МБ памяти); false — только difflib
        },
        "fuzzy_processor": {
            "difflib": (init, process),
        },
    }


def start_with_options(core: VACore, manifest: dict):
    global _options
    _options = manifest["options"]


def init(core: VACore):
    if _options.get("morph", True):
        morph.load_async()       # словарь грузится в фоне: Руслана отвечает сразу


FILLERS = {"бы", "ка", "пожалуйста", "плиз"}     # «включила бы музыку», «включи-ка свет», «…, пожалуйста»


def _norm(s: str) -> str:
    words = s.lower().replace("ё", "е").replace("-ка ", " ").split()
    return " ".join(w[:-3] if w.endswith("-ка") else w for w in words if w not in FILLERS)


def _ratio(a: str, b: str) -> float:
    return difflib.SequenceMatcher(None, a, b, autojunk=False).ratio()


@lru_cache(maxsize=4096)
def _lemmas(text: str) -> str:
    return " ".join(morph.lemmas(text))


MORPH_SAME = 0.97          # те же слова в другой форме: почти точное совпадение, но точное (1.0) важнее


def _score(phrase: str, key: str) -> float:
    s = _ratio(phrase, key)
    if s < 1.0 and morph.ready():
        lp, lk = _lemmas(phrase), _lemmas(key)
        if lp == lk:
            s = max(s, MORPH_SAME)
        else:
            # похожие начальные формы — подсказка, но не «почти точно»: «выключите музыку» близко и к
            # «включи музыку», выбрать должно точное совпадение форм («выключи музыку»)
            s = max(s, min(_ratio(lp, lk) - 0.02, float(_options.get("sure", 0.93)) - 0.01))
    return s


def process(core: VACore, command: str, context: dict, allow_rest_phrase: bool = True):
    """-> (ключ в context, уверенность, остаток фразы) или None."""
    threshold = float(_options.get("threshold", 0.78))
    ambiguity = float(_options.get("ambiguity", 0.06))
    min_len = int(_options.get("min_key_len", 4))
    cmd = _norm(command)
    words = cmd.split()
    if not words:
        return None
    sure = float(_options.get("sure", 0.93))
    scored = []      # (уверенность, ключ, остаток, вариант, слов совпало)
    for keyall in context:
        for key in keyall.split("|"):
            k = _norm(key)
            if len(k) < min_len:
                continue
            n = len(k.split())
            if not allow_rest_phrase:
                scored.append((_score(cmd, k), keyall, "", key, len(words)))
                continue
            # начало фразы той же длины в словах (±1 — «включи-ка», пропущенный предлог)
            for m in (n, n - 1, n + 1):
                if 1 <= m <= len(words):
                    rest = " ".join(words[m:])
                    s = _score(" ".join(words[:m]), k)
                    if m != n:
                        s -= 0.03          # при прочих равных — вариант с тем же числом слов
                    scored.append((s, keyall, rest, key, m))
    if not scored:
        return None

    def rank(c):
        # среди почти точных совпадений важнее то, что покрывает больше слов фразы
        return (c[4] if c[0] >= sure else 0, c[0])
    scored.sort(key=rank, reverse=True)
    best = scored[0]
    if best[0] < threshold:
        return None
    tier = rank(best)[0]
    second = next((c for c in scored[1:] if c[1] != best[1] and rank(c)[0] == tier), None)
    if second is not None and best[0] < 0.999 and best[0] - second[0] < ambiguity:
        logger.info(f"Нечётко: «{command}» — похоже и на «{best[3]}» ({best[0]:.2f}), "
                    f"и на «{second[3]}» ({second[0]:.2f}), не угадываю")
        return None
    logger.info(f"Нечётко: «{command}» -> «{best[3]}» ({best[0]:.2f}), остаток «{best[2]}»")
    return best[1], best[0], best[2]
