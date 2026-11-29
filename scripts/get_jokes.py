#!/usr/bin/env python3
"""Скачать анекдоты для plugin_jokes в data/jokes.json.

Источники (свободные):
  hf          — датасет igorktech/anekdots на Hugging Face (лицензия ODC-BY; анекдоты с anekdot.ru 1996–2023,
                ~500 тыс. штук с оценками читателей). Берём самые высоко оценённые — через открытый API
                datasets-server.huggingface.co, без скачивания всего датасета (~120 МБ).
  open        — датасет IgorVolochay/russian_jokes на Hugging Face (MIT, ~150 тыс. анекдотов, без оценок и без
                пометки «для взрослых» — скачивается одним файлом 44 МБ без входа). Берётся, если igorktech недоступен.
  rzhunemogu  — rzhunemogu.ru: случайные анекдоты, отдельная категория «для взрослых».

Анекдоты делятся на обычные и пошлые (по словам-признакам; мат — тоже в «пошлые»). Выбрасываются:
  * пошлые анекдоты, где фигурируют дети (Вовочка, школа, сын, дочка...);
  * анекдоты на национальные и прочие оскорбительные стереотипы;
  * слишком длинные для озвучки и с латиницей (Silero её не читает).

Запуск (на приставке, из корня репозитория):
    .venv/bin/python scripts/get_jokes.py                    # hf, 3000 обычных и 1500 пошлых
    .venv/bin/python scripts/get_jokes.py --normal 5000 --adult 2000
    .venv/bin/python scripts/get_jokes.py --source open       # сразу IgorVolochay/russian_jokes
    .venv/bin/python scripts/get_jokes.py --source rzhunemogu --normal 500 --adult 300
    .venv/bin/python scripts/get_jokes.py --source all        # оба источника вместе
    .venv/bin/python scripts/get_jokes.py --file data/anekdots.json   # файл, скачанный вручную
    HF_TOKEN=hf_... .venv/bin/python scripts/get_jokes.py     # с токеном Hugging Face (если датасет просит вход)

Датасет на Hugging Face помечен «Not-For-All-Audiences»: без входа его API иногда отвечает ошибкой 500. Тогда либо
токен (huggingface.co → Settings → Access Tokens, тип Read; на странице датасета один раз нажать «Agree»), либо
файл, скачанный в браузере, в data/anekdots.json — install.sh и этот скрипт возьмут его сами.
"""

import argparse
import datetime
import hashlib
import html
import json
import os
import re
import sys
import time

import requests

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, "data", "jokes.json")

HF_API = "https://datasets-server.huggingface.co"
HF_DATASET = "igorktech/anekdots"
RZH_URLS = ("https://rzhunemogu.ru/RandJSON.aspx", "http://rzhunemogu.ru/RandJSON.aspx")
OPEN_DATASET = "IgorVolochay/russian_jokes"
OPEN_URL = f"https://huggingface.co/datasets/{OPEN_DATASET}/resolve/main/dataset.json"
LOCAL_FILES = ("anekdots.json", "anekdots.jsonl", "anekdots.json.gz", "anekdots.jsonl.gz")
UA = {"User-Agent": "RuslanaVoiceAssistant/1.0 (jokes downloader)"}


def _rx(*stems):
    return re.compile("|".join(stems))


