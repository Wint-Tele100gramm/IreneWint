# Assist из Home Assistant: фразу, которую не поняли правила Русланы, разбирает сам Home Assistant —
# встроенными фразами Assist (без интернета, понимает зоны, этажи, алиасы и свои предложения из
# custom_sentences) или выбранным там агентом (например, с нейросетью).
#
# Работает через REST API Home Assistant (/api/conversation/process) с адресом и токеном
# из настроек плагина Home Assistant. Ничего не грузит в память: только HTTP-запросы.
#
# Место в цепочке (utils/smart_home_chain): правила -> Assist -> GigaEdge -> Gemini.
#   fallback — Assist получает то, что не поняли правила: «не нашла устройство» и незнакомые фразы про дом
#              (с «all_unknown» — любые незнакомые, удобно с агентом-нейросетью);
#   primary  — команды умному дому сначала идут в Assist, правила — если Assist не понял.
# Если Assist не понял (no_intent_match) или не нашёл устройство (no_valid_targets), фраза идёт дальше.
# Комната: если во фразе нет зоны, а клиент стоит в зоне Home Assistant, Руслана переспрашивает Assist
# с добавкой «на кухне» / «в детской».

import logging
import os
import threading
import time

import requests

from vacore import VACore, DialogTimeout
from utils import smart_home_chain as chain

modname = os.path.basename(__file__)[:-3]
logger = logging.getLogger(__name__)
journal = logging.getLogger("rooms")

FALL_THROUGH = {"no_intent_match", "no_valid_targets", "failed_to_handle", "unknown"}
_conv = {}            # комната -> (время, conversation_id): уточнения и диалоги агента
_areas = {"t": 0.0, "list": []}
_last = []            # последние ответы — для веб-интерфейса


def start(core: VACore):
    return {
        "name": "Assist из Home Assistant",
        "version": "1.0",
        "require_online": False,
        "description": "Непонятые фразы разбирает Assist Home Assistant (его фразы, зоны, алиасы, агент).",
        "default_options": {
            "enabled": False,
            "mode": "fallback",          # fallback | primary
            "agent_id": "",              # пусто — агент по умолчанию (встроенный Assist)
            "language": "ru",
            "all_unknown": False,        # отдавать Assist любые непонятые фразы, не только про дом
            "add_room": True,            # переспросить с комнатой клиента, если во фразе её нет
            "timeout_sec": 10,
        },
        "commands": {
            "ассистент|помощник дома": assist_cmd,
        },
    }


def start_with_options(core: VACore, manifest: dict):
    chain.register(core, "Assist", 10, _chain_handler)


# ---------------------------------------------------------------- Home Assistant
def _ha(core):
    o = dict(core.plugin_options("plugin_homeassistant") or {})
    if not o.get("token") and os.environ.get("SUPERVISOR_TOKEN"):
        o.update(url="http://supervisor/core", token=os.environ["SUPERVISOR_TOKEN"])
    return (o.get("url") or "").rstrip("/") + "/api/", o.get("token") or ""


def _post(core, path, body, timeout):
    url, token = _ha(core)
    if not token:
        raise RuntimeError("Home Assistant не настроен (токен в настройках Home Assistant)")
    r = requests.post(url + path, json=body, timeout=timeout, headers={"Authorization": "Bearer " + token})
    r.raise_for_status()
    return r.json()


def _area_names(core):
    """Зоны HA — чтобы понять, названа ли комната во фразе. Берём у модуля Home Assistant (он их уже знает),
    без него — из реестра HA (кэш 10 мин)."""
    try:
        import plugins.plugin_homeassistant as ha
        names = sorted({e["area"] for e in ha._entities if e.get("area")})
        if names:
            return names
    except Exception:
        pass
    if time.time() - _areas["t"] < 600:
        return _areas["list"]
    _areas["t"] = time.time()
    try:
        from utils.gigaedge import HaRest
        url, token = _ha(core)
        reg = HaRest(url[:-len("api/")], token).registry()
        _areas["list"] = sorted({r["area"] for r in reg.values() if r.get("area")})
    except Exception as e:
        logger.info(f"Assist: зоны не получены ({e})")
    return _areas["list"]


def ask(core, text, room_key="local", room_name="", use_conversation=True):
    """Синхронно: фраза -> Assist. Возвращает dict: ok, speech, code, type, continue, tried."""
    o = core.plugin_options(modname)
    body = {"text": text, "language": o.get("language") or "ru"}
    if o.get("agent_id"):
        body["agent_id"] = o["agent_id"]
    t, cid = _conv.get(room_key, (0, None))
    if use_conversation and cid and time.time() - t < 300:
        body["conversation_id"] = cid
    timeout = float(o.get("timeout_sec", 10))
    tried = [text]
    t0 = time.time()
    data = _post(core, "conversation/process", body, timeout)
    res = _parse(data)
    # «включи свет» из кухни: Assist не знает, где стоит клиент — переспросим «включи свет на кухне»
    if (not res["ok"] and res["code"] in ("no_valid_targets", "no_intent_match") and o.get("add_room", True)
            and room_name):
        from utils import morph
        low = text.lower()
        named = any(morph.stem(a.split()[0]) in low for a in _area_names(core))
        if not named and morph.where(room_name):
            text2 = f"{text} {morph.where(room_name)}"
            tried.append(text2)
            data = _post(core, "conversation/process", dict(body, text=text2), timeout)
            res = _parse(data)
    if data.get("conversation_id"):
        _conv[room_key] = (time.time(), data["conversation_id"])
    res.update(tried=tried, ms=round((time.time() - t0) * 1000), agent=o.get("agent_id") or "по умолчанию")
    _last.insert(0, dict(res, text=text, time=time.strftime("%d.%m %H:%M:%S")))
    del _last[20:]
    return res


