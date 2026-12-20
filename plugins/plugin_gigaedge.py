# Умный дом через локальную модель GigaEdge-LLM (Сбер, MIT) — ТЕСТОВЫЙ РЕЖИМ.
# Модель понимает свободные команды, которые правила plugin_homeassistant не разбирают:
#   «выключи свет на кухне и закрой жалюзи», «сделай яркость торшера как у люстры», «открой шторы наполовину»,
#   «потеплее в спальне», «какая влажность в детской», «поставь кондиционер на двадцать два».
# Работает без интернета: модель (91 МБ) крутится в llama-server на приставке. Установка:
#   bash scripts/rk3528/get_gigaedge.sh      (собирает llama.cpp с патчами SDK и скачивает модель)
#
# Режимы (mode):
#   fallback — модель берёт то, что не разобрали правила: Home Assistant «не нашла устройство» и незнакомые фразы
#              про дом (до нейросети Gemini; если модель ничего не сделала — фраза уходит в Gemini);
#   primary  — команды умного дома сначала идут в модель, правила — запасной путь, если модель не справилась.
# dry_run — модель отвечает и показывает вызовы в журнале, но в Home Assistant ничего не выполняется.
# Проверить фразу без голоса: вкладка «Система» -> «GigaEdge (тест)».

import ctypes
import json
import logging
import os
import re
import signal
import subprocess
import threading
import time
from collections import deque


from vacore import VACore, DialogTimeout
from utils import gigaedge as ge

modname = os.path.basename(__file__)[:-3]
logger = logging.getLogger(__name__)
journal = logging.getLogger("rooms")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GE_DIR = os.path.join(ROOT, "models", "gigaedge")
START_MARK = "=== запуск llama-server"

# слова, по которым незнакомая фраза похожа на команду дому (режим fallback)
HOME_WORDS = re.compile(
    r"\b(включ|выключ|отключ|зажг|погас|откр|закр|опуст|подним|сделай|постав|убав|прибав|уменьш|увелич|"
    r"ярче|темнее|тепл|холодн|потепл|похолод|прохлад|громче|тише|свет|ламп|люстр|торшер|бра|подсветк|лент|"
    r"штор|жалюзи|занавес|ворот|кондиционер|обогрев|батаре|отоплен|термостат|вентилятор|увлажнител|пылесос|"
    r"розетк|телевизор|чайник|бойлер|температур|влажност|яркост|сценари|кран|клапан|датчик)\w*", re.I)

_state = {"proc": None, "log": deque(maxlen=60), "house": ge.House(), "house_error": "", "lock": threading.Lock(),
          "assistant": None, "client": None, "server_error": "", "warm_key": None, "warmed": set(), "warm_lock": threading.Lock(), "last": deque(maxlen=30), "started": 0.0}


def start(core: VACore):
    return {
        "name": "GigaEdge (умный дом, тест)",
        "version": "0.1",
        "require_online": False,
        "description": "Локальная модель GigaEdge-LLM понимает свободные команды умному дому. Тестовый режим.",
        "default_options": {
            "enabled": False,
            "mode": "fallback",          # fallback | primary
            "dry_run": False,
            "persona": "female/informal",
            "server_url": "",            # пусто — запустить свой llama-server
            "server_bin": os.path.join(GE_DIR, "llama-server"),
            "model_path": os.path.join(GE_DIR, "function_calling.gguf"),
            "port": 8091,
            "threads": 3,                # генерация: от 4 потоков не быстрее (упирается в память)
            "threads_batch": 4,          # чтение промпта: 4 потока на ~20% быстрее (замер на RK3528)
            "ctx": 3072,
            "extra_args": "",
            "scenario_prefix": "Сценарий",
            "exclude": [],               # маски entity_id, которые модели не показывать: ["switch.*_led", ...]
            "with_area_only": False,
            "assist_only": True,         # только сущности, открытые для Assist (как в SDK)
            "rename": [],                # «entity_id=Имя»: как назвать устройство для модели
            "quick_reply": True,         # всё удалось — ответ из фразы, без второго раунда модели
            "expand_lights": True,       # «свет на кухне» — все лампы кухни, даже если модель выбрала одну
            "refresh_minutes": 5,
            "timeout_sec": 25,
            "history_sec": 45,
        },
        "commands": {
            "гига|умный дом|скажи дому": llm_cmd,
        },
    }