# ---------------------------------------------------------------- признаки (текст в нижнем регистре, «ё» -> «е»)
ADULT = _rx(
    r"секс", r"постел", r"любовни", r"изменя(ет|ла|л\b|ешь|ю\b|ть)", r"изменил(а\b|\b)", r"\bизмен[ау]\b", r"\bгол(ая|ый|ой|ую|ые|ым|ыми|ышом)\b",
    r"\bтрус(ы|ах|ики|иках|иков|ишки)\b", r"лифчик", r"бюстгальтер", r"сиськ", r"\bжоп", r"задниц",
    r"минет", r"оргазм", r"презерватив", r"эрекц", r"потенц", r"импотен", r"виагр", r"проститут", r"путан",
    r"бордел", r"публичн\w* дом", r"стриптиз", r"порн", r"эроти", r"кама.?сутр", r"девственн", r"переспа",
    r"трахн", r"трахал", r"трахат", r"интим", r"возбужд", r"раздева", r"раздел(ась|ся|ись)", r"брачн\w* ноч",
    r"гинеколог", r"уролог", r"венеролог", r"сифилис", r"триппер", r"соблазн", r"страстн", r"заня\w* любовью",
    r"занима\w* любовью", r"ширинк", r"\bписьк", r"пипис", r"сперм", r"дроч", r"любовн\w* утех",
    r"ночь любви", r"на любовника", r"жена.{0,40}любовник", r"муж.{0,40}любовниц",
)
MAT = _rx(
    r"\bху[йяеи]", r"пизд", r"(^|[^а-я])(за|вы|у|на|от|по|при|раз|до|про|съ|въ|подъ|объ|отъ|разъ)?еб(ат|ал|ан|ут|у\b|ыр|ли|л\b|нул|нут|ись)",
    r"\bбля(дь|ть|д|\b)", r"\bмуда", r"мудак", r"залуп", r"\bманд[аеуы]\b", r"\bхер\b", r"\bсук[аи]\b",
)
CHILDREN = _rx(
    r"вовочк", r"школ", r"ребен", r"\bдет(и|ей|ям|ьми|ях|ки|ок|ишк|ск)", r"\bсын", r"\bдоч", r"\bвнук", r"\bвнучк",
    r"малыш", r"мальчик", r"мальчишк", r"девочк", r"девчонк", r"девчушк", r"подрост", r"несовершеннолет",
    r"малолет", r"учительниц", r"первоклас", r"детсад", r"детск\w* сад", r"младен", r"\bпионер", r"одноклассн",
)
OFFENSIVE = _rx(
    r"\bжид", r"\bхач", r"\bчурк", r"чучмек", r"черномаз", r"\bниг+ер", r"\bнегр", r"\bхохл", r"\bхохол",
    r"\bкацап", r"\bмоскал", r"узкоглаз", r"\bпид[оа]?р", r"\bпедик", r"педераст", r"\bгомик", r"\bге(й|и|ев|ям)\b", r"\bгейск", r"\bлесби",
    r"\bдаун", r"изнасил", r"насилу", r"насилов", r"педофил",
    r"\bчукч", r"\bевре", r"рабинович", r"\bабрам", r"\bизя\b", r"\bмоня\b", r"\bхаим", r"\bсар[аеуы]\b",
    r"\bармян", r"\bгрузин", r"\bкавказ", r"\bцыган", r"\bтаджик", r"\bузбек", r"гастарбайтер", r"\bазиат",
    r"\bнацист", r"гитлер", r"холокост", r"освенцим", r"теракт", r"террорист",
)


def norm(text: str) -> str:
    return text.lower().replace("ё", "е")


def clean(text: str) -> str:
    text = html.unescape(text or "")
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"https?://\S+", " ", text)
    text = text.replace("\r", "")
    lines = [ln.strip(" \t-—–") for ln in text.split("\n")]
    text = " ".join(ln for ln in lines if ln)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def classify(text: str, adult_hint: bool = False):
    """-> "normal" | "adult" | None (не подходит)."""
    if not 40 <= len(text) <= 600:
        return None
    if len(re.findall(r"[A-Za-z]", text)) > 3:          # Silero латиницу не читает — пропадёт половина шутки
        return None
    if len(re.findall(r"[А-Яа-яЁё]", text)) < len(text) * 0.6:
        return None
    t = " " + norm(text) + " "
    if OFFENSIVE.search(t):
        return None
    adult = adult_hint or bool(ADULT.search(t)) or bool(MAT.search(t))
    if adult and CHILDREN.search(t):
        return None
    return "adult" if adult else "normal"


