# GigaEdge-LLM (ai-sage/GigaEdge-LLM, MIT): маленькая локальная модель Сбера для управления умным домом.
# Модуль повторяет формат, на котором модель обучена (giga-edge-sdk, модули smart_home_ha, function_calling,
# assistant_core), но берёт дом из REST API Home Assistant, а не через MCP:
#
#   сцена дома   <d_light>0 Люстра [Гостиная]<p_rw_light_brightness><p_rw_on_off><p_ro_online>
#   промпт       system<|role_sep|>\n...<|message_sep|>\n\nuser<|role_sep|>\n<сцена><sep>запрос<|message_sep|>\n\n
#                assistant<|role_sep|>\n
#   ответ        <start_function_call><f_set_device_parameter><d_light>0<arg_sep><p_rw_on_off><arg_sep>true
#   результат    function results<|role_sep|>\n{"status": "success"}<|message_sep|>\n\n
#
# Модель крутится в llama-server (llama.cpp с патчами SDK) — см. scripts/rk3528/get_gigaedge.sh.
# Здесь нет ничего от ядра Русланы: модуль можно проверять отдельно (scripts/gigaedge_bench.py).

import fnmatch
import json
import logging
import math
import queue
import re
import threading
import time

import requests

logger = logging.getLogger(__name__)

ROLE_SEP = "<|role_sep|>\n"
MSG_SEP = "<|message_sep|>\n\n"
SCENE_SEP = "<sep>"
CALL = "<start_function_call>"
ARG_SEP = "<arg_sep>"
STOPS = ["<|message_sep|>", "</s>"]
AWAIT = "<await_user>"            # модель задала вопрос и ждёт ответа

PERSONAS = {
    "male/informal": "Ты — мужской персонаж. Обращайся к пользователю на «ты».",
    "male/formal": "Ты — мужской персонаж. Обращайся к пользователю на «вы».",
    "female/informal": "Ты — женский персонаж. Обращайся к пользователю на «ты».",
    "female/formal": "Ты — женский персонаж. Обращайся к пользователю на «вы».",
}
ROOM_LINE = "Ты стоишь в «{room}»."

# функции модели: имя -> аргументы (формат: device / parameter / value)
FUNCTIONS = {
    "set_device_parameter": [("device_id", "device"), ("parameter_name", "parameter"), ("value", "value")],
    "get_device_parameter": [("device_id", "device"), ("parameter_name", "parameter")],
    "relative_change": [("device_id", "device"), ("parameter_name", "parameter"), ("value", "string")],
    "copy_device_parameter": [("source_device_id", "device"), ("device_id", "device"),
                              ("parameter_name", "parameter")],
}

FAILED_REPLIES = {
    "UNKNOWN_PARAMETER": "Это устройство так не умеет.",
    "UNKNOWN_FUNCTION": "Этого я пока не умею.",
    "PARAMETER_READ_ONLY": "Это можно только узнать, но не изменить.",
    "BAD_VALUE": "Не могу поставить такое значение.",
    "PERCENTAGE_NOT_ALLOWED": "Это задаётся не в процентах.",
    "RELATIVE_NOT_ALLOWED": "Это можно задать только точным значением.",
    "DEVICE_UNREACHABLE": "Устройство сейчас недоступно.",
}
FAILED_REPLY = "Не получилось это сделать."

FAN_SPEEDS = ["quiet", "low", "medium", "high", "turbo"]
PERCENT_PARAMS = {"light_brightness", "open_percentage", "volume_int", "hvac_humidity_set", "light_colour_temp"}
COLOUR_MODES = {"hs", "xy", "rgb", "rgbw", "rgbww"}
BINARY_SENSORS = {"door": ("sensor_door", "doorcontact_state"), "garage_door": ("sensor_door", "doorcontact_state"),
                  "motion": ("sensor_pir", "pir"), "occupancy": ("sensor_pir", "pir"),
                  "smoke": ("sensor_smoke", "smoke_state"), "gas": ("sensor_gas", "gas_leak_state"),
                  "moisture": ("sensor_water_leak", "water_leak_state")}
DOMAINS = ["light", "switch", "input_boolean", "vacuum", "climate", "fan", "humidifier", "sensor", "binary_sensor",
           "cover", "valve", "media_player", "scene", "script"]
# слова цвета, как их говорит модель (SDK: SpokenColour)
SPOKEN_COLOURS = [("белый", (255, 255, 255)), ("красный", (255, 0, 0)), ("малиновый", (220, 20, 60)),
                  ("розовый", (255, 105, 180)), ("оранжевый", (255, 165, 0)), ("жёлтый", (255, 255, 0)),
                  ("салатовый", (130, 255, 0)), ("зелёный", (0, 175, 80)), ("бирюзовый", (0, 206, 209)),
                  ("голубой", (66, 170, 255)), ("синий", (0, 0, 255)), ("фиолетовый", (138, 43, 226)),
                  ("сиреневый", (196, 131, 230))]


class CallError(Exception):
    """Ошибка вызова в кодах модели (UNKNOWN_PARAMETER, BAD_VALUE...)."""


# ---------------------------------------------------------------- цвет
def _oklab(rgb):
    def lin(c):
        v = c / 255.0
        return v / 12.92 if v <= 0.04045 else ((v + 0.055) / 1.055) ** 2.4
    r, g, b = (lin(c) for c in rgb)
    l_ = (0.4122214708 * r + 0.5363325363 * g + 0.0514459929 * b) ** (1 / 3)
    m_ = (0.2119034982 * r + 0.6806995451 * g + 0.1073969566 * b) ** (1 / 3)
    s_ = (0.0883024619 * r + 0.2817188376 * g + 0.6299787005 * b) ** (1 / 3)
    return (0.2104542553 * l_ + 0.7936177850 * m_ - 0.0040720468 * s_,
            1.9779984951 * l_ - 2.4285922050 * m_ + 0.4505937099 * s_,
            0.0259040371 * l_ + 0.7827717662 * m_ - 0.8086757660 * s_)


def spoken_colour(rgb) -> str:
    lab = _oklab(rgb)
    return min(SPOKEN_COLOURS, key=lambda w: sum((a - b) ** 2 for a, b in zip(lab, _oklab(w[1]))))[0]


def parse_rgb(value) -> list:
    m = re.fullmatch(r"\s*(\d{1,3});(\d{1,3});(\d{1,3})\s*", str(value))
    if not m or any(int(x) > 255 for x in m.groups()):
        raise CallError("BAD_VALUE")
    return [int(x) for x in m.groups()]


# ---------------------------------------------------------------- значения
def _number(v):
    try:
        x = float(v)
        return x if math.isfinite(x) else None
    except (TypeError, ValueError):
        return None


def _numeric(value, allow_percent) -> float:
    if isinstance(value, bool):
        raise CallError("BAD_VALUE")
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    if text.startswith("<") and text.endswith(">"):
        text = text[1:-1]
    if text.endswith("%"):
        if not allow_percent:
            raise CallError("PERCENTAGE_NOT_ALLOWED")
        text = text[:-1]
    x = _number(text)
    if x is None:
        raise CallError("BAD_VALUE")
    return x


