# Интернет-радио: Радио Рекорд (больше ста жанров), Зайцев.FM (жанры), популярные станции и любая станция из
# каталога radio-browser.info. Сначала станция, внутри неё — жанр. Играет тем же плеером и по тем же линиям
# мультирума, что и Яндекс Музыка: «пауза», «дальше» (следующий жанр), «громче», «что играет», «добавь кухню»,
# «выключи музыку» — общие команды plugin_yandex_music (он должен быть включён; токен Яндекса для радио не нужен).
#
# Модуль выключается в веб-интерфейсе (Настройки → Интернет-радио) или "enabled": false в options/plugin_radio.json:
# тогда у него нет ни одной команды, каталоги не загружаются, «включи радио» снова включает «Мою волну».
#
# Примеры: "руслана включи радио" (последнее, что слушали), "руслана включи радио рекорд", "руслана включи рекорд дип",
#          "руслана включи радио зайцев рок на кухне", "руслана включи жанр чилаут", "руслана следующий жанр",
#          "руслана какие есть жанры", "руслана какие есть радиостанции", "руслана включи радио европа плюс",
#          "руслана включи радио джаз" (найдёт станцию в каталоге radio-browser)

import difflib
import json
import logging
import os
import random
import re
import threading
import time
import urllib.parse
import urllib.request

from vacore import VACore

modname = os.path.basename(__file__)[:-3]
logger = logging.getLogger(__name__)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATE_FILE = os.path.join(ROOT, "data", "radio_state.json")
CACHE_FILE = os.path.join(ROOT, "data", "radio_record.json")
UA = "RuslanaVoiceAssistant/1.0"
RB_SERVERS = ("de1.api.radio-browser.info", "nl1.api.radio-browser.info", "at1.api.radio-browser.info")

_core = None
_options = {}
_lock = threading.RLock()
_stations = None             # {id: Station}, собираются при первой команде
_found = {}                  # станции, найденные в radio-browser за этот запуск: {запрос: Station}

# ---------------- встроенные каталоги ----------------
# Радио Рекорд: при первом обращении список берётся с radiorecord.ru/api/stations (раз в неделю), без сети — этот.
RECORD_FALLBACK = [
    ("Record", "rr_main96"), ("Russian Mix", "rus96"), ("Супердискотека 90-х", "sd9096"), ("Deep", "deep96"),
    ("Chill-Out", "chil96"), ("Megamix", "mix96"), ("Rock", "rock96"), ("Remix", "rmx96"), ("Гоп FM", "gop96"),
    ("Chill House", "chillhouse96"), ("Big Hits", "bighits96"), ("Рекорд 00-х", "200096"), ("Record 80-х", "198096"),
    ("Нафталин FM", "naft96"), ("Маятник Фуко", "mf96"), ("Trancemission", "tm96"), ("Russian Gold", "russiangold96"),
    ("Pirate Station", "ps96"), ("Innocence", "ibiza96"), ("Медляк FM", "mdl96"), ("Party 24/7", "party96"),
    ("Phonk", "phonk96"), ("Record Gold", "gold96"), ("Руки Вверх!", "rv96"), ("На Хайпе", "hype96"),
    ("Rap Hits", "rap96"), ("Rap Classics", "rapclassics96"), ("Trance Classics", "trancehits96"),
    ("Колбасный Цех", "pump96"), ("D'n'B Classics", "drumhits96"), ("Organic", "organic96"), ("VIP House", "vip96"),
    ("Breaks", "brks96"), ("Liquid Funk", "liquidfunk96"), ("Workout", "workout96"), ("EDM", "club96"),
    ("Bass House", "jackin96"), ("GOA/PSY", "goa96"), ("10's Dance", "201096"), ("Trancehouse", "trancehouse96"),
    ("Black Rap", "yo96"), ("Techno", "techno96"), ("Tropical", "trop96"), ("Lo-Fi", "lofi96"),
    ("Tech House", "techouse96"), ("Trap", "trap96"), ("Technopop", "technopop96"), ("70's Dance", "197096"),
    ("Dream Dance", "dream96"), ("Neurofunk", "neurofunk96"), ("Ambient", "ambient96"), ("Eurodance", "eurodance96"),
    ("House Hits", "househits96"), ("Uplifting", "uplift96"), ("Веснушка FM", "deti96"), ("Симфония FM", "symph96"),
    ("Minimal/Tech", "mini96"), ("Dream Pop", "dreampop96"), ("House Classics", "houseclss96"),
    ("Disco/Funk", "discofunk96"), ("Hard Bass", "hbass96"), ("Rave FM", "rave96"), ("60's Dance", "cadillac96"),
    ("Dancecore", "dc96"), ("Future House", "fut96"), ("Darkside", "darkside96"), ("Reggae", "reggae96"),
    ("Electro", "elect96"), ("Hardstyle", "teo96"), ("Dubstep", "dub96"), ("Progressive", "progr96"),
    ("Synthwave", "synth96"), ("Latina Dance", "latina96"), ("EDM Classics", "edmhits96"), ("Jungle", "jungle96"),
    ("Hypnotic", "hypno96"), ("UK Garage", "ukgarage96"), ("Midtempo", "mt96"), ("Future Bass", "fbass96"),
    ("Live DJ-sets", "livedjsets96"), ("Moombahton", "mmbt96"), ("2-step", "2step96"),
    ("Groove/Tribal", "groovetribal96"), ("Russian Hits", "russianhits64"), ("Beach Party", "beach64"),
    ("Record Classix", "classix64"), ("Record Club Show", "clubshow64"), ("Feel", "feel64"),
    ("A State of Trance", "asot64"), ("Tiesto", "tiesto96"), ("Armin van Buuren", "armin96"),
    ("David Guetta", "guetta96"), ("Lo-Fi House", "lofihouse64"), ("Afro House", "afro64"),
]
RECORD_URL = "https://radiorecord.hostingradio.ru/{}.aacp"