def start_with_options(core: VACore, manifest: dict):
    o = manifest["options"]
    core.smart_home_llm = handle            # крючок для plugin_homeassistant
    _load_last()
    prev = getattr(core, "unknown_command_handler", None)     # plugin_gemini: плагины грузятся по алфавиту

    def unknown(core_, text):
        return _unknown(core_, text, prev)
    core.unknown_command_handler = unknown
    if not o.get("enabled"):
        return
    threading.Thread(target=_boot, args=(core, dict(o)), name="gigaedge-boot", daemon=True).start()


# ---------------------------------------------------------------- llama-server
def _url(o):
    return (o.get("server_url") or "").strip() or f"http://127.0.0.1:{int(o.get('port', 8091))}"


def _pdeathsig():
    # llama-server умирает вместе с Русланой (перезапуск через os._exit не оставит сирот)
    try:
        ctypes.CDLL("libc.so.6").prctl(1, signal.SIGTERM)    # PR_SET_PDEATHSIG
    except Exception:
        pass


def _spawn(o):
    binp, model = o.get("server_bin"), o.get("model_path")
    if not os.path.isfile(binp) or not os.path.isfile(model):
        raise FileNotFoundError(f"нет {binp if not os.path.isfile(binp) else model} — "
                                f"запустите scripts/rk3528/get_gigaedge.sh")
    args = [binp, "-m", model, "--host", "127.0.0.1", "--port", str(int(o.get("port", 8091))),
            "-c", str(int(o.get("ctx", 3072))), "-t", str(int(o.get("threads", 3))),
            "-tb", str(int(o.get("threads_batch", 4))), "-b", "128", "-ub", "128", "-np", "1",
            "-fa", "on", "--swa-full", "--special", "--no-webui", "--temp", "0",
            "--cache-ram", "512"]   # кэш промптов по комнатам (своя строка «Ты стоишь в …»)
    args += (o.get("extra_args") or "").split()
    logger.info("GigaEdge: " + " ".join(args))
    _state["log"].append(f"{START_MARK} {time.strftime('%H:%M:%S')} ===")
    proc = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace",
                            cwd=os.path.dirname(binp), preexec_fn=_pdeathsig)

    def pump():
        for line in proc.stdout:
            _state["log"].append(line.rstrip())
    threading.Thread(target=pump, name="gigaedge-log", daemon=True).start()
    return proc


def _log_tail(n=4):
    lines = list(_state["log"])
    marks = [i for i, x in enumerate(lines) if x.startswith(START_MARK)]
    lines = [x for x in lines[marks[-1] + 1 if marks else 0:] if x.strip()]
    return " | ".join(lines[-n:]) or "журнал пуст"


def _wait_health(client, proc, limit=120):
    for _ in range(limit):
        if client.health():
            return
        if proc is not None and proc.poll() is not None:
            raise RuntimeError(f"llama-server завершился при запуске (код {proc.returncode}): {_log_tail()}")
        time.sleep(1)
    raise RuntimeError(f"llama-server не ответил за {limit} с: {_log_tail()}")