def key_of(text: str) -> str:
    return hashlib.md5(re.sub(r"[^а-я]", "", norm(text)).encode()).hexdigest()[:16]


# ---------------------------------------------------------------- Hugging Face
def _get_json(url, params=None, tries=5):
    delay = 2.0
    for n in range(tries):
        try:
            headers = dict(UA)
            if os.environ.get("HF_TOKEN"):
                headers["Authorization"] = "Bearer " + os.environ["HF_TOKEN"]
            r = requests.get(url, params=params, headers=headers, timeout=90)
            if r.status_code in (401, 403):
                raise SystemExit(f"!! Hugging Face: HTTP {r.status_code} — нужен вход: HF_TOKEN=… и «Agree» на странице "
                                 f"датасета huggingface.co/datasets/{HF_DATASET}")
            if r.status_code == 429 or r.status_code >= 500:
                raise requests.HTTPError(f"HTTP {r.status_code}")
            r.raise_for_status()
            return r.json()
        except Exception as e:
            if n == tries - 1:
                raise
            print(f"   повтор через {delay:.0f} с ({e})")
            time.sleep(delay)
            delay *= 2


def from_hf(pools, want, max_rows):
    print(f"==> Hugging Face: {HF_DATASET} (ODC-BY), лучшие по оценке читателей")
    offset, page, seen_rows = 0, 100, 0
    use_filter = True
    while seen_rows < max_rows and (len(pools["normal"]) < want["normal"] or len(pools["adult"]) < want["adult"]):
        params = {"dataset": HF_DATASET, "config": "default", "split": "train", "offset": offset, "length": page}
        try:
            if use_filter:
                params.update({"where": '"total_mark">0', "orderby": '"total_mark" DESC'})
                data = _get_json(HF_API + "/filter", params)
            else:
                data = _get_json(HF_API + "/rows", params)
        except Exception as e:
            if use_filter:
                print(f"   сортировка по оценке недоступна ({e}) — беру подряд, отбирая хорошие оценки")
                use_filter, offset = False, 0
                continue
            print(f"!! Hugging Face недоступен: {e}")
            return
        rows = data.get("rows") or []
        if not rows:
            break
        for item in rows:
            row = item.get("row", item)
            mark = row.get("total_mark") or 0
            if not use_filter and mark < 50:
                continue
            add(pools, want, clean(row.get("text", "")), mark=mark)
        seen_rows += len(rows)
        offset += page
        print(f"\r   просмотрено {seen_rows}: обычных {len(pools['normal'])}, пошлых {len(pools['adult'])}",
              end="", flush=True)
        time.sleep(0.2)
    print()


# ---------------------------------------------------------------- rzhunemogu.ru
def from_rzhunemogu(pools, want):
    print("==> rzhunemogu.ru (случайные анекдоты)")
    urls = list(RZH_URLS)
    for kind, ctype in (("normal", 1), ("adult", 11)):
        misses, got0, empty = 0, len(pools[kind]), 0
        while len(pools[kind]) < want[kind] and misses < 200:
            try:
                r = requests.get(urls[0], params={"CType": ctype}, headers=UA, timeout=15)
                raw = r.content.decode("cp1251", errors="replace")
                # JSON у них бывает с неэкранированными переводами строк — разбираем сами
                m = re.search(r'"content"\s*:\s*"(.*)"\s*}', raw, re.S)
                text = clean(m.group(1).replace('\\"', '"')) if m else ""
            except Exception as e:
                print(f"\n   ошибка ({urls[0]}): {e}")
                if len(urls) > 1:
                    urls.pop(0)                # https не работает — пробуем http
                    continue
                misses += 5
                time.sleep(2)
                continue
            if not m:
                # сайт ответил не анекдотом (заглушка провайдера, капча, переезд) — показываем, что пришло
                empty += 1
                if empty == 1 and len(urls) > 1:
                    urls.pop(0)
                    continue
                if empty >= 5:
                    sample = re.sub(r"\s+", " ", raw[:160])
                    print(f"\n!! rzhunemogu.ru отвечает не анекдотами: HTTP {r.status_code}, "
                          f"{r.headers.get('Content-Type', '?')}: {sample!r}")
                    return
                time.sleep(1)
                continue
            empty = 0
            before = len(pools["normal"]) + len(pools["adult"])
            add(pools, want, text, adult_hint=(ctype == 11))
            misses = 0 if len(pools["normal"]) + len(pools["adult"]) > before else misses + 1
            print(f"\r   {'обычных' if kind == 'normal' else 'пошлых'}: {len(pools[kind]) - got0}", end="", flush=True)
            time.sleep(0.3)
        print()