# Зайцев FM: адреса каналов берутся из каталога radio-browser.info (старый домен zaycevfm.cdnvideo.ru перестал
# работать в 2026); этот список — названия каналов по-русски и запасные адреса, если каталог недоступен.
ZAYCEV = [
    ("Поп", "pop"), ("Русские хиты", "rus"), ("Русский рок", "rurock"), ("Рэп", "rap"), ("Электроника", "electronic"),
    ("Диско", "disco"), ("Релакс", "relax"), ("RnB", "rnb"), ("Альтернатива", "alternative"), ("Метал", "metal"),
    ("Бас", "bass"), ("Классика", "classic"), ("Шансон", "shanson"), ("Фолк", "folk"), ("K-pop", "kpop"),
    ("Про любовь", "holiday"), ("Детское", "zaychata"), ("Новогоднее", "newyear"),
]
ZAYCEV_URLS = ("https://zaycevfm.cdnvideo.ru/ZaycevFM_{}_256.mp3", "http://zaycevfm.cdnvideo.ru/ZaycevFM_{}_256.mp3")

POPULAR = [   # станции без жанров: (название, [другие названия], адрес)
    ("Европа Плюс", ["европа", "europa plus"], "http://ep128.hostingradio.ru:8030/ep128"),
    ("Русское Радио", ["русское"], "https://rusradio.hostingradio.ru/rusradio128.mp3"),
    ("Ретро FM", ["ретро", "ретро эф эм"], "http://hls-01-retro.emgsound.ru/12/128/playlist.m3u8"),
    ("Авторадио", ["авто радио"], "https://pub0301.101.ru:8443/stream/air/mp3/256/100"),
    ("Радио Шансон", ["шансон"], "http://chanson.hostingradio.ru:8041/chanson256.mp3"),
]

# Как жанры звучат по-русски (распознавание пишет «чилаут», «дип», «техно») -> слова в названиях
SPOKEN = {
    "дип": "deep", "чил": "chill", "чилл": "chill", "чилаут": "chill-out", "чиллаут": "chill-out", "хаус": "house",
    "транс": "trance", "техно": "techno", "рок": "rock", "рэп": "rap", "реп": "rap", "хип": "hip", "хоп": "hop",
    "трэп": "trap", "треп": "trap", "фонк": "phonk", "рейв": "rave", "дабстеп": "dubstep", "драм": "drum",
    "джангл": "jungle", "лоуфай": "lo-fi", "лофай": "lo-fi", "синтвейв": "synthwave", "эмбиент": "ambient",
    "амбиент": "ambient", "электро": "electro", "диско": "disco", "фанк": "funk", "регги": "reggae", "латина": "latina",
    "хардстайл": "hardstyle", "гоа": "goa", "псай": "psy", "нейрофанк": "neurofunk", "брейкс": "breaks",
    "фьюче": "future", "фьючер": "future", "фьюжн": "fusion", "бас": "bass", "микс": "mix", "мегамикс": "megamix",
    "ремикс": "remix", "хиты": "hits", "хит": "hits", "классика": "classics", "классик": "classics",
    "русский": "russian", "русские": "russian", "золото": "gold", "голд": "gold", "пати": "party",
    "вечеринка": "party", "пляж": "beach", "прогрессив": "progressive", "минимал": "minimal", "евроденс": "eurodance",
    "евродэнс": "eurodance", "денс": "dance", "дэнс": "dance", "танцевальная": "dance", "аплифтинг": "uplifting", "тропикал": "tropical", "органик": "organic", "воркаут": "workout",
    "тренировка": "workout", "медляки": "медляк", "детское": "веснушка", "детская": "веснушка",
    "шестидесятые": "60", "семидесятые": "70", "восьмидесятые": "80", "девяностые": "90", "нулевые": "00",
    "десятые": "10", "хардбас": "hard bass", "гараж": "garage", "мидтемпо": "midtempo", "лоу": "lo", "фай": "fi",
}