def _percent(value) -> float:
    x = _numeric(value, True)
    if not 0 <= x <= 100:
        raise CallError("BAD_VALUE")
    return x


def _boolean(value) -> bool:
    if isinstance(value, bool):
        return value
    s = str(value).strip().strip("<>")
    if s in ("true", "false"):
        return s == "true"
    raise CallError("BAD_VALUE")


def _scalar(text: str):
    """Значение аргумента как в SDK: true/false/число — как есть, остальное — строка."""
    if text in ("true", "false"):
        return text == "true"
    if re.fullmatch(r"-?\d+(\.\d+)?", text):
        return float(text) if "." in text else int(text)
    return text


def json_value(v) -> str:
    if isinstance(v, float):
        v = int(v) if v.is_integer() else round(v, 2)
    return json.dumps(v, ensure_ascii=False)


def result_text(value=None, error=None, has_value=False) -> str:
    if error:
        return '{"status": "fail", "error": ' + json.dumps(error) + "}"
    if has_value:
        return '{"status": "success", "value": ' + json_value(value) + "}"
    return '{"status": "success"}'


# ---------------------------------------------------------------- дом
class Device:
    __slots__ = ("entity_id", "domain", "name", "area", "category", "features", "alias", "kind")

    def __init__(self, entity_id, domain, name, area, category):
        self.entity_id, self.domain, self.name, self.area, self.category = entity_id, domain, name, area, category
        self.features = {}      # параметр -> (можно писать, можно читать)
        self.alias = ""
        self.kind = ""          # имя по типу — для устройств, названных как комната («Детская» [Детская])

    @property
    def scenario(self):
        return self.domain in ("scene", "script")


def device_from_state(st: dict, area: str):
    """Устройство в категориях модели из состояния HA (/api/states). None — модель такое не знает."""
    eid = st["entity_id"]
    domain = eid.split(".")[0]
    attrs = st.get("attributes") or {}
    name = (attrs.get("friendly_name") or eid).strip()
    dc = attrs.get("device_class") or ""
    f = {}
    if domain == "light":
        cat = "light"
        f["on_off"] = (True, True)
        modes = set(attrs.get("supported_color_modes") or [])
        if (modes - {"onoff"}) or (not modes and "brightness" in attrs):
            f["light_brightness"] = (True, True)
        if modes & COLOUR_MODES:
            f["light_colour"] = (True, True)
        if "color_temp" in modes:
            f["light_colour_temp"] = (True, True)
    elif domain in ("switch", "input_boolean"):
        cat = "socket"
        f["on_off"] = (True, True)
    elif domain == "vacuum":
        cat = "vacuum_cleaner"
        f["on_off"] = (True, True)
        f["vacuum_cleaner_status"] = (True, True)
    elif domain == "climate":
        cat = "hvac_heater"
        f["on_off"] = (True, True)
        f["hvac_temp_set"] = (True, True)
        f["temperature"] = (False, True)
        if "humidity" in attrs:
            f["hvac_humidity_set"] = (False, True)
    elif domain == "fan":
        cat = "hvac_fan"
        f["on_off"] = (True, True)
        if "percentage" in attrs:
            f["hvac_air_flow_power"] = (True, True)
    elif domain == "humidifier":
        cat = "hvac_humidifier"
        f["on_off"] = (True, True)
        f["hvac_humidity_set"] = (True, True)
    elif domain == "binary_sensor":
        if dc not in BINARY_SENSORS:
            return None
        cat, param = BINARY_SENSORS[dc]
        f[param] = (False, True)
    elif domain in ("cover", "valve"):
        if domain == "valve":
            cat = "valve"
        elif dc in ("blind", "shade", "shutter", "awning"):
            cat = "window_blind"
        elif dc in ("gate", "garage", "door"):
            cat = "gate"
        else:
            cat = "curtain"
        if "current_position" in attrs:
            f["open_percentage"] = (True, True)
        f["open_set"] = (True, True)
    elif domain == "media_player":
        if dc != "tv":
            return None
        cat = "tv"
        f["on_off"] = (True, True)
        f["volume_int"] = (True, True)
        f["mute"] = (True, True)
    elif domain in ("scene", "script"):
        cat = "socket"
        f["on_off"] = (True, False)        # только включить
    elif domain == "sensor":
        if dc not in ("temperature", "humidity"):
            return None
        cat = "sensor_temp"
        f[dc] = (False, True)
    else:
        return None
    if domain != "script":
        f["online"] = (False, True)
    d = Device(eid, domain, name, area or "", cat)
    d.features = f
    d.kind = _kind_name(eid, domain, dc, attrs)
    return d


def _kind_name(eid, domain, dc, attrs) -> str:
    if domain == "climate":
        modes = set(attrs.get("hvac_modes") or [])
        if "cool" in modes or "heat_cool" in modes:
            return "Кондиционер"
        if re.search(r"radiat|termogol|trv|batare|radiator", eid):
            return "Радиатор"
        if re.search(r"pol|floor", eid):
            return "Тёплый пол"
        return "Отопление"
    if domain == "sensor":
        return "Влажность" if dc == "humidity" else "Температура"
    return {"light": "Свет", "switch": "Выключатель", "input_boolean": "Выключатель", "fan": "Вентилятор",
            "humidifier": "Увлажнитель", "vacuum": "Пылесос", "media_player": "Телевизор",
            "cover": "Шторы", "valve": "Кран"}.get(domain, "")