# ---------------------------------------------------------------- свой файл (скачанный вручную)
def _iter_json_rows(path):
    """Строки из JSON-массива [{...}, ...] или JSON Lines — потоком, без загрузки всего файла в память
    (файл датасета ~250 МБ, а у приставки 1 ГБ ОЗУ)."""
    import gzip
    opener = gzip.open if path.endswith(".gz") else open
    dec = json.JSONDecoder()
    with opener(path, "rt", encoding="utf-8-sig") as f:
        buf = f.read(1 << 20)
        pos = len(buf) - len(buf.lstrip())
        if buf[pos:pos + 1] == "[":
            pos += 1
        while True:
            # пропустить пробелы и запятые между элементами
            while True:
                while pos < len(buf) and buf[pos] in " \t\r\n,":
                    pos += 1
                if pos < len(buf):
                    break
                more = f.read(1 << 20)
                if not more:
                    return
                buf, pos = more, 0
            if buf[pos] == "]":
                return
            while True:
                try:
                    obj, end = dec.raw_decode(buf, pos)
                    break
                except json.JSONDecodeError:
                    more = f.read(1 << 20)
                    if not more:
                        raise
                    buf = buf[pos:] + more
                    pos = 0
            pos = end
            if isinstance(obj, dict) and isinstance(obj.get("rows"), list) and "text" not in obj:
                yield from obj["rows"]          # {"rows": [...]} — ответ datasets-server
            else:
                yield obj
            if pos > (1 << 20):
                buf, pos = buf[pos:], 0


class _Scan:
    """Посимвольное чтение большого файла кусками по 1 МБ."""

    def __init__(self, f):
        self.f, self.buf, self.pos = f, "", 0

    def _fill(self):
        more = self.f.read(1 << 20)
        if not more:
            return False
        self.buf, self.pos = self.buf[self.pos:] + more, 0
        return True

    def peek(self):
        while self.pos >= len(self.buf):
            if not self._fill():
                return ""
        return self.buf[self.pos]

    def skip(self, chars=" \t\r\n,"):
        while self.peek() and self.buf[self.pos] in chars:
            self.pos += 1
        return self.peek()

    def expect(self, ch):
        if self.skip(" \t\r\n") != ch:
            raise ValueError(f"ожидался «{ch}», а в файле «{self.peek()}»")
        self.pos += 1

    def token(self):
        """Строка в кавычках ('...' или "...") или число / None / null / true... -> значение Python."""
        import ast
        c = self.peek()
        if c in "'\"":
            start, i = self.pos, self.pos + 1
            while True:
                j = self.buf.find(c, i)
                if j < 0:
                    i = len(self.buf) - start
                    self.buf, self.pos = self.buf[start:], 0
                    start = 0
                    if not self._fill_keep():
                        raise ValueError("файл оборвался внутри строки")
                    continue
                k = j - 1
                while k > start and self.buf[k] == "\\":
                    k -= 1
                if (j - 1 - k) % 2 == 0:            # кавычка не экранирована
                    raw = self.buf[start:j + 1]
                    self.pos = j + 1
                    if "\\" not in raw:
                        return raw[1:-1]
                    try:
                        return ast.literal_eval(raw)
                    except Exception:
                        return json.loads('"' + raw[1:-1].replace('"', '\\"') + '"') if c == "'" else json.loads(raw)
                i = j + 1
        m = None
        while True:
            m = re.compile(r"[^,\]\}\s]*").match(self.buf, self.pos)
            if m.end() < len(self.buf) or not self._fill_keep():
                break
        word = m.group(0)
        self.pos = m.end()
        if word in ("None", "null", "NaN", "nan", ""):
            return None
        if word in ("True", "true", "False", "false"):
            return word.lower() == "true"
        try:
            return int(word)
        except ValueError:
            return float(word)

    def _fill_keep(self):
        more = self.f.read(1 << 20)
        if not more:
            return False
        self.buf += more
        return True

    def json_value(self):
        """Одно значение JSON (объект, строка, число) с текущего места."""
        dec = json.JSONDecoder()
        self.skip(" \t\r\n")
        while True:
            try:
                v, end = dec.raw_decode(self.buf, self.pos)
                self.pos = end
                return v
            except ValueError:
                if not self._fill_keep():
                    raise