GENRE_ALIASES = {     # жанры Рекорда, которые по названию не узнать
    "D'n'B Classics": ["drum and bass", "драм", "драм н бейс", "драмнбейс"], "Liquid Funk": ["ликвид"],
    "GOA/PSY": ["гоа", "псайтранс", "психоделический транс"], "Record": ["основной", "главный", "рекорд"],
    "Innocence": ["ибица"], "Колбасный Цех": ["колбаса", "колбасный"], "Pirate Station": ["пиратская станция"],
    "Black Rap": ["чёрный рэп", "черный рэп"], "Веснушка FM": ["детское радио", "для детей"],
    "Симфония FM": ["симфоническая", "классическая музыка"],
}

_RU = dict(zip("абвгдеёжзийклмнопрстуфхцчшщъыьэюя",
               ["a", "b", "v", "g", "d", "e", "e", "zh", "z", "i", "i", "k", "l", "m", "n", "o", "p", "r", "s", "t",
                "u", "f", "h", "ts", "ch", "sh", "sh", "", "i", "", "e", "yu", "ya"]))


def _skeleton(text):
    """Название к одному «звучанию» латиницей: «чилаут» и «Chill-Out», «дип» и «Deep» дают похожие строки."""
    t = str(text).lower().replace("ё", "е")
    t = " ".join(SPOKEN.get(w, w) for w in re.findall(r"[a-zа-я0-9]+", t))
    t = "".join(_RU.get(c, c) for c in t)
    for a, b in (("ph", "f"), ("ck", "k"), ("ce", "se"), ("ci", "si"), ("ee", "i"), ("oo", "u"), ("ou", "au"),
                 ("w", "v"), ("y", "i"), ("x", "ks"), ("q", "k"), ("c", "k"), ("kh", "h")):
        t = t.replace(a, b)
    t = re.sub(r"e\b", "", t)                 # немая e на конце: house, trance, rave
    t = re.sub(r"(.)\1+", r"\1", t)           # двойные буквы
    return t.strip()


def _score(query, title, partial=True):
    q, t = _skeleton(query), _skeleton(title)
    if not q or not t:
        return 0.0
    if q == t:
        return 1.0
    best = difflib.SequenceMatcher(None, q, t).ratio()
    if not partial:
        return best
    words = t.split()
    for i in range(len(words)):              # «транс» ~ «trance classics», «дип» ~ «deep»
        for j in range(i + 1, min(len(words), i + 3) + 1):
            part = " ".join(words[i:j])
            # часть названия чуть хуже целого; с первого слова — чуть лучше, чем с середины
            r = difflib.SequenceMatcher(None, q, part).ratio() * ((0.97 - 0.005 * i) if (i, j) != (0, len(words)) else 1)
            best = max(best, r)
    if len(q) >= 4 and t.startswith(q):
        best = max(best, 0.9)
    return best


def _best(query, items, title=lambda x: x.title, limit=0.72, partial=True):
    scored = [(max(_score(query, n, partial) for n in [title(x)] + list(getattr(x, "aliases", []))), i, x)
              for i, x in enumerate(items)]
    scored = [s for s in scored if s[0] >= limit]
    if not scored:
        return None
    # равные — короче название («хаус» — House Hits, а не Chill House), затем порядок в списке
    return max(scored, key=lambda s: (round(s[0], 3), -len(title(s[2])), -s[1]))[2]


# ---------------- станции ----------------

