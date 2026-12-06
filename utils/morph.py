"""Формы русских слов: «окон» и «окно», «в спальне» и «спальня», «включите» и «включи» — одно и то же.

Если установлен pymorphy3 (около 15–20 МБ памяти, чистый Python), слово приводится к начальной форме по словарю
OpenCorpora: так совпадают и неправильные формы («окон», «сестёр», «дней»), которые не ловит обрезка окончаний.
Без него — как раньше: отбрасывается окончание и берутся первые 5 букв.

Словарь грузится в фоне (load_async) — первые секунды после запуска работает простая обрезка окончаний.
"""

import logging
import threading
import time
from functools import lru_cache

logger = logging.getLogger(__name__)

_ENDINGS = sorted(["ами", "ями", "ого", "его", "ому", "ему", "ыми", "ими", "ая", "яя", "ой", "ей", "ий", "ый",
                   "ую", "юю", "ое", "ее", "ом", "ем", "ым", "им", "ых", "их", "ах", "ях", "ам", "ям", "ов", "ев",
                   "ые", "ие", "а", "я", "у", "ю", "е", "ы", "и", "о", "ь"], key=len, reverse=True)

_morph = None
_state = "off"            # off — не включали, loading, ready, missing — нет pymorphy3, error
_lock = threading.Lock()
load_seconds = 0.0


def _cut(word: str) -> str:
    for end in _ENDINGS:
        if word.endswith(end) and len(word) - len(end) >= 3:
            word = word[:-len(end)]
            break
    return word[:5]


def _load():
    global _morph, _state, load_seconds
    t0 = time.time()
    try:
        import pymorphy3
    except ImportError:
        _state = "missing"
        logger.info("pymorphy3 не установлен — формы слов по окончаниям (pip install pymorphy3)")
        return
    try:
        m = pymorphy3.MorphAnalyzer(lang="ru")
    except Exception as e:
        _state = "error"
        logger.warning(f"pymorphy3 не загрузился: {e} — формы слов по окончаниям")
        return
    _morph = m
    load_seconds = time.time() - t0
    lemma.cache_clear()
    stem.cache_clear()
    _state = "ready"
    logger.info(f"Словарь форм слов (pymorphy3) загружен за {load_seconds:.1f} с")


def load_async():
    """Загрузить словарь в фоне (один раз)."""
    global _state
    with _lock:
        if _state != "off":
            return
        _state = "loading"
    threading.Thread(target=_load, name="morph", daemon=True).start()


def load():
    """Загрузить словарь сейчас (для проверок и тестов)."""
    global _state
    with _lock:
        if _state not in ("off", "loading"):
            return _state == "ready"
        _state = "loading"
    _load()
    return _state == "ready"


def ready() -> bool:
    return _state == "ready"


def status() -> str:
    return _state


@lru_cache(maxsize=20000)
def lemma(word: str) -> str:
    """Начальная форма слова. Из нескольких разборов берётся одна и та же для всех форм слова: первая по алфавиту
    («душе» — «душ» или «душа», «душ» — тоже) — важнее совпадение, чем точный разбор."""
    word = word.lower().replace("ё", "е")
    if _morph is None or not word.isalpha():
        return word
    try:
        forms = {p.normal_form.replace("ё", "е") for p in _morph.parse(word)}
    except Exception:
        return word
    return min(forms) if forms else word


@lru_cache(maxsize=20000)
def stem(word: str) -> str:
    """Ключ для сравнения названий (комнаты, устройства): начальная форма, затем обрезка окончания.
    Обрезка остаётся и со словарём: «детская»/«детский», «ванна»/«ванная» по-прежнему совпадают."""
    return _cut(lemma(word))


def lemmas(text: str):
    return [lemma(w) for w in text.split()]