def _iter_column_rows(path):
    """Файл-«словарь столбцов»: {'total_mark': [..], 'date': [..], ..., 'text': [..]} — так его сохраняет
    print(dataset[:]) / str(dict) (кавычки Python) или json.dump того же словаря. Оценки запоминаются
    (столбец total_mark идёт раньше text), тексты читаются по одному — памяти нужно немного."""
    import array
    import gzip
    opener = gzip.open if path.endswith(".gz") else open
    marks = None
    with opener(path, "rt", encoding="utf-8-sig") as f:
        sc = _Scan(f)
        sc.expect("{")
        while True:
            c = sc.skip()
            if c in ("}", ""):
                return
            key = sc.token()
            sc.expect(":")
            if sc.skip(" \t\r\n") == "{" and str(key).isdigit():
                # pandas to_json(orient="index"): {"0": {"text": ...}, "1": {...}} — значение и есть строка
                v = sc.json_value()
                text = v.get("text") or v.get("content") or v.get("joke") or "" if isinstance(v, dict) else ""
                mark = v.get("total_mark", v.get("upvote", v.get("rating"))) if isinstance(v, dict) else None
                yield text, float(mark) if isinstance(mark, (int, float)) else -int(key)
                continue
            if sc.skip(" \t\r\n") == "{":
                # pandas to_json (по столбцам): {"text": {"0": "...", "1": "..."}}
                sc.pos += 1
                i = 0
                while True:
                    c = sc.skip()
                    if c == "}":
                        sc.pos += 1
                        break
                    if c == "":
                        raise ValueError("файл оборвался")
                    sc.token()
                    sc.expect(":")
                    v = sc.json_value()
                    if isinstance(v, dict):
                        text = v.get("text") or v.get("content") or v.get("joke") or ""
                        mark = v.get("total_mark", v.get("upvote", v.get("rating")))
                        yield text, float(mark) if isinstance(mark, (int, float)) else -i
                    elif key in ("text", "content", "joke"):
                        yield (v or ""), (marks[i] if marks is not None and i < len(marks) else -i)
                    i += 1
                    if i % 50000 == 0:
                        print(f"\r   строк: {i}", end="", flush=True)
                continue
            sc.expect("[")
            want = key in ("total_mark", "upvote", "rating") and marks is None
            col = array.array("d") if want else None
            i = 0
            while True:
                c = sc.skip()
                if c == "]":
                    sc.pos += 1
                    break
                if c == "":
                    raise ValueError("файл оборвался")
                v = sc.token()
                if col is not None:
                    col.append(float(v) if isinstance(v, (int, float)) else 0.0)
                elif key in ("text", "content", "joke"):
                    mark = marks[i] if marks is not None and i < len(marks) else -i
                    yield (v or ""), mark
                i += 1
                if i % 50000 == 0:
                    print(f"\r   столбец {key}: {i}", end="", flush=True)
            if col is not None:
                marks = col
            print(f"\r   столбец {key}: {i}       ")