class Genre:
    def __init__(self, title, url, aliases=(), search=""):
        self.title = title
        self.urls = list(url) if isinstance(url, (list, tuple)) else [url]   # запасные адреса — по очереди
        self.aliases = list(aliases) or GENRE_ALIASES.get(title, [])
        self.search = search          # как искать этот канал в radio-browser, если все адреса не работают
        self.searched = False

    @property
    def url(self):
        return self.urls[0]


class Station:
    def __init__(self, sid, title, aliases=(), genres=(), loader=None, brand=True):
        self.id, self.title, self.aliases = sid, title, list(aliases)
        self.brand = brand       # названия узнаются и без слова «радио» («включи рекорд»); иначе — только после него
        self._genres = list(genres)
        self._loader = loader

    @property
    def genres(self):
        if self._loader is not None:
            loader, self._loader = self._loader, None
            try:
                got = loader()
                if got:
                    self._genres = got
            except Exception as e:
                logger.warning(f"Радио {self.title}: список жанров не загрузился ({e}) — беру встроенный")
        return self._genres


class Channel:
    """Что играет на линии: станция и её жанр. Для плеера plugin_yandex_music: url, describe(), step(±1)."""

    def __init__(self, station, index):
        self.station, self.index = station, index
        self.tried = set()            # адреса, которые не открылись при этом включении

    @property
    def genre(self):
        return self.station.genres[self.index]

    @property
    def url(self):
        return self.genre.url

    def describe(self):
        g = self.station.genres
        if len(g) <= 1:
            return self.station.title
        return f"{self.station.title}, {self.genre.title}"

    def alt(self):
        """Адрес не открылся: следующий запасной, затем — поиск канала в radio-browser. None — больше нечего."""
        g = self.genre
        self.tried.add(g.url)
        for u in g.urls:
            if u not in self.tried:
                g.urls.remove(u)
                g.urls.insert(0, u)            # рабочий адрес — первым и в следующий раз
                return u
        if g.search and not g.searched:
            g.searched = True
            st = _search_online(g.search)
            if st is None:
                logger.warning(f"Радио: в каталоге radio-browser не нашлось «{g.search}»")
            if st is not None and st.genres and st.genres[0].url not in g.urls:
                g.urls.insert(0, st.genres[0].url)
                return g.url
        return None

    def step(self, d):
        n = len(self.station.genres)
        if n <= 1:
            return False
        self.index = (self.index + d) % n
        self.tried = set()
        _remember(self)
        return True


def _http_json(url, timeout=8, headers=None):
    req = urllib.request.Request(url, headers=dict({"User-Agent": UA, "Accept": "application/json"}, **(headers or {})))
    with urllib.request.urlopen(req, timeout=timeout) as r:
        body = r.read().decode("utf-8", "replace")
        ctype = r.headers.get("Content-Type", "")
    try:
        return json.loads(body)
    except ValueError:
        # не JSON: страница-заглушка, защита от ботов, переезд API — показываем, что пришло
        sample = re.sub(r"\s+", " ", body[:80])
        raise ValueError(f"ответ не JSON ({ctype or 'без типа'}, {len(body)} байт: {sample!r})") from None


def _record_genres():
    """Жанры Радио Рекорд: с сайта (кэш на неделю в data/radio_record.json) или встроенный список."""
    quality = str(_options.get("record_quality", "320"))
    try:
        st = os.stat(CACHE_FILE)
        if time.time() - st.st_mtime < 7 * 86400:
            with open(CACHE_FILE, encoding="utf-8") as f:
                items = json.load(f)
            if items:
                return [Genre(t, u, search=f"record {t}") for t, u in items]
    except (OSError, ValueError):
        pass
    try:
        # сайт отдаёт API своему плееру — представляемся браузером с этого сайта
        data = _http_json("https://www.radiorecord.ru/api/stations/", headers={
            "User-Agent": "Mozilla/5.0 (X11; Linux aarch64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130 Safari/537.36",
            "Referer": "https://www.radiorecord.ru/", "X-Requested-With": "XMLHttpRequest"})
        stations = (data.get("result") or {}).get("stations") if isinstance(data, dict) else None
        items = []
        for s in stations or []:
            url = s.get(f"stream_{quality}") or s.get("stream_320") or s.get("stream_128") or s.get("stream_64")
            if s.get("title") and url:
                items.append((s["title"], url))     # поиск в radio-browser — «record <жанр>»
        if len(items) >= 10:
            os.makedirs(os.path.dirname(CACHE_FILE), exist_ok=True)
            with open(CACHE_FILE, "w", encoding="utf-8") as f:
                json.dump(items, f, ensure_ascii=False)
            logger.info(f"Радио Рекорд: {len(items)} жанров с сайта")
            return [Genre(t, u, search=f"record {t}") for t, u in items]
        logger.info("Радио Рекорд: сайт ответил без списка станций — беру встроенный")
    except Exception as e:
        logger.info(f"Радио Рекорд: список с сайта не загрузился ({e}) — беру встроенный (он такой же)")
    return [Genre(t, RECORD_URL.format(p), search=f"record {t}") for t, p in RECORD_FALLBACK]