def _boot(core, o):
    """Запуск и присмотр: упавший llama-server перезапускается (не больше 5 раз за 10 минут)."""
    own = not (o.get("server_url") or "").strip()
    client = ge.LlamaClient(_url(o), timeout=float(o.get("timeout_sec", 25)))
    _state["client"] = client
    _state["assistant"] = ge.Assistant(client, history_sec=float(o.get("history_sec", 45)))
    restarts = deque(maxlen=5)
    first = True
    while True:
        try:
            if own:
                _state["proc"] = _spawn(o)
            _state["started"] = time.time()
            _wait_health(client, _state["proc"])
            _state["server_error"] = ""
            journal.info(f"GigaEdge: модель загружена за {time.time() - _state['started']:.1f} с")
            if first:
                try:
                    _refresh_house(core, force=True)
                except Exception as e:
                    _state["house_error"] = str(e)
                    journal.warning(f"GigaEdge: дом не прочитан: {e}")
            first = False
            _state["warm_key"] = None
            _warm(core, None)
        except FileNotFoundError as e:
            _state["server_error"] = str(e)
            journal.warning(f"GigaEdge: {e}")
            return
        except Exception as e:
            _state["server_error"] = str(e)
            journal.warning(f"GigaEdge: {e}")
        if not own:
            return
        proc = _state["proc"]
        if proc is not None:
            proc.wait()
            _state["server_error"] = f"llama-server упал (код {proc.returncode}): {_log_tail()}"
            journal.warning("GigaEdge: " + _state["server_error"])
        now = time.time()
        restarts.append(now)
        if len(restarts) == restarts.maxlen and now - restarts[0] < 600:
            _state["server_error"] += " — перезапуски прекращены (5 за 10 минут)"
            journal.warning("GigaEdge: llama-server падает раз за разом, перезапуски прекращены")
            return
        time.sleep(5)
        journal.info("GigaEdge: перезапускаю llama-server")


def _ready():
    return _state["assistant"] is not None and _state["client"].health()


# ---------------------------------------------------------------- Home Assistant
def _HA(core):
    """REST Home Assistant с настройками plugin_homeassistant."""
    o = dict(core.plugin_options("plugin_homeassistant") or {})
    if not o.get("token") and os.environ.get("SUPERVISOR_TOKEN"):
        o.update(url="http://supervisor/core", token=os.environ["SUPERVISOR_TOKEN"])
    return ge.HaRest(o.get("url"), o.get("token"))


def _refresh_house(core, force=False):
    o = core.plugin_options(modname)
    house = _state["house"]
    if not force and house.devices and time.time() - house.time < float(o.get("refresh_minutes", 5)) * 60:
        return house
    with _state["lock"]:
        before = house.text
        ha = _HA(core)
        if not ha.token:
            raise RuntimeError("Home Assistant не настроен (токен в настройках plugin_homeassistant)")
        ha.load_house(house, exclude=o.get("exclude") or [], scenario_prefix=o.get("scenario_prefix", ""),
                      with_area_only=bool(o.get("with_area_only")), assist_only=bool(o.get("assist_only", True)),
                      rename=o.get("rename") or [])
        _state["house_error"] = ""
        if house.text != before:
            for issue in house.issues[:10]:
                journal.info(f"GigaEdge: {issue}")
            journal.info(f"GigaEdge: в описании дома {len(house.devices)} устройств, {len(house.text)} знаков")
            if before and _state["assistant"] is not None:      # дом изменился — прогреть комнаты заново
                threading.Thread(target=_warm, args=(core, None), name="gigaedge-warm", daemon=True).start()
        return house


def _room_name(core, house):
    room = getattr(core, "current_room", None)
    name = (getattr(room, "name", "") or "").strip()
    areas = {d.area.lower(): d.area for d in house.devices.values() if d.area}
    return areas.get(name.lower(), "")


def _room_areas(core, house):
    """Зоны HA, в которых стоят клиенты Русланы (по названию комнаты клиента), и «без комнаты»."""
    areas = {d.area.lower(): d.area for d in house.devices.values() if d.area}
    server = getattr(core, "rooms_server", None)
    names = [""]
    for room in list(getattr(server, "rooms", {}).values()) if server is not None else []:
        area = areas.get((getattr(room, "name", "") or "").strip().lower())
        if area and area not in names:
            names.append(area)
    return names


