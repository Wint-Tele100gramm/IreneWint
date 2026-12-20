"""Текст для озвучки: знаки, которые в книжном тексте значат паузу или перенос, а не «минус» и «решётку».

  «Кто-то», «по-моему», «120-130», «-5»     — дефис остаётся (его понимают голос и замена чисел);
  «— Вовочка, ...», «тут - там», «а – б»    — тире и висячий дефис -> пауза (запятая или точка в начале реплики);
  «зае#ал», «б**дь», «х*й»                  — слово со звёздочками/решётками: восстановить (mask="restore"),
                                              «пип» (mask="beep") или выбросить (mask="skip");
  кавычки, «* * *», одиночные # и *         — убрать.
"""

import itertools
import re

VERSION = 1          # меняется вместе с правилами: кэш озвучки перегенерирует фразы

MASK = "#*@$%"

# корни, которые обычно прячут за звёздочками: заполнение маски должно дать слово с одним из них
_ROOTS = ("хуй", "хуе", "хуё", "хуя", "хую", "хул", "пизд", "еба", "ебл", "ебу", "ебн", "еби", "ебё", "ебе",
          "ёба", "ёбн", "ёб", "бля", "бляд", "сук", "суч", "муда", "муди", "мудо", "залуп", "пидор", "пидар", "педик",
          "гандон", "гондон", "манд", "жоп", "говн", "дерьм", "сран", "срат", "дроч", "шлюх", "хер")
# частые слова целиком — сначала они (иначе «с**а» можно собрать и из «еба»)
_WORDS = ("сука", "суки", "суку", "сукой", "суке", "сучка", "сучара", "блядь", "бляди", "блять", "бля", "блядина",
          "хуй", "хуя", "хую", "хуем", "хуйня", "хуйню", "хуйни", "нахуй", "похуй", "охуеть", "охуенно", "охуел",
          "пизда", "пизды", "пизде", "пизду", "пиздец", "пиздеть", "пиздит", "пиздишь", "спиздил", "распиздяй",
          "ебать", "ебал", "ебала", "ебало", "ебаный", "ёбаный", "заебал", "заебала", "заебись", "наебал",
          "уебок", "уёбок", "мудак", "мудила", "мудачьё", "пидор", "пидорас", "пидарас", "гандон", "говно",
          "говна", "жопа", "жопу", "жопе", "жопой", "срать", "дерьмо", "залупа", "шлюха", "хер", "херня", "нахер",
          "похер", "дрочить", "манда")
_MASKED = re.compile(rf"(?<![\w{re.escape(MASK)}])[а-яё]*[{re.escape(MASK)}]+[а-яё{re.escape(MASK)}]*(?![\w{re.escape(MASK)}])",
                     re.I)


def _restore(word: str):
    """«зае#ал» -> «заебал»: на место маски подставляем «тот самый» корень, который её целиком закрывает."""
    low = word.lower()
    runs = [(m.start(), m.end()) for m in re.finditer(rf"[{re.escape(MASK)}]+", low)]
    if not runs or len(runs) > 2:
        return None
    # «***» — по букве на звёздочку, одиночная «#» — одна или две буквы
    options = [[b - a] if b - a > 1 or len(runs) > 1 else [1, 2] for a, b in runs]
    for lens in itertools.product(*options):
        tpl, pos = "", 0
        for (a, b), k in zip(runs, lens):
            tpl += low[pos:a] + "?" * k
            pos = b
        tpl += low[pos:]
        for w in _WORDS:
            if len(w) == len(tpl) and all(c == "?" or c == wc for c, wc in zip(tpl, w.replace("ё", "е") if "ё" not in tpl else w)):
                return w
        holes = [i for i, c in enumerate(tpl) if c == "?"]
        best = None
        for r in _ROOTS:
            for i in range(max(0, holes[-1] - len(r) + 1), min(holes[0], len(tpl) - len(r)) + 1):
                seg = tpl[i:i + len(r)]
                if all(c == "?" or c == rc for c, rc in zip(seg, r)) and (best is None or len(r) > len(best[1])):
                    best = (tpl[:i] + r + tpl[i + len(r):], r)
        if best and "?" not in best[0]:
            return best[0]
    return None


def prepare(text: str, mask: str = "restore") -> str:
    if not text:
        return text
    # слова с маской
    def masked(m):
        w = m.group(0)
        if not re.search(r"[а-яё]", w, re.I):
            return " "                                   # «***», «#» отдельно — разделитель, не слово
        if not re.search(rf"[а-яё][{re.escape(MASK)}]+[а-яё]", w, re.I):
            return re.sub(rf"[{re.escape(MASK)}]+", "", w)   # «#хештег», «сноска*» — маска не внутри слова
        if mask == "skip":
            return ""
        if mask == "restore":
            full = _restore(w)
            if full:
                return full.capitalize() if w[:1].isupper() else full
        return "пип"
    text = _MASKED.sub(masked, text)
    text = text.replace("…", "...")
    # реплики диалога: «- Вовочка, ...» с новой строки — пауза как после точки
    text = re.sub(r"(^|\n)[ \t]*[-–—]+[ \t]*", r"\1", text)
    text = re.sub(r"\s*\n+\s*", ". ", text)
    text = re.sub(r"([:;,])\s*[-–—]+\s*", r"\1 ", text)        # «спрашивает: - Пап» — пауза уже есть
    # дефис внутри слова и у чисел оставляем; остальные дефисы и тире — пауза
    text = re.sub(r"(?<=\w)-(?=\w)", "\u2011", text)            # кто-то, 120-130
    text = re.sub(r"(^|(?<=[\s(]))-(?=\d)", "\u2011", text)     # -5
    text = re.sub(r"\s*[-–—]+\s*", ", ", text)
    text = text.replace("\u2011", "-")
    text = re.sub(r"[\"'“”„«»`]", "", text)
    # «. ,» , «, .» и повторы после замен
    text = re.sub(r"([.!?])\s*,", r"\1", text)
    text = re.sub(r"([!?:;])\.(?!\.)", r"\1", text)
    text = re.sub(r",\s*([.!?,])", r"\1", text)
    text = re.sub(r"^\s*[.,]\s*", "", text)
    text = re.sub(r"(?<!\.)\.\s+\.(?!\.)", ".", text)
    return re.sub(r"[ \t]{2,}", " ", text).strip()