def _catalog():
    global _stations
    with _lock:
        if _stations is not None:
            return _stations
        st = {}
        if _options.get("record", True):
            st["record"] = Station("record", "Радио Рекорд", ["рекорд", "record", "радио рекорд"],
                                   [Genre(t, RECORD_URL.format(p), search=f"record {t}") for t, p in RECORD_FALLBACK],
                                   loader=_record_genres)
        if _options.get("zaycev", True):
            st["zaycev"] = Station("zaycev", "Зайцев FM", ["зайцев", "зайцев фм", "зайцев эф эм", "зайцы", "zaycev"],
                                   [Genre(t, [u.format(k) for u in ZAYCEV_URLS], search=f"zaycev {k}")
                                    for t, k in ZAYCEV],
                                   loader=_zaycev_genres)
        if _options.get("popular", True):
            for i, (title, aliases, url) in enumerate(POPULAR):
                st[f"pop{i}"] = Station(f"pop{i}", title, aliases, [Genre(title, url)], brand=False)
        # свои станции: {"Название": "адрес"} или {"Название": {"Жанр": "адрес", ...}}
        for i, (title, val) in enumerate((_options.get("custom") or {}).items()):
            if isinstance(val, dict):
                genres = [Genre(g, u) for g, u in val.items() if u]
            else:
                genres = [Genre(title, val)] if val else []
            if genres:
                st[f"custom{i}"] = Station(f"custom{i}", title, [], genres)
        _stations = st
        return st


def _search_online(query):
    """Станция по названию из каталога radio-browser.info (бесплатные станции со всего мира)."""
    if not _options.get("radio_browser", True) or not query:
        return None
    key = _skeleton(query)
    if key in _found:
        return _found[key]
    variants = [query]
    latin = "".join(_RU.get(c, c) for c in query.lower())
    if latin != query.lower():
        variants.append(latin)
    servers = list(RB_SERVERS)
    random.shuffle(servers)
    for name in variants:
        for host in servers:
            try:
                url = (f"https://{host}/json/stations/search?" +
                       urllib.parse.urlencode({"name": name, "limit": 20, "hidebroken": "true",
                                               "order": "clickcount", "reverse": "true"}))
                items = _http_json(url, timeout=6)
            except Exception as e:
                logger.debug(f"radio-browser {host}: {e}")
                continue
            items = [x for x in items if x.get("url_resolved") or x.get("url")]
            if not items:
                break                          # сервер ответил: такой станции нет — пробуем другое написание
            # точнее по названию, затем свои (RU), затем популярнее
            items.sort(key=lambda x: (round(_score(query, x.get("name", "")), 1), x.get("countrycode") == "RU",
                                      x.get("clickcount", 0)), reverse=True)
            x = items[0]
            if _score(query, x.get("name", "")) < 0.5:
                break
            title = re.sub(r"\s+", " ", x.get("name", query)).strip()[:60]
            st = Station(f"rb:{x.get('stationuuid', title)}", title, [query],
                         [Genre(title, x.get("url_resolved") or x.get("url"))])
            _found[key] = st
            threading.Thread(target=_rb_click, args=(host, x.get("stationuuid")), daemon=True).start()
            logger.info(f"Радио «{query}»: нашлась станция {title} ({x.get('countrycode')}, {x.get('codec')} "
                        f"{x.get('bitrate')} кбит/с)")
            return st
    return None


def _rb_search(name, limit=100):
    """Сырой поиск в radio-browser: станции с рабочим адресом, популярные первыми. [] — не нашлось или нет сети."""
    servers = list(RB_SERVERS)
    random.shuffle(servers)
    for host in servers:
        try:
            url = (f"https://{host}/json/stations/search?" +
                   urllib.parse.urlencode({"name": name, "limit": limit, "hidebroken": "true",
                                           "order": "clickcount", "reverse": "true"}))
            return [x for x in _http_json(url, timeout=8) if x.get("url_resolved") or x.get("url")]
        except Exception as e:
            logger.debug(f"radio-browser {host}: {e}")
    return []