def _parse(data):
    resp = data.get("response") or {}
    rtype = resp.get("response_type", "")
    code = ((resp.get("data") or {}).get("code") or "") if rtype == "error" else ""
    speech = (((resp.get("speech") or {}).get("plain") or {}).get("speech") or "").strip()
    return {"ok": rtype in ("action_done", "query_answer") or (rtype and rtype != "error"),
            "type": rtype, "code": code, "speech": speech,
            "continue": bool(data.get("continue_conversation"))}


# ---------------------------------------------------------------- звено цепочки
def _chain_handler(core, text, fallback, source):
    o = core.plugin_options(modname)
    if not o.get("enabled"):
        return False
    if source == "primary" and o.get("mode") != "primary":
        return False
    if source == "unknown" and not o.get("all_unknown") and not chain.looks_like_home(text):
        return False
    return handle(core, text, fallback, source)


def handle(core, text, fallback=None, source=""):
    room = getattr(core, "current_room", None)
    server = getattr(core, "rooms_server", None)
    key = getattr(room, "id", None) or "local"
    room_name = (getattr(room, "name", "") or "").strip()

    token = server.task_token(room) if server is not None else None

    def in_room(fn):
        if server is not None:
            server.run_in_commands(room, fn, token=token)       # после «стоп» ответ не прозвучит
        else:
            fn()

    def work():
        try:
            res = ask(core, text, key, room_name)
        except Exception as e:
            journal.warning(f"Assist: «{text}»: {e}")
            if fallback is not None:
                in_room(fallback)
            else:
                in_room(lambda: core.say("Home Assistant не отвечает"))
            return
        journal.info(f"Assist {res['ms'] / 1000:.1f} с: «{' → '.join(res['tried'])}» -> "
                     f"{res['type']}{' ' + res['code'] if res['code'] else ''} «{res['speech']}»")
        if not res["ok"] and res["code"] in FALL_THROUGH and fallback is not None:
            in_room(fallback)                  # не понял / не нашёл — следующему звену (GigaEdge, Gemini)
            return
        reply = res["speech"] or ("Готово" if res["ok"] else "Не получилось")
        if res["continue"]:
            in_room(lambda: _followup(core, reply))
        else:
            in_room(lambda: core.say(reply))

    threading.Thread(target=work, name="ha-assist", daemon=True).start()
    return True


def _followup(core, question):
    """Агент ждёт ответа («В какой комнате?») — слушаем без имени, отвечаем в том же разговоре."""
    def dialog():
        try:
            answer = yield (question, 12)
        except DialogTimeout:
            return
        if answer and answer.strip():
            handle(core, answer.strip(), source="followup")
    core.dialog_start(dialog())


def assist_cmd(core: VACore, phrase: str):
    """«Руслана, ассистент, включи свет на кухне» — явно спросить Assist (если модуль включён)."""
    if not phrase.strip():
        core.say("Что передать Home Assistant?")
        return
    if not core.plugin_options(modname).get("enabled"):
        core.say("Assist выключен в настройках")
        return
    handle(core, phrase.strip())


# ---------------------------------------------------------------- веб-интерфейс
def web_test(core, text, room=""):
    if not text.strip():
        raise ValueError("пустая фраза")
    return ask(core, text.strip(), "web", room or "", use_conversation=False)


def web_agents(core):
    """Агенты разговора из Home Assistant (websocket conversation/agent/list)."""
    from websockets.sync.client import connect
    import json
    url, token = _ha(core)
    base = url[:-len("api/")]
    ws_url = ("wss://" if base.startswith("https://") else "ws://") + base.split("://", 1)[1] + "api/websocket"
    if base.startswith("http://supervisor/"):
        ws_url = "ws://supervisor/core/websocket"
    with connect(ws_url, open_timeout=8, close_timeout=2) as ws:
        json.loads(ws.recv(timeout=8))
        ws.send(json.dumps({"type": "auth", "access_token": token}))
        if json.loads(ws.recv(timeout=8)).get("type") != "auth_ok":
            raise RuntimeError("токен не принят")
        ws.send(json.dumps({"id": 1, "type": "conversation/agent/list",
                            "language": core.plugin_options(modname).get("language") or "ru"}))
        msg = json.loads(ws.recv(timeout=10))
    agents = (msg.get("result") or {}).get("agents") or []
    return [{"id": a.get("id"), "name": a.get("name") or a.get("id"),
             "ok": a.get("supported_languages") in ("*", None) or "ru" in (a.get("supported_languages") or [])}
            for a in agents]


def web_last():
    return list(_last)