def _is_column_file(path):
    import gzip
    opener = gzip.open if path.endswith(".gz") else open
    with opener(path, "rt", encoding="utf-8-sig") as f:
        head = f.read(4096)
    return re.match(r"\s*\{\s*['\"][^'\"]+['\"]\s*:\s*[\[\{]", head) is not None


def _iter_file_rows(path):
    """-> (текст, оценка) для любого из поддерживаемых видов файла."""
    if _is_column_file(path):
        print("   формат: словарь столбцов")
        yield from _iter_column_rows(path)
        return
    for n, row in enumerate(_iter_json_rows(path), 1):
        if isinstance(row, dict):
            row = row.get("row", row)
            text = row.get("text") or row.get("content") or row.get("joke") or ""
            mark = row.get("total_mark", row.get("upvote", row.get("rating")))
        else:
            text, mark = str(row), None
        try:
            mark = float(mark) if mark is not None else -n          # без оценок — в порядке файла
        except (TypeError, ValueError):
            mark = -n
        yield text, mark


def from_file(path, pools, want, shuffle=False):
    """Взять из файла лучшие по оценке анекдоты (поле total_mark; нет его — upvote; нет и его — по порядку,
    а с shuffle — случайные)."""
    import heapq
    import random
    print(f"==> Файл {path}")
    heaps = {"normal": [], "adult": []}
    keys = set()
    n = 0
    for n, (text, mark) in enumerate(_iter_file_rows(path), 1):
        if shuffle and mark <= 0:
            mark = random.random()            # оценок нет: случайные из всего файла, а не первые
        text = clean(str(text))
        kind = classify(text)
        if kind is None:
            continue
        k = key_of(text)
        if k in keys:
            continue
        h = heaps[kind]
        if len(h) < want[kind]:
            heapq.heappush(h, (mark, k, text))
            keys.add(k)
        elif mark > h[0][0]:
            heapq.heapreplace(h, (mark, k, text))
            keys.add(k)
        if n % 20000 == 0:
            print(f"\r   просмотрено {n}", end="", flush=True)
    print(f"\r   просмотрено {n}")
    for kind in ("normal", "adult"):
        for _, k, text in sorted(heaps[kind], reverse=True):
            if k not in _seen and len(pools[kind]) < want[kind]:
                _seen.add(k)
                pools[kind].append(text)


def from_open(pools, want):
    """IgorVolochay/russian_jokes: один файл JSON, скачивается напрямую (не через datasets-server), без входа.
    Оценок нет — из ~150 тыс. берутся случайные подходящие (короткие, без латиницы, без оскорблений)."""
    print(f"==> Hugging Face: {OPEN_DATASET} (MIT), один файл 44 МБ")
    tmp = os.path.join(ROOT, "data", "russian_jokes.json.part")
    os.makedirs(os.path.dirname(tmp), exist_ok=True)
    headers = dict(UA)
    if os.environ.get("HF_TOKEN"):
        headers["Authorization"] = "Bearer " + os.environ["HF_TOKEN"]
    try:
        with requests.get(OPEN_URL, headers=headers, stream=True, timeout=60) as r:
            r.raise_for_status()
            total = int(r.headers.get("Content-Length") or 0)
            got = 0
            with open(tmp, "wb") as f:
                for chunk in r.iter_content(1 << 16):
                    f.write(chunk)
                    got += len(chunk)
                    if total:
                        print(f"\r   скачано {got * 100 // total}%", end="", flush=True)
        print()
        from_file(tmp, pools, want, shuffle=True)
    except Exception as e:
        print(f"\n!! {OPEN_DATASET} не скачался: {e}")
    finally:
        try:
            os.remove(tmp)                 # 44 МБ на приставке не держим: нужное уже в data/jokes.json
        except OSError:
            pass