def _zaycev_genres():
    """Каналы Зайцев FM из radio-browser: «Zaycev.FM Pop», «Зайцев.FM - RnB»… -> жанры станции.
    Известные каналы получают русское название из ZAYCEV, остальные — как в каталоге; старые адреса — запасом."""
    found = {}
    for q in ("zaycev", "зайцев"):
        for x in _rb_search(q):
            name = re.sub(r"\s+", " ", x.get("name", "")).strip()
            m = re.match(r"^(radio\s+)?(zaycev|зайцев)[\s.]*(fm|фм)?[\s:\-–—|.]*(.*)$", name, re.I)
            if not m:
                continue
            suffix = m.group(4).strip(" -–—()") or "Главный"
            key = _skeleton(suffix)
            if key not in found:                 # самый популярный вариант канала
                found[key] = (suffix, x.get("url_resolved") or x.get("url"))
    if not found:
        logger.warning("Зайцев FM: каталог radio-browser недоступен или каналов нет — беру старые адреса")
        return None
    genres, used = [], set()
    for title, k in ZAYCEV:                      # сначала известные каналы — с русскими названиями
        hit = next((key for key, (suffix, _u) in found.items() if key not in used and
                    (_score(k, suffix, False) > 0.8 or _score(title, suffix) > 0.85)), None)
        if hit:
            used.add(hit)
            genres.append(Genre(title, [found[hit][1]] + [u.format(k) for u in ZAYCEV_URLS], aliases=[found[hit][0]]))
    for key, (suffix, url) in found.items():
        if key not in used:
            genres.append(Genre(suffix, url))
    logger.info(f"Зайцев FM: {len(genres)} каналов из каталога radio-browser")
    return genres


def _rb_click(host, uuid):
    """Каталог radio-browser просит отмечать прослушивания — так он знает популярные станции."""
    if uuid:
        try:
            _http_json(f"https://{host}/json/url/{uuid}", timeout=5)
        except Exception:
            pass


# ---------------- запомненное ----------------

def _load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _remember(ch):
    with _lock:
        state = _load_state()
        state["last"] = ch.station.id
        state.setdefault("genres", {})[ch.station.id] = ch.genre.title
        if ch.station.id.startswith("rb:"):
            state.setdefault("found", {})[ch.station.id] = [ch.station.title, ch.url]
        try:
            os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
            with open(STATE_FILE, "w", encoding="utf-8") as f:
                json.dump(state, f, ensure_ascii=False, indent=1)
        except OSError as e:
            logger.debug(e)


def _station_by_id(sid):
    st = _catalog()
    if sid in st:
        return st[sid]
    found = _load_state().get("found", {}).get(sid)
    if found:
        return Station(sid, found[0], [], [Genre(found[0], found[1])])
    return None


def _channel(station, genre_query=""):
    """Канал станции: названный жанр, иначе тот, что слушали в прошлый раз, иначе первый."""
    genres = station.genres
    if not genres:
        return None
    g = _best(genre_query, genres) if genre_query else None
    if g is None and not genre_query:
        last = _load_state().get("genres", {}).get(station.id)
        g = next((x for x in genres if x.title == last), None)
    if g is None and genre_query:
        return None
    return Channel(station, genres.index(g) if g is not None else 0)


# ---------------- разбор фразы ----------------

def _split_station(text, strict=False):
    """«рекорд дип» -> (Станция «Радио Рекорд», "дип"). Название станции — в начале фразы.
    strict — фраза без слова «радио» («включи рекорд»): только явные названия, чтобы «включи ретро лампу»
    осталась командой умного дома."""
    words = text.split()
    stations = list(_catalog().values())
    if strict:
        stations = [s for s in stations if s.brand] + \
                   [Station(s.id, s.title, [], s._genres, brand=False) for s in stations if not s.brand]
    best = None
    for n in range(min(4, len(words)), 0, -1):
        head = " ".join(words[:n])
        st = _best(head, stations, limit=0.9 if strict else 0.84, partial=not strict)
        if st is None:
            continue
        sc = max(_score(head, x, not strict) for x in [st.title] + st.aliases)
        if best is None or sc > best[0] + 0.02:      # «зайцев к поп»: «зайцев» точнее, чем «зайцев к»
            best = (sc, st, n)
    if best is None:
        return None, text
    st = best[1]
    if strict and not st.brand:
        st = _catalog().get(st.id, st)
    return st, " ".join(words[best[2]:])