def read_value(d: Device, st: dict, param: str):
    """Значение параметра из свежего состояния HA. Возвращает значение или бросает CallError."""
    state = st.get("state")
    attrs = st.get("attributes") or {}
    if param == "online":
        return state != "unavailable"
    if state in ("unavailable", "unknown", None):
        raise CallError("DEVICE_UNREACHABLE")
    if param == "on_off":
        if d.domain == "climate":
            return state != "off"
        if d.domain == "vacuum":
            return state == "cleaning"
        if d.domain == "media_player":
            return state not in ("off", "standby")
        if state in ("on", "off"):
            return state == "on"
        raise CallError("UNKNOWN_PARAMETER")
    if param == "light_brightness":
        if state == "off":
            return 0
        b = _number(attrs.get("brightness"))
        if b is None:
            raise CallError("UNKNOWN_PARAMETER")
        return max(1, round(b * 100 / 255)) if b > 0 else 0
    if param == "light_colour":
        rgb = attrs.get("rgb_color")
        if not rgb or len(rgb) != 3:
            raise CallError("UNKNOWN_PARAMETER")
        return spoken_colour([int(c) for c in rgb])
    if param == "light_colour_temp":
        k = _number(attrs.get("color_temp_kelvin"))
        if k is None:
            raise CallError("UNKNOWN_PARAMETER")
        return int(min(100, max(0, round((k - 2700) * 100 / 3800))))
    if param == "vacuum_cleaner_status":
        m = {"cleaning": "cleaning", "docked": "docked", "paused": "pause", "returning": "returning_to_dock"}
        if state not in m:
            raise CallError("UNKNOWN_PARAMETER")
        return m[state]
    if param == "hvac_temp_set":
        v = _number(attrs.get("temperature"))
    elif param == "temperature":
        v = _number(attrs.get("current_temperature")) if d.domain == "climate" else _number(state)
    elif param == "hvac_humidity_set":
        v = _number(attrs.get("humidity"))
    elif param == "humidity":
        v = _number(state)
    elif param == "hvac_air_flow_power":
        p = _number(attrs.get("percentage"))
        if not p or p <= 0:
            raise CallError("UNKNOWN_PARAMETER")
        for i in range(len(FAN_SPEEDS)):
            if p <= (i + 1) * 100 // len(FAN_SPEEDS):
                return FAN_SPEEDS[i]
        return FAN_SPEEDS[-1]
    elif param == "open_percentage":
        v = _number(attrs.get("current_position"))
    elif param == "open_set":
        if state in ("open", "closed"):
            return "open" if state == "open" else "close"
        raise CallError("UNKNOWN_PARAMETER")
    elif param == "volume_int":
        v = _number(attrs.get("volume_level"))
        v = round(v * 100) if v is not None else None
    elif param in ("doorcontact_state", "pir", "smoke_state", "gas_leak_state", "water_leak_state"):
        return state == "on"
    else:
        raise CallError("UNKNOWN_PARAMETER")
    if v is None:
        raise CallError("UNKNOWN_PARAMETER")
    return v