def _warm(core, room_name=None):
    """Заранее посчитать начало промпта (система + дом) — для каждой комнаты свой вариант: строка
    «Ты стоишь в …» идёт перед домом, и без прогрева первая фраза в новой комнате читает весь дом заново
    (на RK3528 ~17 с). llama-server хранит прогретые варианты в памяти (--cache-ram) и подставляет нужный."""
    o = core.plugin_options(modname)
    house = _state["house"]
    if _state["assistant"] is None or not house.text:
        return
    rooms = [room_name or ""] if room_name is not None else _room_areas(core, house)
    with _state["warm_lock"]:
        if _state["warm_key"] != house.text:
            _state["warm_key"], _state["warmed"] = house.text, set()
        for room in rooms:
            system = ge.system_prompt(o.get("persona", ""), room)
            if system in _state["warmed"]:
                continue
            t0 = time.time()
            _state["assistant"].warm(system, house.text)
            _state["warmed"].add(system)
            logger.info(f"GigaEdge: прогрев «{room or 'без комнаты'}» {time.time() - t0:.1f} с")
        # последней прогреваем комнату по умолчанию — она останется в самом слоте
        if room_name is None and rooms:
            _state["assistant"].warm(ge.system_prompt(o.get("persona", ""), rooms[0]), house.text)


# ---------------------------------------------------------------- последние запросы (переживают перезапуск)
LAST_FILE = os.path.join(ROOT, "data", "gigaedge_last.json")
SOURCES = {"miss": "голос: правила не нашли устройство", "unknown": "голос: правила не поняли фразу",
           "primary": "голос: основной режим", "followup": "голос: ответ на уточнение",
           "": "голос: «умный дом …»"}


def _load_last():
    try:
        with open(LAST_FILE, encoding="utf-8") as f:
            _state["last"].extend(json.load(f)[:_state["last"].maxlen])
    except (OSError, ValueError):
        pass


def _remember(entry):
    _state["last"].appendleft(entry)
    try:
        os.makedirs(os.path.dirname(LAST_FILE), exist_ok=True)
        tmp = LAST_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(list(_state["last"]), f, ensure_ascii=False)
        os.replace(tmp, LAST_FILE)
    except OSError as e:
        logger.warning(f"GigaEdge: не сохранить последние запросы: {e}")


# ---------------------------------------------------------------- ход
def run_query(core, text, dry_run=None, room_name=None, key="test", use_history=False, source="тест"):
    """Синхронно: фраза -> модель -> вызовы -> ответ. Для веб-интерфейса и потоков плагина."""
    o = core.plugin_options(modname)
    if _state["assistant"] is None:
        raise RuntimeError(_state["server_error"] or "GigaEdge выключен в настройках")
    if not _state["client"].health():
        proc = _state["proc"]
        if _state["server_error"]:
            raise RuntimeError(_state["server_error"])
        if proc is not None and proc.poll() is None:
            raise RuntimeError("модель ещё загружается")
        raise RuntimeError(f"llama-server не отвечает по {_state['client'].url}")
    house = _refresh_house(core)
    if not house.devices:
        raise RuntimeError("в описании дома нет устройств")
    room = room_name if room_name is not None else _room_name(core, house)
    system = ge.system_prompt(o.get("persona", ""), room)
    dry = o.get("dry_run", False) if dry_run is None else dry_run
    ex = ge.Executor(house, _HA(core), dry_run=dry)
    turn = _state["assistant"].ask(text, system, house, ex, key=key, use_history=use_history,
                                   quick=bool(o.get("quick_reply", True)), persona=o.get("persona", ""),
                                   room=room, expand_lights=bool(o.get("expand_lights", True)))
    d = turn.as_dict()
    d.update(room=room, dry_run=dry, devices=len(house.devices))
    _remember(dict(d, time=time.strftime("%d.%m %H:%M:%S"), source=source))
    return turn, d