def _resolve(text):
    """(Channel | None, текст ошибки). Пусто — последнее радио; «рекорд дип», «дип» (жанр той же станции), «джаз»."""
    text = re.sub(r"^(радио|радиостанци\w*|станци\w*|эфир)\s*", "", text.strip())
    text = re.sub(r"\b(жанр\w*|канал\w*)\b", "", text).strip()
    if not text:
        state = _load_state()
        st = _station_by_id(state.get("last") or _options.get("default_station", "record")) or \
            next(iter(_catalog().values()), None)
        if st is None:
            return None, "Не настроено ни одной радиостанции"
        return _channel(st), None
    station, rest = _split_station(text)
    if station is not None:
        ch = _channel(station, rest)
        if ch is None:
            return None, f"У станции {station.title} нет жанра {rest}. Спросите: какие есть жанры"
        return ch, None
    # жанр без станции: сначала у последней станции, потом у остальных станций с жанрами
    last = _station_by_id(_load_state().get("last") or "")
    order = ([last] if last else []) + [s for s in _catalog().values() if s is not last and len(s.genres) > 1]
    for st in order:
        g = _best(text, st.genres, limit=0.8)
        if g is not None:
            return Channel(st, st.genres.index(g)), None
    st = _search_online(text)
    if st is not None:
        return Channel(st, 0), None
    return None, f"Не нашла радио {text}"


# ---------------- команды ----------------

def start(core: VACore):
    manifest = {
        "name": "Интернет-радио",
        "version": "1.0",
        "require_online": True,
        "description": "Радио Рекорд, Зайцев FM, популярные станции и каталог radio-browser.info. "
                       "Станция, затем жанр. Играет через плеер и линии Яндекс Музыки.\n"
                       "Команды: включи радио [станция] [жанр] [на кухне|везде], включи жанр <жанр>, "
                       "следующий|предыдущий жанр, какие есть жанры, какие есть радиостанции",
        "options_label": {
            "enabled": "Включить интернет-радио (выключено — модуль не занимает ресурсы)",
            "default_station": "Станция по умолчанию (record, zaycev)",
            "record": "Радио Рекорд",
            "record_quality": "Качество Радио Рекорд, кбит/с (64, 128, 320)",
            "zaycev": "Зайцев FM",
            "popular": "Популярные станции (Европа Плюс, Русское Радио, Ретро FM, Авторадио, Шансон)",
            "radio_browser": "Искать другие станции в каталоге radio-browser.info",
            "custom": "Свои станции: {\"Название\": \"адрес\"} или {\"Название\": {\"Жанр\": \"адрес\"}}",
        },
        "default_options": {
            "enabled": True,
            "default_station": "record",
            "record": True,
            "record_quality": "320",
            "zaycev": True,
            "popular": True,
            "radio_browser": True,
            "custom": {},
        },
        "commands": {
            "включи радио|поставь радио|радио|включи радиостанцию|включи станцию|переключи радио|"
            "переключи станцию|поставь станцию": cmd_radio,
            "включи жанр|поставь жанр|переключи жанр|переключи на жанр|жанр": cmd_genre,
            "следующий жанр|следующая станция|другой жанр|смени жанр": (cmd_step, +1),
            "предыдущий жанр|предыдущая станция|прошлый жанр": (cmd_step, -1),
            "какие есть жанры|какие жанры|список жанров|какие жанры есть": cmd_genres,
            "какие есть радиостанции|какие есть станции|какие радиостанции|список радиостанций|какое есть радио":
                cmd_stations,
        },
    }
    return manifest


def start_with_options(core: VACore, manifest: dict):
    global _core, _options
    _core, _options = core, manifest["options"]
    if not _options.get("enabled", True):
        manifest["commands"] = {}           # выключено: ни команд, ни каталогов
        print("plugin_radio: интернет-радио выключено в настройках")
        return manifest
    core.radio_enabled = True                # plugin_yandex_music отдаст «включи радио» сюда
    core.radio_try_handle = radio_try_handle
    return manifest


def _engine(core):
    if getattr(core, "music_start", None) is None:
        core.say("Для радио нужен плагин Яндекс Музыки: он играет музыку по комнатам. Включите его")
        return False
    return True