def write_service(d: Device, param: str, value):
    """(домен, сервис, данные) для записи значения. Значение проверяется как в SDK."""
    eid = {"entity_id": d.entity_id}
    if param == "on_off":
        on = _boolean(value)
        if d.domain == "vacuum":
            return "vacuum", "start" if on else "return_to_base", eid
        if d.domain == "scene":
            return ("scene", "turn_on", eid) if on else None     # сцену нечего выключать
        if d.domain == "script":
            return "script", "turn_on" if on else "turn_off", eid
        return "homeassistant", "turn_on" if on else "turn_off", eid
    if param == "vacuum_cleaner_status":
        s = str(value).strip("<>")
        if s == "cleaning":
            return "vacuum", "start", eid
        if s in ("docked", "returning_to_dock"):
            return "vacuum", "return_to_base", eid
        if s == "pause":
            return "vacuum", "pause", eid
        raise CallError("BAD_VALUE")
    if param == "light_brightness":
        p = round(_percent(value))
        return ("light", "turn_off", eid) if p == 0 else ("light", "turn_on", dict(eid, brightness_pct=p))
    if param == "light_colour":
        return "light", "turn_on", dict(eid, rgb_color=parse_rgb(value))
    if param == "light_colour_temp":
        return "light", "turn_on", dict(eid, color_temp_kelvin=round(2700 + _percent(value) * 38))
    if param == "hvac_temp_set":
        return "climate", "set_temperature", dict(eid, temperature=_numeric(value, False))
    if param == "hvac_humidity_set":
        return "humidifier", "set_humidity", dict(eid, humidity=round(_percent(value)))
    if param == "hvac_air_flow_power":
        s = str(value).strip("<>")
        if s not in FAN_SPEEDS:
            raise CallError("BAD_VALUE")
        return "fan", "set_percentage", dict(eid, percentage=FAN_SPEEDS.index(s) * 100 // len(FAN_SPEEDS) + 1)
    if param == "open_percentage":
        p = round(_percent(value))
        if d.domain == "valve":
            return "valve", "set_valve_position", dict(eid, position=p)
        return "cover", "set_cover_position", dict(eid, position=p)
    if param == "open_set":
        s = str(value).strip("<>")
        dom = d.domain
        names = {"open": f"open_{dom}", "close": f"close_{dom}", "stop": f"stop_{dom}"}
        if s not in names:
            raise CallError("BAD_VALUE")
        return dom, names[s], eid
    if param == "volume_int":
        return "media_player", "volume_set", dict(eid, volume_level=round(_percent(value)) / 100)
    if param == "mute":
        return "media_player", "volume_mute", dict(eid, is_volume_muted=_boolean(value))
    raise CallError("UNKNOWN_PARAMETER")


class House:
    """Каталог устройств: псевдонимы light_0... постоянны, пока работает процесс."""

    def __init__(self):
        self.devices = {}             # псевдоним -> Device
        self.issues = []
        self.text = ""
        self.time = 0.0
        self.source = ""
        self._aliases = {}            # (домен, имя, зона, категория) -> псевдоним
        self._next = {}

    def build(self, states: list, areas: dict, exclude=(), scenario_prefix="Сценарий", with_area_only=False,
              max_chars=18000, rename=None, short=None):
        """rename — {entity_id: имя} или список строк «entity_id=Имя» из настроек."""
        if isinstance(rename, (list, tuple)):
            rename = dict(x.split("=", 1) for x in rename if isinstance(x, str) and "=" in x)
        rename = {k.strip(): v.strip() for k, v in (rename or {}).items() if k.strip() and v.strip()}
        devices, issues = [], []
        for st in states:
            eid = st.get("entity_id", "")
            if eid.split(".")[0] not in DOMAINS or any(fnmatch.fnmatch(eid, p) for p in exclude):
                continue
            area = areas.get(eid, "")
            if with_area_only and not area:
                continue
            d = device_from_state(st, area)
            if d is not None:
                if eid in rename:
                    m = re.fullmatch(r"(.*?)\s*\[([^\[\]]+)\]\s*", rename[eid])
                    if m:                      # «Свет [Туалет]» — своя зона только для модели
                        d.name, d.area = (m.group(1).strip() or d.kind or d.name), m.group(2).strip()
                    else:
                        d.name = rename[eid]
                    d.kind = "fixed"
                # «Спальня Люстра» [Спальня] -> «Люстра» [Спальня]: имя устройства в HA часто начинается с комнаты
                elif d.area and d.name.lower().startswith(d.area.lower() + " ") and len(d.name) > len(d.area) + 1:
                    d.name = d.name[len(d.area) + 1:].strip()
                # «Детская» [Детская] — имя ничего не говорит: «Кондиционер» [Детская]
                elif d.area and d.name.lower() == d.area.lower() and d.kind:
                    d.name = d.kind
                devices.append(d)
        # имя без технического имени устройства («Реле туалета Люстра» -> «Люстра»), если оно однозначно в зоне
        if short:
            cand = {}
            for d in devices:
                own = (short.get(d.entity_id) or "").strip()
                if d.kind != "fixed" and own and own.lower() != d.name.lower() and d.area \
                        and d.name.lower().endswith(own.lower()):
                    if own.lower() == d.area.lower():
                        own = d.kind                      # «Реле туалета Кабинет» [Кабинет] -> «Свет»
                    if own:
                        cand[d.entity_id] = own
            names = {}
            for d in devices:
                k = (d.domain, cand.get(d.entity_id, d.name).lower(), d.area.lower())
                names[k] = names.get(k, 0) + 1
            for d in devices:
                own = cand.get(d.entity_id)
                if own and names[(d.domain, own.lower(), d.area.lower())] == 1:
                    d.name = own
        # как в SDK: имя и зона должны однозначно выбирать устройство своего домена
        key = lambda d: (d.domain, d.name.lower(), d.area.lower())          # noqa: E731
        counts = {}
        for d in devices:
            counts[key(d)] = counts.get(key(d), 0) + 1
        result = {}
        for d in devices:
            if counts[key(d)] > 1:
                issues.append(f"одинаковые имена: {d.entity_id} «{d.name}» [{d.area}]")
                continue
            ident = (d.domain, d.name, d.area, d.category, d.entity_id)
            alias = self._aliases.get(ident)
            if alias is None:
                n = self._next.get(d.category, 0)
                self._next[d.category] = n + 1
                alias = self._aliases[ident] = f"{d.category}_{n}"
            d.alias = alias
            result[alias] = d
        self.devices, self.issues = result, issues
        self.text = render_scene(result, scenario_prefix)
        if len(self.text) > max_chars:
            self.issues.append(f"описание дома длиннее {max_chars} знаков — модель его не примет")
        self.time = time.time()
        return self


def _label(text: str) -> str:
    return "".join(" " if (ord(c) < 32 or c in "<>[]") else c for c in text)


def render_scene(devices: dict, scenario_prefix="") -> str:
    def order(item):
        alias, d = item
        return d.category, alias[len(d.category) + 1:]          # индекс сравнивается как строка, как в SDK
    lines = []
    for alias, d in sorted(devices.items(), key=order):
        name = f"{scenario_prefix} {d.name}" if d.scenario and scenario_prefix else d.name
        line = f"<d_{d.category}>{alias[len(d.category) + 1:]} {_label(name)}"
        if d.area:
            line += f" [{_label(d.area)}]"
        for p in sorted(d.features):
            writable = d.features[p][0]
            line += f"<{'p_rw_' if writable else 'p_ro_'}{p}>"
        lines.append(line)
    return "\n".join(lines)


# ---------------------------------------------------------------- разбор ответа модели
def _take_tag(text, pos, prefixes, indexed):
    for prefix in prefixes:
        opening = "<" + prefix
        if not text.startswith(opening, pos):
            continue
        end = pos + len(opening)
        while end < len(text) and (text[end].isalnum() or text[end] == "_"):
            end += 1
        if end == pos + len(opening):
            continue
        name = text[pos + len(opening):end]
        canonical = "<" + prefixes[0] + name + ">"
        if end < len(text) and text[end] == ">":
            end += 1
        if indexed:
            digits = end
            while end < len(text) and text[end].isdigit():
                end += 1
            if end == digits:
                continue
            name += "_" + text[digits:end]
            canonical += text[digits:end]
        return name, canonical, end
    return None


def parse_calls(text: str) -> list:
    """[(имя функции, {аргументы}, канонический текст вызова)] из ответа модели."""
    for m in STOPS:
        if m in text:
            text = text[:text.index(m)]
    body = text.strip()
    calls = []
    pieces = [p for p in body.split(CALL)]
    for i, piece in enumerate(pieces):
        piece = piece.strip()
        if not piece or (i == 0 and not piece.startswith("<f_")):
            continue
        close = piece.find(">")
        token = piece[:close + 1]
        fname = token[3:-1] if token.startswith("<f_") else token[10:-1] if token.startswith("<function_") else ""
        if fname not in FUNCTIONS:
            continue
        rest = piece[close + 1:]
        pos, args, slots, ok = 0, {}, [], True
        spec = FUNCTIONS[fname]
        for k, (arg, fmt) in enumerate(spec):
            while pos < len(rest) and rest[pos].isspace():
                pos += 1
            sep = k > 0 and rest.startswith(ARG_SEP, pos)
            if sep:
                pos += len(ARG_SEP)
            tag = None
            if fmt == "device":
                tag = _take_tag(rest, pos, ["d_"], True)
            elif fmt == "parameter":
                tag = _take_tag(rest, pos, ["p_rw_", "p_ro_"], False)
            if tag:
                args[arg], canon, pos = tag
                slots.append(canon)
                continue
            if fmt in ("device", "parameter") or (pos >= len(rest) and not sep):
                ok = False
                break
            last = k + 1 == len(spec)
            end = len(rest) if last else rest.find(ARG_SEP, pos)
            if end < 0:
                ok = False
                break
            raw = rest[pos:end].strip()
            if raw.startswith("<") and raw.endswith(">"):
                raw = raw[1:-1]
            args[arg] = raw if fmt == "string" else _scalar(raw)
            slots.append(raw)
            pos = end
        if not ok or rest[pos:].strip():
            continue
        calls.append((fname, args, CALL + f"<f_{fname}>" + ARG_SEP.join(slots)))
    return calls


def clean_reply(text: str) -> str:
    for m in STOPS:
        text = text.replace(m, "")
    if CALL in text:
        text = text[:text.index(CALL)]
    return re.sub(r"<[^<>]*>", "", text).strip()


# ---------------------------------------------------------------- промпт
def render_prompt(system: str, scene: str, turns: list, query: str, steps: list) -> str:
    """turns — прошлые реплики [(запрос, [(вызов, результат)], ответ)], steps — вызовы текущего хода."""
    out = "system" + ROLE_SEP + system + MSG_SEP
    first = True
    for q, st, answer in list(turns) + [(query, steps, None)]:
        out += "user" + ROLE_SEP + (scene + SCENE_SEP if first else "") + _user_text(q) + MSG_SEP
        first = False
        for call, result in st:
            out += "assistant" + ROLE_SEP + call + MSG_SEP + "function results" + ROLE_SEP + result + MSG_SEP
        if answer is not None:
            out += "assistant" + ROLE_SEP + answer + MSG_SEP
    return out + "assistant" + ROLE_SEP


def render_prefix(system: str, scene: str) -> str:
    """Начало промпта до запроса: его можно посчитать заранее (кэш llama-server)."""
    return "system" + ROLE_SEP + system + MSG_SEP + "user" + ROLE_SEP + scene + SCENE_SEP


def _user_text(text: str) -> str:
    # служебные токены из распознанной речи не берём
    return re.sub(r"[<>]", " ", text).strip()


def system_prompt(persona: str, room: str) -> str:
    lines = [PERSONAS.get(persona, "")] if PERSONAS.get(persona) else []
    if room:
        lines.append(ROOM_LINE.format(room=room))
    return "\n".join(lines)


# ---------------------------------------------------------------- Home Assistant (REST)
class HaRest:
    def __init__(self, url: str, token: str):
        self.url = (url or "").rstrip("/") + "/api/"
        self.token = token or ""

    def _req(self, method, path, data=None, timeout=8):
        r = requests.request(method, self.url + path, json=data, timeout=timeout,
                             headers={"Authorization": "Bearer " + self.token})
        r.raise_for_status()
        return r.json() if "json" in r.headers.get("content-type", "") else r.text

    def states(self):
        return self._req("GET", "states", timeout=15)

    def areas(self) -> dict:
        """entity_id -> зона через шаблон (если websocket недоступен); скрытые сущности не попадают."""
        tpl = ("{% set ns = namespace(r=[]) %}{% for s in states %}"
               "{% if not is_hidden_entity(s.entity_id) %}"
               "{% set ns.r = ns.r + [[s.entity_id, area_name(s.entity_id) or '']] %}"
               "{% endif %}{% endfor %}{{ ns.r | tojson }}")
        raw = self._req("POST", "template", {"template": tpl}, timeout=20)
        rows = json.loads(raw) if isinstance(raw, str) else raw
        return {eid: area or "" for eid, area in rows}

    def registry(self) -> dict:
        """Реестр HA через websocket: entity_id -> {area, hidden, disabled, category, expose}.
        expose — доступна ли сущность Assist (None, если HA этого не хранит)."""
        from websockets.sync.client import connect
        base = self.url[:-len("api/")]
        ws_url = ("wss://" if base.startswith("https://") else "ws://") + base.split("://", 1)[1] + "api/websocket"
        if base.startswith("http://supervisor/"):
            ws_url = "ws://supervisor/core/websocket"
        with connect(ws_url, open_timeout=10, close_timeout=2, max_size=64 * 1024 * 1024) as ws:
            json.loads(ws.recv(timeout=10))
            ws.send(json.dumps({"type": "auth", "access_token": self.token}))
            if json.loads(ws.recv(timeout=10)).get("type") != "auth_ok":
                raise RuntimeError("websocket: токен не принят")
            out = {}
            for i, cmd in enumerate(("config/area_registry/list", "config/device_registry/list",
                                     "config/entity_registry/list"), 1):
                ws.send(json.dumps({"id": i, "type": cmd}))
                while True:
                    msg = json.loads(ws.recv(timeout=30))
                    if msg.get("id") == i:
                        break
                if not msg.get("success"):
                    raise RuntimeError(f"{cmd}: {msg.get('error')}")
                out[cmd] = msg["result"]
        area_names = {a["area_id"]: a.get("name") or "" for a in out["config/area_registry/list"]}
        dev_area = {d["id"]: d.get("area_id") for d in out["config/device_registry/list"]}
        dev_name = {d["id"]: (d.get("name_by_user") or d.get("name") or "").strip()
                    for d in out["config/device_registry/list"]}
        reg = {}
        for e in out["config/entity_registry/list"]:
            area_id = e.get("area_id") or dev_area.get(e.get("device_id"))
            conv = ((e.get("options") or {}).get("conversation") or {})
            reg[e["entity_id"]] = {"area": area_names.get(area_id, ""), "hidden": bool(e.get("hidden_by")),
                                   "disabled": bool(e.get("disabled_by")), "category": e.get("entity_category"),
                                   "expose": conv.get("should_expose"),
                                   # «Реле туалета Люстра» = устройство «Реле туалета» + сущность «Люстра»
                                   "own": (e.get("name") or e.get("original_name") or "")
                                   if e.get("has_entity_name") else "",
                                   "device_name": dev_name.get(e.get("device_id"), "")}
        return reg

    def state(self, entity_id):
        return self._req("GET", f"states/{entity_id}", timeout=5)

    def call(self, domain, service, data):
        logger.info(f"GigaEdge -> HA {domain}.{service} {data}")
        return self._req("POST", f"services/{domain}/{service}", data, timeout=10)

    def load_house(self, house, assist_only=True, **kw):
        """Дом для модели. Как в SDK, по умолчанию — только сущности, открытые для Assist
        («Настройки» -> «Голосовые помощники» -> «Доступ»); служебные, скрытые и отключённые — никогда."""
        states = self.states()
        try:
            reg = self.registry()
            house.source = "реестр Home Assistant"
        except Exception as e:
            logger.warning(f"GigaEdge: реестр HA по websocket не получен ({e}), беру зоны из шаблона")
            reg = None
        if reg is None:
            try:
                areas = self.areas()
                states = [s for s in states if s.get("entity_id") in areas]
                house.source = "шаблон Home Assistant (без фильтра служебных)"
            except Exception as e:
                logger.warning(f"GigaEdge: зоны не получены ({e}) — описание дома без комнат")
                areas = {}
                house.source = "без зон: ни реестр, ни шаблон HA не ответили"
            return house.build(states, areas, **kw)
        has_expose = any(r["expose"] is not None for r in reg.values())
        keep, areas, closed = [], {}, []
        for st in states:
            eid = st.get("entity_id", "")
            r = reg.get(eid)
            if r is not None:
                if r["hidden"] or r["disabled"] or r["category"]:
                    continue
                if assist_only and has_expose and not r["expose"]:
                    if eid.split(".")[0] in ("light", "switch", "cover", "climate", "fan", "humidifier",
                                             "vacuum", "valve", "scene", "script", "input_boolean"):
                        name = (st.get("attributes") or {}).get("friendly_name") or eid
                        closed.append(f"не открыта для Assist: {eid} «{name}»" + (f" [{r['area']}]" if r["area"] else ""))
                    continue
                areas[st["entity_id"]] = r["area"]
            elif assist_only and has_expose:
                continue              # без реестра Assist её тоже не видит
            keep.append(st)
        if assist_only and has_expose:
            house.source += ", только доступные Assist"
        house.closed = closed
        short = {eid: r["own"] for eid, r in reg.items() if r.get("own")}
        # имя задано целиком («Реле туалета Туалет»), но начинается с имени устройства «Реле туалета»
        for st in keep:
            r = reg.get(st["entity_id"]) or {}
            dn = (r.get("device_name") or "").strip()
            full = ((st.get("attributes") or {}).get("friendly_name") or "").strip()
            if dn and full.lower().startswith(dn.lower() + " ") and len(full) > len(dn) + 1:
                short[st["entity_id"]] = full[len(dn) + 1:].strip()
        house.build(keep, areas, short=short, **kw)
        house.issues += closed       # управляемые сущности, которых модель не видит из-за фильтра Assist
        return house


# ---------------------------------------------------------------- llama-server
class LlamaClient:
    def __init__(self, url: str, timeout=30):
        self.url = url.rstrip("/")
        self.timeout = timeout
        self._bos = None
        self._session = requests.Session()
        self._session.trust_env = False      # локальный сервер — мимо прокси

    def _post(self, path, body, timeout=None):
        r = self._session.post(self.url + path, json=body, timeout=timeout or self.timeout)
        r.raise_for_status()
        return r.json()

    def health(self) -> bool:
        try:
            r = self._session.get(self.url + "/health", timeout=2)
            return r.status_code == 200
        except requests.RequestException:
            return False

    def bos(self):
        """BOS ставится в начало промпта, как в SDK (там — всегда, если он есть в словаре)."""
        if self._bos is None:
            try:
                props = self._session.get(self.url + "/props", timeout=5).json()
                piece = props.get("bos_token") or ""
                toks = self._post("/tokenize", {"content": piece, "add_special": False, "parse_special": True},
                                  5).get("tokens", []) if piece else []
                self._bos = toks[0] if len(toks) == 1 else -1
            except Exception as e:
                logger.warning(f"GigaEdge: не узнать BOS ({e})")
                return -1
        return self._bos

    def complete(self, prompt: str, n_predict=1024, warm=False, on_text=None) -> dict:
        """Генерация. on_text(весь текст до сих пор) вызывается по мере выдачи — так вызовы можно выполнять,
        не дожидаясь конца ответа. Нужен llama-server с --special (служебные токены в тексте)."""
        bos = self.bos()
        body = {"prompt": ([bos, prompt] if bos >= 0 else prompt), "n_predict": 0 if warm else n_predict,
                "temperature": 0, "top_k": 1, "top_p": 1.0, "stop": STOPS, "cache_prompt": True,
                "return_tokens": True, "stream": bool(on_text) and not warm}
        if not body["stream"]:
            r = self._post("/completion", body)
            text = r.get("content", "")
            toks = r.get("tokens") or []
            if toks and "<" not in text:
                # сервер запущен без --special: служебные токены не видны в content — раскроем их сами
                try:
                    text = self._post("/detokenize", {"tokens": toks}, 5).get("content", text)
                except Exception:
                    pass
        else:
            text, r = "", {}
            with self._session.post(self.url + "/completion", json=body, stream=True,
                                    timeout=(5, self.timeout)) as resp:
                resp.raise_for_status()
                for line in resp.iter_lines(decode_unicode=False):
                    if not line.startswith(b"data: "):
                        continue
                    chunk = json.loads(line[6:].decode("utf-8"))
                    piece = chunk.get("content", "")
                    if piece:
                        text += piece
                        on_text(text)
                    if chunk.get("stop"):
                        r = chunk
                        break
        t = r.get("timings") or {}
        return {"text": text, "prompt_n": t.get("prompt_n"), "prompt_ms": t.get("prompt_ms"),
                "predicted_n": t.get("predicted_n"), "predicted_ms": t.get("predicted_ms"),
                "cached": r.get("tokens_cached")}


# ---------------------------------------------------------------- короткий ответ без второго раунда модели
_PAST = {"включи": "включил", "выключи": "выключил", "отключи": "отключил", "подключи": "подключил",
         "переключи": "переключил", "зажги": ("зажёг", "зажгла"), "погаси": "погасил", "открой": "открыл",
         "закрой": "закрыл", "приоткрой": "приоткрыл", "прикрой": "прикрыл", "сделай": "сделал",
         "поставь": "поставил", "установи": "установил", "выстави": "выставил", "убавь": "убавил",
         "прибавь": "прибавил", "увеличь": "увеличил", "уменьши": "уменьшил", "повысь": "повысил",
         "понизь": "понизил", "подними": ("поднял", "подняла"), "опусти": "опустил", "запусти": "запустил",
         "останови": "остановил", "верни": "вернул", "задай": "задал", "измени": "изменил", "смени": "сменил"}


_VERB_PARAMS = {
    "on_off": {"включи", "выключи", "отключи", "подключи", "переключи", "зажги", "погаси", "запусти", "останови"},
    "open": {"открой", "закрой", "приоткрой", "прикрой", "подними", "опусти"},
}
_PARAM_FAMILY = {"on_off": "on_off", "vacuum_cleaner_status": "on_off", "light_brightness": "on_off",
                 "open_set": "open", "open_percentage": "open"}


_INFINITIVE = {"включи": "включить", "выключи": "выключить", "отключи": "отключить", "подключи": "подключить",
               "переключи": "переключить", "зажги": "зажечь", "погаси": "погасить", "запусти": "запустить",
               "останови": "остановить", "открой": "открыть", "закрой": "закрыть", "приоткрой": "приоткрыть",
               "прикрой": "прикрыть", "подними": "поднять", "опусти": "опустить"}


def partial_reply(query: str, batch: list, persona: str) -> str:
    """«выключи свет на кухне и закрой жалюзи на кухне», а жалюзи модель не тронула (их там нет) —
    «Выключила свет на кухне. Закрыть жалюзи на кухне не получилось: подходящих устройств нет.»
    Пустая строка, если фразу не разобрать по частям."""
    done = {_PARAM_FAMILY.get(e["args"].get("parameter_name"), "other") for e in batch}
    ok, missed = [], []
    for part in re.split(r"\s*,\s*|\s+и\s+(?=\w+(?:те)?\b)", query.strip().rstrip(".!?")):
        words = part.split()
        verb = next((w.lower() for w in words if w.lower() in _INFINITIVE or
                     (w.lower().endswith("те") and w.lower()[:-2] in _INFINITIVE)), None)
        if verb is None:
            if ok or missed:
                (missed if missed and not ok else ok).append(part)
            else:
                ok.append(part)
            continue
        base = verb[:-2] if verb not in _INFINITIVE else verb
        family = next((f for f, vs in _VERB_PARAMS.items() if base in vs), "other")
        if family in done:
            ok.append(part)
        else:
            missed.append(part.replace(next(w for w in words if w.lower() == verb), _INFINITIVE[base], 1))
    if not ok or not missed:
        return ""
    head = quick_reply(" и ".join(ok), persona)
    tail = " и ".join(missed)
    return f"{head} {tail[:1].upper()}{tail[1:]} не получилось: подходящих устройств нет."


def quick_covers(query: str, batch: list) -> bool:
    """Каждому глаголу фразы («выключи», «закрой») соответствует хотя бы один вызов того же рода —
    иначе модель сделала не всё, и ответ пусть формулирует она сама."""
    words = {w.lower().rstrip(",.!?") for w in query.split()}
    words |= {w[:-2] for w in words if w.endswith("те")}
    done = {_PARAM_FAMILY.get(e["args"].get("parameter_name"), "other") for e in batch}
    for family, verbs in _VERB_PARAMS.items():
        if words & verbs and family not in done:
            return False
    return True


def fail_reply(code: str, batch: list) -> str:
    """Ответ, когда все вызовы отклонены одной ошибкой: без второго раунда модели."""
    many = len({e["args"].get("device_id") for e in batch}) > 1
    param = batch[0]["args"].get("parameter_name")
    if code == "RELATIVE_NOT_ALLOWED" and param == "on_off":       # «ярче» у света без яркости
        return "Этот свет можно только включить или выключить."
    if code == "UNKNOWN_PARAMETER":
        what = {"light_brightness": "яркость", "light_colour": "цвет", "light_colour_temp": "оттенок света",
                "open_percentage": "положение", "hvac_air_flow_power": "скорость"}.get(param, "это")
        return f"{'У этих устройств' if many else 'У этого устройства'} нельзя менять {what}."
    if code == "DEVICE_UNREACHABLE" and many:
        return "Устройства сейчас недоступны."
    return FAILED_REPLIES.get(code, FAILED_REPLY)


def quick_reply(query: str, persona: str) -> str:
    """«выключи свет на кухне и закрой жалюзи» -> «Выключила свет на кухне и закрыла жалюзи.»"""
    female = persona.startswith("female")
    formal = persona.endswith("/formal")
    words = re.sub(r"[.!?]+$", "", query.strip()).split()
    changed = False
    for i, w in enumerate(words):
        low = w.lower()
        if low.endswith("те") and formal and low[:-2] in _PAST:     # «включите»
            low = low[:-2]
        past = _PAST.get(low)
        if past is None:
            continue
        if isinstance(past, tuple):
            past = past[1] if female else past[0]
        elif female:
            past += "а"
        words[i] = past
        changed = True
    if not changed or not words:
        return "Готово."
    text = " ".join(words)
    if words[0].lower() in ("пожалуйста", "ну", "а", "давай"):
        text = " ".join(words[1:]) if len(words) > 1 else text
    return text[:1].upper() + text[1:] + "."


# ---------------------------------------------------------------- исполнение хода
class Turn:
    def __init__(self, query):
        self.query = query
        self.steps = []          # [(канонический вызов, результат)]
        self.log = []            # для веб-интерфейса: раунды модели и вызовы
        self.reply = ""
        self.error = ""
        self.calls = 0
        self.await_user = False   # модель ждёт ответа (<await_user> или вопрос)
        self.quick = False        # ответ построен из фразы, без второго раунда модели
        self.started = time.time()
        self.llm_ms = 0.0

    @property
    def acted(self):
        return self.calls > 0

    def as_dict(self):
        return {"query": self.query, "reply": self.reply, "error": self.error, "calls": self.calls,
                "await_user": self.await_user, "quick": self.quick,
                "llm_ms": round(self.llm_ms), "total_ms": round((time.time() - self.started) * 1000),
                "log": self.log}


class Executor:
    """Выполняет вызовы модели через HA. ha — объект с методами state(entity_id) и call(domain, service, data)."""

    def __init__(self, house: House, ha, dry_run=False, cancelled=None):
        self.house, self.ha, self.dry_run = house, ha, dry_run
        self.cancelled = cancelled            # () -> True: сказали «стоп» — оставшиеся вызовы не выполнять

    def run(self, name, args) -> str:
        if self.cancelled is not None and self.cancelled():
            return result_text(error="CANCELLED")
        try:
            value = self._run(name, args)
            return result_text(value, has_value=value is not _NO_VALUE) if value is not _NO_VALUE \
                else result_text()
        except CallError as e:
            return result_text(error=str(e))
        except Exception as e:
            logger.warning(f"GigaEdge: вызов {name} {args}: {e}")
            return result_text(error="DEVICE_UNREACHABLE")

    def _device(self, alias):
        d = self.house.devices.get(alias)
        if d is None:
            raise CallError("DEVICE_UNREACHABLE")
        return d

    def _run(self, name, args):
        if name not in FUNCTIONS:
            raise CallError("UNKNOWN_FUNCTION")
        if not isinstance(args.get("device_id"), str) or not isinstance(args.get("parameter_name"), str):
            raise CallError("MISSING_ARGS")
        d = self._device(args["device_id"])
        param = args["parameter_name"]
        if param not in d.features:
            raise CallError("UNKNOWN_PARAMETER")
        writable, readable = d.features[param]
        if name == "get_device_parameter":
            if not readable:
                raise CallError("UNKNOWN_PARAMETER")
            return read_value(d, self.ha.state(d.entity_id), param)
        if not writable:
            raise CallError("PARAMETER_READ_ONLY")
        if name == "set_device_parameter":
            if "value" not in args:
                raise CallError("MISSING_ARGS")
            self._write(d, param, args["value"])
            return _NO_VALUE
        if name == "relative_change":
            return self._relative(d, param, args.get("value"))
        # copy_device_parameter
        src = self._device(args.get("source_device_id"))
        if param not in src.features or not src.features[param][1]:
            raise CallError("UNKNOWN_PARAMETER")
        value = read_value(src, self.ha.state(src.entity_id), param)
        if param == "light_colour":
            rgb = (self.ha.state(src.entity_id).get("attributes") or {}).get("rgb_color")
            value = ";".join(str(int(c)) for c in rgb)
        self._write(d, param, value)
        return _NO_VALUE

    def _relative(self, d, param, delta):
        percent = param in PERCENT_PARAMS
        speed = param == "hvac_air_flow_power"
        if not percent and not speed and param != "hvac_temp_set":
            raise CallError("RELATIVE_NOT_ALLOWED")
        text = delta if isinstance(delta, str) else str(delta)
        text = text.strip().strip("<>")
        if speed and text not in ("+", "-"):
            raise CallError("BAD_VALUE")
        step = ((10.0 if percent else 1.0) * (-1 if text == "-" else 1)) if text in ("+", "-") \
            else _numeric(text, percent)
        if param == "light_colour_temp":
            step = -step                    # «теплее» (+) — меньше процент
        current = read_value(d, self.ha.state(d.entity_id), param)
        if speed:
            i = FAN_SPEEDS.index(current) + int(step)
            self._write(d, param, FAN_SPEEDS[max(0, min(len(FAN_SPEEDS) - 1, i))])
            return _NO_VALUE
        if not isinstance(current, (int, float)) or isinstance(current, bool):
            raise CallError("BAD_VALUE")
        value = current + step
        if percent:
            value = max(0.0, min(100.0, value))
        self._write(d, param, value)
        return _NO_VALUE

    def _write(self, d, param, value):
        svc = write_service(d, param, value)
        if svc is None:
            return
        if self.dry_run:
            logger.info(f"GigaEdge (без выполнения): {svc}")
            return
        self.ha.call(*svc)


_NO_VALUE = object()


# ---------------------------------------------------------------- «свет на кухне» = все лампы кухни
_LIGHT_WORDS = {"свет", "света", "светом", "освещение", "освещения"}
_LIGHT_FUNCS = {"set_device_parameter", "relative_change"}
_LIGHT_PARAMS = {"on_off", "light_brightness", "light_colour", "light_colour_temp"}


def _stems(text: str) -> set:
    try:
        from utils import morph
        cut = morph.stem
    except Exception:                       # модуль используется и без ядра (скрипт замера)
        def cut(w):
            return w[:5]
    return {cut(w) for w in re.findall(r"[а-яёa-z0-9]+", text.lower().replace("ё", "е"))}


def light_siblings(query: str, device: "Device", house: House, room: str = "") -> list:
    """Модель в длинной фразе («включи свет на кухне и включи фонари») часто выбирает одну лампу кухни.
    Если в части фразы со словом «свет» названа зона этой лампы (или зона не названа, а лампа — в комнате
    помощника) и сама лампа не названа, — вернуть остальные лампы этой зоны."""
    if device.category != "light" or not device.area:
        return []
    areas = {d.area for d in house.devices.values() if d.area}
    for part in re.split(r"\s*,\s*|\s+и\s+|\s+а\s+", query.lower()):
        words = set(re.findall(r"[а-яё]+", part.replace("ё", "е")))
        if not words & _LIGHT_WORDS:
            continue
        st = _stems(part)
        if _stems(device.name) - _stems(device.area) & st:
            return []                        # лампа названа по имени («люстру на кухне») — только она
        named = [a for a in areas if _stems(a) and _stems(a) <= st]
        if (named and device.area in named) or (not named and room and device.area == room):
            return [d for d in house.devices.values()
                    if d.category == "light" and d.area == device.area and d is not device]
    return []


class Assistant:
    """Ход диалога: модель -> вызовы -> результаты -> ответ. История — по комнатам, 45 с, 2 хода."""

    def __init__(self, client: LlamaClient, max_rounds=6, max_calls=64, history_sec=45, history_turns=2):
        self.client = client
        self.max_rounds, self.max_calls = max_rounds, max_calls
        self.history_sec, self.history_turns = history_sec, history_turns
        self._history = {}            # комната -> (время, [(запрос, шаги, ответ)])
        self._lock = threading.Lock()

    def forget(self, key=None):
        with self._lock:
            if key is None:
                self._history.clear()
            else:
                self._history.pop(key, None)

    def history(self, key):
        with self._lock:
            t, turns = self._history.get(key, (0, []))
            return list(turns) if time.time() - t < self.history_sec else []

    def warm(self, system, scene):
        try:
            self.client.complete(render_prefix(system, scene), warm=True)
        except Exception as e:
            logger.info(f"GigaEdge: прогрев не удался ({e})")

    def ask(self, query: str, system: str, house: House, executor: Executor, key="local", use_history=True,
            quick=True, persona="female/informal", room="", expand_lights=True) -> Turn:
        """quick — если модель только меняла устройства и всё удалось, ответ строится из фразы сразу,
        без второго раунда модели (он стоит секунды: модель перечитывает все вызовы и результаты)."""
        turn = Turn(query)
        past = self.history(key) if use_history else []
        failed = {}
        for _ in range(self.max_rounds):
            prompt = render_prompt(system, house.text, past, query, turn.steps)
            batch, stop = [], []
            jobs = queue.Queue()

            def submit(call):
                name, args, raw = call
                if stop:
                    return
                if turn.calls >= self.max_calls:
                    stop.append(FAILED_REPLY)
                    return
                if raw in failed:          # модель повторяет вызов, который дом уже отклонил
                    stop.append(FAILED_REPLIES.get(failed[raw], FAILED_REPLY))
                    return
                turn.calls += 1
                entry = {"call": raw, "function": name, "args": args, "result": None,
                         "entity": getattr(house.devices.get(args.get("device_id", "")), "entity_id", None)}
                batch.append(entry)
                jobs.put(entry)
                dev = house.devices.get(args.get("device_id", ""))
                if expand_lights and dev is not None and name in _LIGHT_FUNCS \
                        and args.get("parameter_name") in _LIGHT_PARAMS:
                    taken = {e["args"].get("device_id") for e in batch}
                    for sib in light_siblings(query, dev, house, room):
                        if sib.alias in taken or args["parameter_name"] not in sib.features:
                            continue
                        a2 = dict(args, device_id=sib.alias)
                        idx = sib.alias[len(sib.category) + 1:]
                        raw2 = CALL + f"<f_{name}><d_{sib.category}>{idx}" + ARG_SEP + \
                            ARG_SEP.join([f"<p_rw_{a2['parameter_name']}>"] + ([str(a2["value"]).lower() if
                                         isinstance(a2["value"], bool) else str(a2["value"])] if "value" in a2 else []))
                        e2 = {"call": raw2, "function": name, "args": a2, "result": None, "entity": sib.entity_id,
                              "added": True}      # добавлено Русланой: «свет на кухне» — все лампы кухни
                        turn.calls += 1
                        batch.append(e2)
                        jobs.put(e2)
                        taken.add(sib.alias)

            def worker():
                while True:
                    entry = jobs.get()
                    if entry is None:
                        return
                    entry["result"] = executor.run(entry["function"], entry["args"])
                    entry["ms"] = round((time.time() - turn.started) * 1000)

            seen = [0]

            def on_text(text):
                # вызов готов, когда начался следующий: выполняем его, пока модель пишет остальные
                done = text[:text.rindex(CALL)] if CALL in text else ""
                calls = parse_calls(done)
                for c in calls[seen[0]:]:
                    submit(c)
                seen[0] = max(seen[0], len(calls))

            th = threading.Thread(target=worker, name="gigaedge-calls", daemon=True)
            th.start()
            t0 = time.time()
            try:
                r = self.client.complete(prompt, on_text=on_text)
                calls = parse_calls(r["text"])
                for c in calls[seen[0]:]:
                    submit(c)
            finally:
                jobs.put(None)
                th.join()
            turn.llm_ms += (time.time() - t0) * 1000
            turn.log.append({"model": r["text"], "prompt_tokens": r["prompt_n"], "prompt_ms": r["prompt_ms"],
                             "gen_tokens": r["predicted_n"], "gen_ms": r["predicted_ms"],
                             "ms": round((time.time() - t0) * 1000)})
            turn.log.extend(batch)
            for e in batch:
                turn.steps.append((e["call"], e["result"]))
                if '"fail"' in e["result"]:
                    failed[e["call"]] = json.loads(e["result"]).get("error", "")
            if stop:
                turn.reply = stop[0]
                break
            if not calls:
                turn.reply = clean_reply(r["text"])
                turn.await_user = AWAIT in r["text"] or turn.reply.endswith("?")
                if CALL in r["text"]:
                    turn.error = "модель вернула вызов, который не разобрать"
                break
            # ответ на уточнение («на кухне» после «включи свет») — глагол берём из прошлой фразы
            said = query if quick_reply(query, persona) != "Готово." or not past else past[-1][0] + " " + query
            # все вызовы отклонены одной и той же ошибкой — модель лишь перескажет её, а второй раунд стоит секунды
            codes = {json.loads(e["result"]).get("error") for e in batch if '"fail"' in e["result"]}
            if quick and batch and len(codes) == 1 and all('"fail"' in e["result"] for e in batch):
                turn.reply = fail_reply(codes.pop(), batch)
                turn.quick = True
                break
            if quick and not quick_covers(said, batch) and \
                    all(e["function"] != "get_device_parameter" and '"success"' in e["result"] for e in batch):
                # модель сделала не всё — не даём ей во втором раунде приписать себе остальное
                text = partial_reply(said, batch, persona)
                if text:
                    turn.reply = text
                    turn.quick = True
                    break
            if quick and quick_covers(said, batch) and \
                    all(e["function"] != "get_device_parameter" and '"success"' in e["result"] for e in batch):
                turn.reply = quick_reply(said, persona)
                turn.quick = True
                break
        else:
            turn.reply = turn.reply or FAILED_REPLY
            turn.error = "слишком много раундов"
        if use_history and turn.reply:
            with self._lock:
                turns = (past + [(query, turn.steps, turn.reply)])[-self.history_turns:]
                self._history[key] = (time.time(), turns)
        return turn