def handle(core: VACore, text: str, fallback=None, source="") -> bool:
    """Взять фразу модели (в фоне). fallback() — что сделать, если модель не справилась (в потоке команд).
    Возвращает False, если модель недоступна — тогда вызывающий работает как обычно."""
    o = core.plugin_options(modname)
    if not o.get("enabled") or _state["assistant"] is None:
        return False
    if source == "primary" and o.get("mode") != "primary":
        return False
    room = getattr(core, "current_room", None)
    server = getattr(core, "rooms_server", None)
    key = getattr(room, "id", None) or "local"

    def in_room(fn):
        if server is not None:
            server.run_in_commands(room, fn)
        else:
            fn()

    def work():
        try:
            turn, d = run_query(core, text, key=key, use_history=True, source=SOURCES.get(source, "голос"))
        except Exception as e:
            journal.warning(f"GigaEdge: «{text}»: {e}")
            if fallback is not None:
                in_room(fallback)
            return
        calls = "; ".join(f"{x['call'].replace(ge.CALL, '')} -> {x['result']}" for x in d["log"] if "call" in x)
        journal.info(f"GigaEdge{' (без выполнения)' if d['dry_run'] else ''} {d['total_ms'] / 1000:.1f} с: "
                     f"«{text}» -> {calls or 'без вызовов'} -> «{turn.reply}»")
        if not turn.acted and fallback is not None and not turn.await_user:
            in_room(fallback)                 # модель отказалась — пусть решают правила / Gemini
            return
        reply = turn.reply or "Готово"
        if turn.await_user:
            in_room(lambda: _ask_followup(core, reply, key))
        else:
            in_room(lambda: core.say(reply))

    threading.Thread(target=work, name="gigaedge", daemon=True).start()
    return True


def _ask_followup(core, question, key):
    """Модель переспросила («В какой комнате?») — ждём ответ без имени и продолжаем с историей."""
    def dialog():
        try:
            answer = yield (question, 12)
        except DialogTimeout:
            _state["assistant"].forget(key)
            return
        if answer and answer.strip():
            handle(core, answer.strip(), source="followup")
    core.dialog_start(dialog())


def _unknown(core, text, prev):
    o = core.plugin_options(modname)
    if o.get("enabled") and _state["assistant"] is not None and len(text) > 3 and HOME_WORDS.search(text):
        def to_prev():
            if prev is None or not prev(core, text):
                core.say(core.plugin_options("core")["replyNoCommandFound"])
        if handle(core, text, fallback=to_prev, source="unknown"):
            return True
    return prev(core, text) if prev is not None else False


def llm_cmd(core: VACore, phrase: str):
    """«Руслана, гига выключи всё на кухне» — явно спросить модель (в любом режиме, если она включена)."""
    if not phrase.strip():
        core.say("Что сказать умному дому?")
        return
    if not handle(core, phrase.strip()):
        core.say("Модель GigaEdge не запущена")


# ---------------------------------------------------------------- веб-интерфейс
def status(core) -> dict:
    o = core.plugin_options(modname)
    proc = _state["proc"]
    rss = None
    if proc is not None and proc.poll() is None:
        try:
            with open(f"/proc/{proc.pid}/status") as f:
                for line in f:
                    if line.startswith("VmRSS:"):
                        rss = int(line.split()[1]) // 1024
        except OSError:
            pass
    house = _state["house"]
    return {"enabled": bool(o.get("enabled")), "mode": o.get("mode"), "dry_run": bool(o.get("dry_run")),
            "running": _state["assistant"] is not None and _state["client"].health(),
            "external": bool((o.get("server_url") or "").strip()), "rss_mb": rss,
            "error": "; ".join(x for x in (_state["server_error"], _state["house_error"]) if x), "devices": len(house.devices), "source": house.source, "scene": house.text,
            "issues": house.issues[:200], "server_log": list(_state["log"])[-15:], "last": list(_state["last"]),
            "files": {"server_bin": os.path.isfile(o.get("server_bin", "")),
                      "model": os.path.isfile(o.get("model_path", ""))}}


def web_test(core, text, dry_run=True, room=""):
    if not text.strip():
        raise ValueError("пустая фраза")
    _, d = run_query(core, text.strip(), dry_run=dry_run, room_name=room or "", key="web", use_history=False)
    return d


def web_refresh(core):
    _refresh_house(core, force=True)
    threading.Thread(target=_warm, args=(core, None), daemon=True).start()
    return status(core)