def _play(core, phrase, resolver):
    if not _engine(core):
        return
    holder = {}

    def starter(player, rest):
        ch, err = resolver(rest)
        holder["err"] = err
        if ch is None:
            return None
        res = player.play_radio(ch)
        if res is not None:
            _remember(ch)
        return res

    def announce(res):
        if res is None:
            return holder.get("err") or "Радио не отвечает. Попробуйте другую станцию"
        return f"Включаю {res.describe()}"

    core.music_start(core, phrase, starter, announce, need_token=False)


def cmd_radio(core: VACore, phrase: str):
    _play(core, phrase, _resolve)


def _current(core):
    p = core.music_target_player(core) if getattr(core, "music_target_player", None) else None
    return p if p is not None and getattr(p, "radio", None) is not None else None


def cmd_genre(core: VACore, phrase: str):
    """«включи жанр дип»: жанр станции, которая играет здесь (или последней)."""
    query = re.sub(r"^(жанр\w*)\s*", "", phrase.strip())
    p = _current(core)
    station = p.radio.station if p else _station_by_id(_load_state().get("last") or "")

    def resolve(rest):
        q = re.sub(r"^(жанр\w*)\s*", "", rest.strip()) or query
        if station is not None and len(station.genres) > 1:
            g = _best(q, station.genres)
            if g is not None:
                return Channel(station, station.genres.index(g)), None
        return _resolve(q)

    _play(core, phrase, resolve)


def cmd_step(core: VACore, phrase: str, d: int):
    p = _current(core)
    if p is None:
        core.say("Сейчас радио не играет")
        return
    if not p.radio.step(d):
        core.say("У этой станции один эфир, без жанров")
        return

    server = getattr(core, "rooms_server", None)
    room = getattr(core, "current_room", None)
    token = server.task_token(room) if server is not None else None

    def go():
        p._radio_loaded, p._radio_fails = False, 0
        res = p._play_radio()
        text = f"Включаю {res.describe()}" if res else "Радио не отвечает"
        if server is not None:
            server.run_in_commands(room, lambda: core.say(text), token=token)
        else:
            core.say(text)

    threading.Thread(target=go, daemon=True).start()


def _plural(n, one, few, many):
    if n % 10 == 1 and n % 100 != 11:
        return one
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return few
    return many


def _say_list(core, head, names, limit=12):
    names = list(names)
    if len(names) > limit:
        sample = names[:limit]
        core.say(f"{head}: {', '.join(sample)} и ещё {len(names) - limit}")
    else:
        core.say(f"{head}: {', '.join(names)}")


def cmd_genres(core: VACore, phrase: str):
    rest = re.sub(r"^(у|на|в)\s+", "", phrase.strip())
    station = _split_station(rest)[0] if rest else None
    if station is None:
        p = _current(core)
        station = p.radio.station if p else _station_by_id(_load_state().get("last") or
                                                          _options.get("default_station", "record"))
    if station is None:
        core.say("Какой станции? Например: какие жанры у радио рекорд")
        return

    server = getattr(core, "rooms_server", None)
    room = getattr(core, "current_room", None)
    token = server.task_token(room) if server is not None else None

    def go():
        genres = station.genres             # Рекорд может загрузиться с сайта — не в потоке распознавания

        def say():
            if len(genres) <= 1:
                core.say(f"У станции {station.title} один эфир, без жанров")
            else:
                _say_list(core, f"У станции {station.title} {len(genres)} {_plural(len(genres), 'жанр', 'жанра', 'жанров')}, например",
                          [g.title for g in genres])
        if server is not None:
            server.run_in_commands(room, say, token=token)
        else:
            say()

    threading.Thread(target=go, daemon=True).start()


def cmd_stations(core: VACore, phrase: str):
    st = list(_catalog().values())
    if not st:
        core.say("Не настроено ни одной радиостанции")
        return
    with_genres = [s.title for s in st if s.id in ("record", "zaycev")]
    text = ", ".join(s.title for s in st)
    if with_genres:
        text += ". С жанрами: " + " и ".join(with_genres)
    if _options.get("radio_browser", True):
        text += ". Другие станции найду по названию"
    core.say("Есть станции: " + text)


def radio_try_handle(core, phrase):
    """Для общих «включи …» (plugin_homeassistant → plugin_yandex_music): «включи рекорд», «включи зайцев рок»."""
    p = phrase.strip()
    if re.match(r"^(радио|радиостанци\w*)\b", p):
        cmd_radio(core, p)
        return True
    if re.match(r"^(жанр\w*)\b", p):
        cmd_genre(core, p)
        return True
    station, _rest = _split_station(p, strict=True) if p else (None, p)
    if station is not None:
        cmd_radio(core, p)
        return True
    return False