_seen = set()


def add(pools, want, text, adult_hint=False, mark=None):
    kind = classify(text, adult_hint)
    if kind is None or len(pools[kind]) >= want[kind]:
        return
    k = key_of(text)
    if k in _seen:
        return
    _seen.add(k)
    pools[kind].append(text)


def main():
    ap = argparse.ArgumentParser(description="Скачать анекдоты для Русланы")
    ap.add_argument("--source", choices=["hf", "open", "rzhunemogu", "all"], default="hf")
    ap.add_argument("--normal", type=int, default=3000, help="сколько обычных анекдотов")
    ap.add_argument("--adult", type=int, default=1500, help="сколько пошлых анекдотов")
    ap.add_argument("--max-rows", type=int, default=40000, help="сколько строк датасета просмотреть, не больше")
    ap.add_argument("--file", help="взять анекдоты из скачанного вручную файла (JSON / JSON Lines, можно .gz), "
                                   "например anekdots.json с Hugging Face")
    ap.add_argument("--out", default=OUT)
    a = ap.parse_args()

    pools = {"normal": [], "adult": []}
    want = {"normal": a.normal, "adult": a.adult}
    sources = []
    if not a.file:
        # файл датасета, скачанный в браузере и положенный в data/, — без сети и Hugging Face
        for name in LOCAL_FILES:
            path = os.path.join(ROOT, "data", name)
            if os.path.isfile(path):
                print(f"==> Нашёлся скачанный файл data/{name} — беру анекдоты из него")
                a.file = path
                break
    if a.file:
        if not os.path.isfile(a.file):
            print(f"!! Нет файла {a.file}")
            return 1
        from_file(a.file, pools, want)
        sources.append(f"файл {os.path.basename(a.file)} (igorktech/anekdots, ODC-BY, тексты с anekdot.ru)")
    elif a.source in ("hf", "all"):
        from_hf(pools, want, a.max_rows)
        sources.append("Hugging Face igorktech/anekdots (ODC-BY, тексты с anekdot.ru)")
    if not a.file and (a.source in ("open", "all") or (a.source == "hf" and not pools["normal"])):
        if a.source == "hf":
            print(f"   с igorktech/anekdots ничего не пришло — беру {OPEN_DATASET}")
        from_open(pools, want)
        if pools["normal"] or pools["adult"]:
            sources.append(f"Hugging Face {OPEN_DATASET} (MIT)")
    if not a.file and (a.source in ("rzhunemogu", "all") or (a.source in ("hf", "open") and not pools["normal"])):
        if a.source != "all":
            print("   с Hugging Face ничего не пришло — пробую rzhunemogu.ru")
            want = {"normal": min(a.normal, 500), "adult": min(a.adult, 300)}
        from_rzhunemogu(pools, want)
        sources.append("rzhunemogu.ru")
    if not pools["normal"] and not pools["adult"]:
        print("!! Ничего не набралось: " + ("в файле нет подходящих анекдотов (нужно поле text)" if a.file
                                            else "Hugging Face и rzhunemogu.ru недоступны с приставки"))
        if not a.file:
            print(f"   Скачайте файл датасета в браузере (huggingface.co/datasets/{HF_DATASET} → Files) и положите его\n"
                  f"   в data/anekdots.json, затем снова: .venv/bin/python scripts/get_jokes.py\n"
                  f"   или с токеном: HF_TOKEN=hf_... .venv/bin/python scripts/get_jokes.py")
        return 1
    os.makedirs(os.path.dirname(os.path.abspath(a.out)), exist_ok=True)
    data = {"generated": datetime.datetime.now().isoformat(timespec="seconds"), "sources": sources,
            "normal": pools["normal"], "adult": pools["adult"]}
    tmp = a.out + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=0)
    os.replace(tmp, a.out)
    print(f"==> Готово: {a.out} — обычных {len(pools['normal'])}, пошлых {len(pools['adult'])}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
