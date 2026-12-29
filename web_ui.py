# Веб-интерфейс сервера комнат: http://<IP приставки>:8765/
#
# Лёгкий: без новых библиотек и отдельного процесса. Страница (web/index.html) отдаётся тем же
# сервером websockets, что обслуживает клиентов ESP32; все действия идут через WebSocket /ui
# (JSON: {"id":1,"method":"...","params":{...}} -> {"id":1,"result":...} или {"id":1,"error":"..."}),
# сервер сам присылает события {"event":"rooms"|"log"|"phrase"|..., "data":...}.

import asyncio
import base64
import collections
import dataclasses
import hmac
import json
import logging
import os
import re
import secrets
import threading
import time
import urllib.parse

from websockets.exceptions import ConnectionClosed

from utils import firmware

logger = logging.getLogger("rooms")

ROOT = os.path.dirname(os.path.abspath(__file__))
PAGE = os.path.join(ROOT, "web", "index.html")
CLIENT_PAGE = os.path.join(ROOT, "web", "client.html")
INGRESS_IP = "172.30.32.2"          # адрес Supervisor, через который идёт ingress дополнения Home Assistant


# ---------------------------------------------------------------- описание настроек для страницы
# file: "rooms" — options/rooms.json (сервер комнат), иначе имя плагина (options/<plugin>.json).
# live: изменение действует сразу; иначе — после перезапуска Русланы (страница предложит перезапустить).

# Модули (плагины): что можно выключить, чтобы не грузить вовсе (options/core.json: disabled_plugins)
MODULES = {
    "plugin_rooms": {"title": "Комнаты и клиенты", "group": "Основа", "required": True},
    "plugin_fuzzy": {"title": "Нечёткое сравнение команд", "group": "Основа", "required": True},
    "plugin_normalizer_prepare": {"title": "Подготовка текста к озвучке", "group": "Основа", "required": True},
    "plugin_playwav_aplay": {"hidden": True, "required": True},
    "plugin_playwav_sounddevice": {"hidden": True, "required": True},
    "plugin_tts_console": {"hidden": True, "required": True},
    "plugin_tts_silero": {"title": "Голос Silero", "group": "Голос",
                          "help": "Лучший голос; PyTorch (~300–400 МБ) грузится, только если Silero выбран движком озвучки"},
    "plugin_tts_piper": {"title": "Голос Piper", "group": "Голос",
                         "help": "Лёгкий голос без PyTorch (~100 МБ), звучит проще. Установка: bash scripts/rk3528/get_tts_piper.sh"},
    "plugin_homeassistant": {"title": "Home Assistant", "group": "Умный дом"},
    "plugin_ha_assist": {"title": "Assist из Home Assistant", "group": "Умный дом"},
    "plugin_gigaedge": {"title": "GigaEdge (локальная модель умного дома)", "group": "Умный дом",
                        "help": "Выключите на слабой приставке: модуль не загрузится вовсе"},
    "plugin_scenes": {"title": "Псевдонимы и сценарии", "group": "Умный дом"},
    "plugin_yandex_music": {"title": "Яндекс Музыка", "group": "Музыка и радио"},
    "plugin_radio": {"title": "Интернет-радио", "group": "Музыка и радио"},
    "plugin_audio_sources": {"title": "Звук с телефона (Bluetooth, DLNA)", "group": "Музыка и радио"},
    "plugin_gemini": {"title": "Нейросеть Gemini", "group": "Навыки"},
    "plugin_weather": {"title": "Погода", "group": "Навыки"},
    "plugin_datetime": {"title": "Дата и время", "group": "Навыки"},
    "plugin_timer": {"title": "Таймер", "group": "Навыки"},
    "plugin_jokes": {"title": "Анекдоты", "group": "Навыки"},
    "plugin_voiceover": {"title": "«Скажи …» — озвучить текст", "group": "Навыки"},
    "plugin_gamemoreless": {"title": "Игра «Больше-меньше»", "group": "Навыки"},
    "plugin_greetings": {"title": "Приветствия", "group": "Навыки"},
    "plugin_random": {"title": "Случайные числа, монетка", "group": "Навыки"},
}

SETTINGS = [
    {"id": "assistant", "group": "Основное", "title": "Ассистент", "file": "core", "fields": [
        {"key": "voiceAssNames", "label": "Имена помощника", "type": "text",
         "help": "Через |, все формы: руслана|русланы|руслану"},
        {"key": "replyNoCommandFound", "label": "Ответ, если команда не понята", "type": "text", "live": True},
        {"key": "replyNoCommandFoundInContext", "label": "Ответ, если не понят ответ на вопрос", "type": "text",
         "live": True},
    ]},
    {"id": "tts", "group": "Голос", "title": "Движок озвучки", "file": "core", "fields": [
        {"key": "ttsEngineId", "label": "Чем говорить", "type": "select",
         "choices": [["silero", "Silero — лучший голос, PyTorch, ~300–400 МБ памяти"],
                     ["piper", "Piper — лёгкий, без PyTorch, ~100 МБ (bash scripts/rk3528/get_tts_piper.sh)"]],
         "help": "Неиспользуемый движок выключите в «Модулях» — тогда он не займёт память. Применяется после перезапуска; "
                 "если голос не установлен, Руслана будет отвечать только текстом. «Послушать» — текущим движком"},
    ]},
    {"id": "piper", "group": "Голос", "title": "Голос Piper", "file": "plugin_tts_piper", "fields": [
        {"key": "voice", "label": "Голос", "type": "select",
         "choices": [["ru_RU-irina-medium", "irina — женский"], ["ru_RU-denis-medium", "denis — мужской"],
                     ["ru_RU-dmitri-medium", "dmitri — мужской"], ["ru_RU-ruslan-medium", "ruslan — мужской"]],
         "help": "Каждый голос скачивается отдельно: bash scripts/rk3528/get_tts_piper.sh ru_RU-denis-medium"},
        {"key": "speed", "label": "Скорость речи", "type": "number", "step": 0.05, "live": True,
         "help": "1 — обычная, 1.15 — быстрее"},
        {"key": "threads", "label": "Ядер процессора на озвучку", "type": "number"},
    ]},
    {"id": "speech_text", "group": "Голос", "title": "Чтение текста", "file": "plugin_normalizer_prepare", "fields": [
        {"key": "masked_words", "label": "Слова со звёздочками («зае#ал», «б**дь»)", "type": "select", "live": True,
         "choices": [["restore", "читать целиком"], ["beep", "«пип»"], ["skip", "пропускать"]],
         "help": "В анекдотах и ответах нейросети. Тире и дефисы читаются паузой, кавычки — молча"},
    ]},
    {"id": "voice", "group": "Голос", "title": "Голос Silero", "file": "plugin_tts_silero", "fields": [
        {"key": "speaker", "label": "Голос Silero", "type": "select", "live": True,
         "choices": [["xenia", "xenia — женский"], ["baya", "baya — женский"], ["kseniya", "kseniya — женский"],
                     ["aidar", "aidar — мужской"], ["eugene", "eugene — мужской"]],
         "help": "Кнопка «Послушать» скажет фразу выбранным голосом в выбранной комнате"},
        {"key": "homographs", "label": "Омографы («замок» / «замок») по смыслу", "type": "bool", "live": True},
        {"key": "threads", "label": "Ядер процессора на озвучку", "type": "number",
         "help": "Больше — быстрее ответ, но меньше остаётся распознаванию речи и Home Assistant"},
    ]},
    {"id": "ha", "group": "Умный дом", "title": "Home Assistant", "file": "plugin_homeassistant", "fields": [
        {"key": "url", "label": "Адрес", "type": "text", "live": True, "help": "Например http://192.168.2.10:8123"},
        {"key": "token", "label": "Токен", "type": "secret", "live": True,
         "help": "HA → Профиль → Безопасность → Долгосрочные токены доступа"},
        {"key": "say_confirm", "label": "Подтверждать голосом («Включаю свет»)", "type": "bool", "live": True},
        {"key": "match_threshold", "label": "Строгость поиска устройств (0–1)", "type": "number", "step": 0.05,
         "live": True, "help": "Больше — меньше ложных срабатываний, но чаще «не нашла устройство»"},
        {"key": "refresh_minutes", "label": "Обновлять список устройств, мин", "type": "number", "live": True},
    ]},
    {"id": "assist", "group": "Умный дом", "title": "Assist из Home Assistant", "file": "plugin_ha_assist",
     "fields": [
        {"key": "enabled", "label": "Отдавать непонятое Assist", "type": "bool", "live": True,
         "help": "Фразы, которые не поняли правила Русланы, разбирает Home Assistant: его фразы, зоны, этажи, "
                 "алиасы, свои предложения. Памяти не занимает. Порядок: правила → Assist → GigaEdge → Gemini"},
        {"key": "mode", "label": "Режим", "type": "select", "live": True,
         "choices": [["fallback", "Запасной: только то, что не поняли правила"],
                     ["primary", "Основной: команды дому сначала в Assist, правила — если Assist не понял"]]},
        {"key": "agent_id", "label": "Агент разговора", "type": "text", "live": True,
         "help": "Пусто — по умолчанию (встроенный Assist). Список — кнопка «Агенты» ниже"},
        {"key": "all_unknown", "label": "Отдавать любые незнакомые фразы, не только про дом", "type": "bool",
         "live": True, "help": "Для агента с нейросетью в HA. Тогда Gemini получит только то, что не понял Assist"},
        {"key": "add_room", "label": "«Включи свет» — в комнате клиента", "type": "bool", "live": True,
         "help": "Если Assist не понял фразу без комнаты, Руслана переспросит его с «на кухне» / «в детской» "
                 "(клиент назван как зона HA)"},
        {"key": "timeout_sec", "label": "Ждать ответа, с", "type": "number", "live": True},
    ]},
    {"id": "music", "group": "Музыка и радио", "title": "Яндекс Музыка", "file": "plugin_yandex_music", "fields": [
        {"key": "token", "label": "Токен", "type": "secret",
         "help": "Проще получить кнопкой «Войти в Яндекс» ниже"},
        {"key": "volume", "label": "Громкость музыки", "type": "number"},
        {"key": "duck_volume", "label": "Громкость, пока Руслана слушает команду", "type": "number"},
        {"key": "max_bitrate", "label": "Качество, кбит/с", "type": "select",
         "choices": [[128, "128"], [192, "192"], [320, "320"]]},
        {"key": "multiroom", "label": "Мультирум (Snapcast)", "type": "bool",
         "help": "Три независимые линии музыки по комнатам (Яндекс Музыка и радио). Нужен snapserver (ставит install.sh)"},
    ]},
    {"id": "radio", "group": "Музыка и радио", "title": "Интернет-радио", "file": "plugin_radio", "fields": [
        {"key": "enabled", "label": "Интернет-радио", "type": "bool",
         "help": "Выключено — у модуля нет команд и он не занимает ресурсы; «включи радио» включает «Мою волну». "
                 "Играет через плеер Яндекс Музыки (токен для радио не нужен). Применяется после перезапуска"},
        {"key": "default_station", "label": "Станция по умолчанию", "type": "select", "live": True,
         "choices": [["record", "Радио Рекорд"], ["zaycev", "Зайцев FM"]],
         "help": "Для «включи радио», пока ничего не слушали"},
        {"key": "record", "label": "Радио Рекорд (больше 100 жанров)", "type": "bool"},
        {"key": "record_quality", "label": "Качество Радио Рекорд, кбит/с", "type": "select", "live": True,
         "choices": [["64", "64"], ["128", "128"], ["320", "320"]],
         "help": "Меньше — меньше нагрузка на Wi-Fi и приставку. Список жанров обновляется раз в неделю"},
        {"key": "zaycev", "label": "Зайцев FM (18 жанров)", "type": "bool"},
        {"key": "popular", "label": "Европа Плюс, Русское Радио, Ретро FM, Авторадио, Шансон", "type": "bool"},
        {"key": "radio_browser", "label": "Искать другие станции по названию", "type": "bool", "live": True,
         "help": "Каталог radio-browser.info: «включи радио джаз», «включи радио максимум»"},
    ]},
    {"id": "time", "group": "Навыки", "title": "Время", "file": "plugin_datetime", "fields": [
        {"key": "style", "label": "Как называть время", "type": "select", "live": True,
         "choices": [["natural", "без четверти восемь вечера"], ["digital", "девятнадцать сорок пять"]]},
        {"key": "sayDayPart", "label": "Добавлять «утра», «вечера»", "type": "bool", "live": True},
        {"key": "sayNoon", "label": "Говорить «полдень», «полночь»", "type": "bool", "live": True},
        {"key": "prefix", "label": "Начало ответа", "type": "text", "live": True},
    ]},
    {"id": "timer", "group": "Навыки", "title": "Таймер", "file": "plugin_timer", "fields": [
        {"key": "defaultMinutes", "label": "«Просто таймер» — на сколько минут", "type": "number", "live": True},
        {"key": "wavRepeatTimes", "label": "Сколько раз звучит сигнал", "type": "number", "live": True},
    ]},
    {"id": "weather", "group": "Навыки", "title": "Погода", "file": "plugin_weather", "fields": [
        {"key": "city", "label": "Город", "type": "text", "live": True,
         "help": "Например «Казань» — координаты найдутся сами при первом вопросе о погоде. "
                 "Пусто — берутся широта и долгота ниже"},
        {"key": "latitude", "label": "Широта дома", "type": "number", "step": 0.0001, "live": True,
         "help": "Например 55.7558 (Яндекс Карты: правый клик по дому → координаты, первое число)"},
        {"key": "longitude", "label": "Долгота дома", "type": "number", "step": 0.0001, "live": True},
        {"key": "say_feels_like", "label": "Говорить «ощущается как»", "type": "bool", "live": True},
        {"key": "say_wind", "label": "Говорить про ветер", "type": "bool", "live": True},
        {"key": "say_humidity", "label": "Говорить влажность", "type": "bool", "live": True},
        {"key": "cache_minutes", "label": "Обновлять прогноз не чаще, мин", "type": "number", "live": True},
    ]},
    {"id": "jokes", "group": "Навыки", "title": "Анекдоты", "file": "plugin_jokes", "fields": [
        {"key": "adult_enabled", "label": "Пошлые анекдоты (по прямой просьбе)", "type": "bool", "live": True},
        {"key": "adult_blocked_rooms", "label": "Комнаты без пошлых анекдотов", "type": "list", "live": True,
         "help": "Через запятую, например: Детская, Гостевая"},
    ]},
    {"id": "gemini", "group": "Нейросеть", "title": "Нейросеть (Gemini)", "file": "plugin_gemini", "fields": [
        {"key": "enabled", "label": "Отвечать нейросетью на незнакомые фразы", "type": "bool", "live": True,
         "help": "«Руслана, расскажи сказку», «Руслана, почему небо голубое». Выключено — только «спроси нейросеть …»"},
        {"key": "api_key", "label": "Ключ Gemini API", "type": "secret", "live": True,
         "help": "aistudio.google.com/apikey"},
        {"key": "tier", "label": "Тариф", "type": "select", "live": True,
         "choices": [["free", "Бесплатный"], ["paid", "Платный (к проекту привязан платёжный аккаунт)"]],
         "help": "Платный включается в AI Studio → Billing для проекта ключа. Подписка Google AI Pro к API не относится"},
        {"key": "model", "label": "Модель (бесплатный тариф)", "type": "text", "live": True,
         "help": "gemini-flash-latest — всегда текущая Flash"},
        {"key": "fallback_model", "label": "Запасная модель (бесплатный тариф)", "type": "text", "live": True,
         "help": "Если дневной лимит основной исчерпан. Пусто — не переключаться"},
        {"key": "model_paid", "label": "Модель (платный тариф)", "type": "text", "live": True,
         "help": "Можно сильнее, например Pro — названия на ai.google.dev/models"},
        {"key": "thinking_paid", "label": "«Размышления» на платном тарифе", "type": "bool", "live": True,
         "help": "Ответы точнее, но на несколько секунд дольше и дороже"},
        {"key": "monthly_token_limit", "label": "Лимит токенов в месяц (платный)", "type": "number", "live": True,
         "help": "0 — без лимита. Расход: «Руслана, расход нейросети». Цены — ai.google.dev/pricing"},
        {"key": "proxy", "label": "Прокси", "type": "text", "live": True,
         "help": "Из России Google API не отвечает. socks5h://адрес:порт или http://адрес:порт сервера за границей"},
        {"key": "base_url", "label": "Адрес API", "type": "text", "live": True,
         "help": "Обычно не менять; можно указать свой ретранслятор вместо прокси"},
        {"key": "thinking_phrase", "label": "Что сказать, если ответ задерживается", "type": "text", "live": True,
         "help": "Пусто — молчать"},
        {"key": "history_minutes", "label": "Помнить разговор, мин", "type": "number", "live": True},
        {"key": "temperature", "label": "Фантазия (0–2)", "type": "number", "step": 0.1, "live": True},
    ]},
    {"id": "gigaedge", "group": "Умный дом", "title": "GigaEdge — локальная модель умного дома (тест)", "file": "plugin_gigaedge", "fields": [
        {"key": "enabled", "label": "Включить GigaEdge-LLM", "type": "bool",
         "help": "Сначала установите: bash scripts/rk3528/get_gigaedge.sh. Проверка — вкладка «Система»"},
        {"key": "mode", "label": "Режим", "type": "select", "live": True,
         "choices": [["fallback", "Запасной: только то, что не поняли правила"],
                     ["primary", "Основной: команды дому сначала в модель, правила — если не справилась"]]},
        {"key": "dry_run", "label": "Не выполнять в Home Assistant (только журнал)", "type": "bool", "live": True},
        {"key": "persona", "label": "Как модель говорит о себе", "type": "select", "live": True,
         "choices": [["female/informal", "женский род, на «ты»"], ["female/formal", "женский род, на «вы»"],
                     ["male/informal", "мужской род, на «ты»"], ["male/formal", "мужской род, на «вы»"]]},
        {"key": "threads", "label": "Потоков процессора: генерация", "type": "number"},
        {"key": "threads_batch", "label": "Потоков процессора: чтение промпта", "type": "number"},
        {"key": "exclude", "label": "Не показывать модели (маски entity_id)", "type": "list", "live": True,
         "help": "Через запятую, например: switch.*_led, light.test_*"},
        {"key": "assist_only", "label": "Только доступные Assist", "type": "bool", "live": True,
         "help": "Как в SDK: только сущности, открытые в HA «Голосовые помощники» → «Доступ». Нажмите «Перечитать дом»"},
        {"key": "with_area_only", "label": "Только устройства с зоной (комнатой)", "type": "bool", "live": True},
        {"key": "rename", "label": "Имена для модели (entity_id=Имя)", "type": "list", "live": True,
         "help": "Через запятую, например: climate.detskaia_kondei_v_detskoi=Кондиционер, light.rele_tualeta_l1=Свет [Туалет] — в скобках своя комната только для модели"},
        {"key": "expand_lights", "label": "«Свет на кухне» — все лампы кухни", "type": "bool", "live": True,
         "help": "В длинной фразе модель иногда выбирает одну лампу комнаты — Руслана добавит остальные"},
        {"key": "quick_reply", "label": "Быстрый ответ, если всё выполнено", "type": "bool", "live": True,
         "help": "«Выключила свет на кухне» сразу, без второго раунда модели (экономит 1–20 с)"},
        {"key": "server_url", "label": "Адрес своего llama-server", "type": "text",
         "help": "Пусто — Руслана сама запускает models/gigaedge/llama-server"},
    ]},
    {"id": "asr", "group": "Сервер и клиенты", "title": "Распознавание речи", "file": "rooms", "fields": [
        {"key": "asr_engine", "label": "Модель распознавания", "type": "select",
         "choices": [["vosk", "Vosk — потоковая Zipformer, ~110 МБ (как раньше)"],
                     ["tinyasr", "TinyASR — Zipformer2 int4, ~70 МБ, точнее (bash scripts/rk3528/get_tinyasr.sh)"]],
         "help": "Применяется после перезапуска. Если TinyASR не установлен, Руслана распознаёт Vosk (запись в журнале). "
                 "Сравнить на своих записях: python3 scripts/asr_bench.py"},
        {"key": "tinyasr_beam", "label": "TinyASR: ширина луча", "type": "number",
         "help": "4 — точнее; 1 — быстрее (текст раньше после конца фразы). После перезапуска"},
        {"key": "tinyasr_threads", "label": "TinyASR: потоков", "type": "number",
         "help": "2 — обычно; 4 — быстрее, но меньше остаётся голосу и HA"},
        {"key": "asr_threads", "label": "Vosk: потоков на распознавание", "type": "number",
         "help": "2 — обычно; больше — быстрее на длинных фразах, но меньше остаётся голосу и HA"},
        {"key": "sherpa_model", "label": "Папка модели Vosk", "type": "text",
         "help": "model-sherpa — по умолчанию. Маленькая модель экономит ~60 МБ, но ошибается чаще"},
    ]},
    {"id": "server", "group": "Сервер и клиенты", "title": "Сервер и клиенты", "file": "rooms", "fields": [
        {"key": "token", "label": "Ключ клиентов", "type": "secret",
         "help": "Тот же ключ вписывается в настройках каждого клиента ESP32"},
        {"key": "ui_password", "label": "Пароль этой страницы", "type": "secret",
         "help": "Пусто — используется ключ клиентов"},
        {"key": "default_volume", "label": "Громкость голоса для новых клиентов", "type": "number"},
        {"key": "local_room", "label": "Микрофон приставки как комната", "type": "text",
         "help": "Название комнаты (зона HA) или пусто — не слушать микрофон приставки"},
        {"key": "arbitration_ms", "label": "Окно выбора комнаты, мс", "type": "number", "live": True,
         "help": "Если фразу услышали несколько клиентов — ответит тот, где громче"},
        {"key": "log_heard", "label": "Писать в журнал все услышанные фразы", "type": "bool", "live": True},
        {"key": "stop_without_name", "label": "«Стоп» без имени", "type": "bool", "live": True,
         "help": "«Стоп», «хватит», «довольно», «выключи радио» без «Руслана» прерывают ответ, музыку, таймер и "
                 "разговор в комнате, где что-то происходит. Выключено — только «Руслана, стоп»"},
        {"key": "dump_audio", "label": "Записывать фразы в WAV (папка)", "type": "text", "live": True,
         "help": "Например /tmp/ruslana-dump; пусто — не записывать. Записи слушаются на вкладке «Журнал»"},
        {"key": "cpu_boost", "label": "Максимальная частота процессора на время речи", "type": "bool", "live": True,
         "help": "Пока клиент передаёт фразу и пока Руслана синтезирует ответ — регулятор performance, потом обычный"},
        {"key": "cpu_boost_hold_sec", "label": "Держать максимальную частоту после речи, с", "type": "number",
         "step": 0.5, "live": True},
        {"key": "tts_cache_max_mb", "label": "Кэш озвучки, не больше МБ", "type": "number", "live": True},
        {"key": "tts_cache_max_days", "label": "Удалять фразы, не звучавшие дней", "type": "number", "live": True},
    ]},
]


class _LogHandler(logging.Handler):
    def __init__(self, ui):
        super().__init__(logging.INFO)
        self.ui = ui

    def emit(self, record):
        try:
            line = {"t": record.created, "level": record.levelname, "text": record.getMessage()}
            self.ui.log.append(line)
            self.ui.emit("log", line)
        except Exception:
            pass


class WebUI:
    def __init__(self, server):
        self.server = server
        self.core = server.core
        self.sessions = {}                      # ключ -> время входа
        self.clients = set()                    # открытые страницы (WebSocket)
        self.log = collections.deque(maxlen=300)
        self.phrases = collections.deque(maxlen=100)
        self.restart_needed = False
        self.yandex_login = {"state": "idle"}
        self._yandex_cancel = False
        self.started = time.time()
        self.fw_uploads = {}                    # загрузки прошивок по частям: id -> {"name", "size", "data"}
        from utils.sysmon import SysMon
        self.sysmon = SysMon()                  # загрузка приставки: сейчас и за последний час
        self.fw_port = self._start_fw_server()
        logger.addHandler(_LogHandler(self))

    def _start_fw_server(self):
        """Прошивки для обновления клиентов — отдельным простым HTTP-сервером (порт fw_port, 8767): файл идёт
        кусками, не через цикл сервера комнат (там же звук), и умеет докачку (Range) — клиент 3.7.3+ после обрыва
        связи продолжает с того же места. 0 — выключено (тогда старый путь /fw/ на основном порту, без докачки)."""
        import http.server
        import socketserver
        port = int(self.server.options.get("fw_port", 8767) or 0)
        if not port:
            return 0
        ui = self

        class Handler(http.server.BaseHTTPRequestHandler):
            timeout = 60                         # тишина в соединении дольше минуты — закрыть

            def do_GET(self):
                url = urllib.parse.urlsplit(self.path)
                key = urllib.parse.parse_qs(url.query).get("key", [""])[0]
                token = ui.server.options.get("token") or ""
                full = firmware.path_of(urllib.parse.unquote(url.path[len("/fw/"):])) \
                    if url.path.startswith("/fw/") else None
                if token and not hmac.compare_digest(key.encode(), token.encode()):
                    self.send_error(403)
                    return
                if not full:
                    self.send_error(404)
                    return
                size = os.path.getsize(full)
                # докачка после обрыва: Range: bytes=N- (клиенты 3.7.3+)
                m = re.fullmatch(r"bytes=(\d+)-", self.headers.get("Range", "").strip())
                start = int(m.group(1)) if m else 0
                if start >= size > 0:
                    self.send_error(416)
                    return
                self.send_response(206 if m else 200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(size - start))
                if m:
                    self.send_header("Content-Range", f"bytes {start}-{size - 1}/{size}")
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Connection", "close")
                self.end_headers()
                t0, sent = time.time(), 0
                if start:
                    logger.warning(f"Прошивка: {self.client_address[0]} докачивает с {start * 100 // size}%")
                try:
                    with open(full, "rb") as f:
                        f.seek(start)
                        while True:
                            chunk = f.read(16384)
                            if not chunk:
                                break
                            self.wfile.write(chunk)
                            sent += len(chunk)
                    logger.info(f"Прошивка {os.path.basename(full)} отдана {self.client_address[0]} "
                                f"за {time.time() - t0:.0f} с")
                except OSError as e:
                    logger.warning(f"Прошивка: соединение с {self.client_address[0]} оборвалось на "
                                   f"{(start + sent) * 100 // max(size, 1)}% ({e})")

            def log_message(self, *args):
                pass

        class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
            daemon_threads = True
            allow_reuse_address = True

        try:
            srv = Server((self.server.options.get("host") or "0.0.0.0", port), Handler)
        except OSError as e:
            logger.warning(f"Порт прошивок {port} занят ({e}) — прошивки пойдут через основной порт")
            return 0
        threading.Thread(target=srv.serve_forever, name="fw-http", daemon=True).start()
        return port

    # ---------------------------------------------------------------- события на страницы
    def emit(self, event, data):
        """Отправить событие всем открытым страницам (из любого потока)."""
        loop = self.server.loop
        if not self.clients or loop is None:
            return
        msg = json.dumps({"event": event, "data": data}, ensure_ascii=False)
        loop.call_soon_threadsafe(self._send_all, msg)

    def _send_all(self, msg):
        for ws in list(self.clients):
            asyncio.ensure_future(self._safe_send(ws, msg))

    @staticmethod
    async def _safe_send(ws, msg):
        try:
            await ws.send(msg)
        except Exception:
            pass

    def on_phrase(self, room, text, is_command):
        item = {"t": time.time(), "room": room.name, "room_id": room.id, "text": text,
                "level": room.level, "command": is_command}
        self.phrases.append(item)
        self.emit("phrase", item)

    async def ticker(self):
        n = 0
        while True:
            await asyncio.sleep(0.25)
            n += 1
            self._sync_meters()
            if not self.clients:
                continue
            # живой уровень микрофонов — 4 раза в секунду: [уровень, шум]
            live = {r.id: [r.live_level, r.info.get("noise")] for r in list(self.server.rooms.values())
                    if r.connected and r.live_level is not None}
            if live:
                self._send_all(json.dumps({"event": "meter", "data": live}))
            if n % 8 == 0:
                # состояние музыки спрашивается у snapserver — не в цикле событий
                loop = asyncio.get_running_loop()
                rooms = await loop.run_in_executor(None, self.rooms_state)
                music = await loop.run_in_executor(None, self.music_state)
                self._send_all(json.dumps({"event": "rooms", "data": rooms}, ensure_ascii=False))
                self._send_all(json.dumps({"event": "music", "data": music}, ensure_ascii=False))

    def _sync_meters(self):
        """Клиенты шлют живой уровень, только пока открыта страница: зря не нагружаем Wi-Fi."""
        want = bool(self.clients)
        for room in list(self.server.rooms.values()):
            if room.local or "meter" not in room.caps or not room.connected:
                continue
            if room.meter_enabled != want:
                room.meter_enabled = want
                room.send_json({"type": "meter", "enable": want})
                if not want:
                    room.live_level = None

    # ---------------------------------------------------------------- HTTP (страница и записи)
    @staticmethod
    def from_ingress(addr) -> bool:
        """Запрос через панель Home Assistant (дополнение, ingress): пользователь уже вошёл в Home Assistant."""
        return bool(os.environ.get("SUPERVISOR_TOKEN")) and bool(addr) and addr[0] == INGRESS_IP

    def password(self):
        o = self.server.options
        return o.get("ui_password") or o.get("token") or ""

    def process_request(self, connection, request):
        if request.headers.get("Upgrade", "").lower() == "websocket":
            return None                                    # клиент ESP32 или страница (/ui) — WebSocket
        url = urllib.parse.urlsplit(request.path)
        path = url.path
        if path in ("/client", "/client/", "/client.html"):
            # клиент Русланы в браузере: своя комната, команды голосом и текстом (ключ — тот же, что у ESP32)
            try:
                with open(CLIENT_PAGE, "rb") as f:
                    return self._http(connection, 200, f.read(), "text/html; charset=utf-8")
            except OSError:
                return self._http(connection, 500, "Нет файла web/client.html".encode(), "text/plain; charset=utf-8")
        if path in ("/", "/index.html"):
            try:
                with open(PAGE, "rb") as f:
                    return self._http(connection, 200, f.read(), "text/html; charset=utf-8")
            except OSError:
                return self._http(connection, 500, "Нет файла web/index.html".encode(), "text/plain; charset=utf-8")
        if path.startswith("/dump/"):
            key = urllib.parse.parse_qs(url.query).get("k", [""])[0]
            if self.password() and key not in self.sessions and not self.from_ingress(connection.remote_address):
                return self._http(connection, 403, b"forbidden", "text/plain")
            folder = self.server.options.get("dump_audio") or ""
            name = os.path.basename(urllib.parse.unquote(path[len("/dump/"):]))
            full = os.path.join(folder, name)
            if folder and name.endswith(".wav") and os.path.isfile(full):
                with open(full, "rb") as f:
                    return self._http(connection, 200, f.read(), "audio/wav")
        if path.startswith("/fw/"):
            # прошивка для клиента ESP32 (команда ota): ключ — тот же token, что у клиентов
            key = urllib.parse.parse_qs(url.query).get("key", [""])[0]
            token = self.server.options.get("token") or ""
            if token and not hmac.compare_digest(key.encode(), token.encode()):
                return self._http(connection, 403, b"forbidden", "text/plain")
            full = firmware.path_of(urllib.parse.unquote(path[len("/fw/"):]))
            if full:
                with open(full, "rb") as f:
                    return self._http(connection, 200, f.read(), "application/octet-stream")
        if path == "/favicon.ico":
            return self._http(connection, 204, b"", "image/x-icon")
        return self._http(connection, 404, "Не найдено".encode(), "text/plain; charset=utf-8")

    @staticmethod
    def _http(connection, status, body: bytes, ctype):
        r = connection.respond(status, "")
        for h in ("Content-Type", "Content-Length"):
            del r.headers[h]
        r.headers["Content-Type"] = ctype
        r.headers["Content-Length"] = str(len(body))
        r.headers["Cache-Control"] = "no-store"
        return dataclasses.replace(r, body=body)

    # ---------------------------------------------------------------- WebSocket страницы
    async def handle(self, ws):
        authorized = not self.password() or self.from_ingress(ws.remote_address)
        try:
            await ws.send(json.dumps({"event": "hello", "data": {"need_login": not authorized}}))
            if authorized:
                self.clients.add(ws)
            async for raw in ws:
                try:
                    msg = json.loads(raw)
                except ValueError:
                    continue
                mid, method, params = msg.get("id"), msg.get("method", ""), msg.get("params") or {}
                try:
                    if method == "login":
                        result = self._login(params)
                        authorized = True
                        self.clients.add(ws)
                    elif not authorized:
                        raise PermissionError("Нужно войти")
                    else:
                        fn = getattr(self, "api_" + method.replace(".", "_"), None)
                        if fn is None:
                            raise ValueError(f"Неизвестная команда {method}")
                        result = await asyncio.get_running_loop().run_in_executor(None, fn, params)
                    await ws.send(json.dumps({"id": mid, "result": result}, ensure_ascii=False))
                except ConnectionClosed:
                    raise
                except Exception as e:
                    if not isinstance(e, (PermissionError, ValueError, KeyError)):
                        logger.exception(e)
                    await ws.send(json.dumps({"id": mid, "error": str(e)}, ensure_ascii=False))
        except ConnectionClosed:
            pass                      # страницу закрыли или перезагрузили — это нормально
        finally:
            self.clients.discard(ws)

    def _login(self, params):
        pw = self.password()
        given = str(params.get("password", ""))
        key = str(params.get("key", ""))
        if key and key in self.sessions:
            return {"key": key}
        if pw and not hmac.compare_digest(given.encode(), pw.encode()):
            time.sleep(1)                       # от перебора
            raise PermissionError("Неверный пароль")
        key = secrets.token_urlsafe(18)
        self.sessions[key] = time.time()
        return {"key": key}

    # ---------------------------------------------------------------- состояние
    def rooms_state(self):
        srv = self.server
        names = srv.options.get("room_names") or {}
        result = []
        seen = set()
        for room in list(srv.rooms.values()):
            seen.add(room.id)
            info = getattr(room, "info", {})
            result.append({
                "id": room.id, "name": room.name, "connected": room.connected, "local": room.local,
                "volume": room.volume, "speaking": room.speaking, "levels": list(getattr(room, "levels", [])),
                "assigned": room.id in names, **info,
                "caps": sorted(room.caps),
                "mic_gain_db": srv.options.get("local_mic_gain_db", 0) if room.local else None,
            })
        for rid, name in names.items():
            if rid not in seen:
                result.append({"id": rid, "name": name, "connected": False, "local": rid == "local",
                               "assigned": True, "levels": []})
        latest = {}
        for f in firmware.list_all():
            latest.setdefault((f["chip"], firmware.variant(f["version"])), f)
        for r in result:
            chip = r.get("target") or firmware.chip_of_model(r.get("chip") or "")
            f = latest.get((chip, firmware.variant(str(r.get("fw") or ""))))
            if f and r.get("connected") and not r.get("local") and \
                    firmware.version_tuple(f["version"]) > firmware.version_tuple(str(r.get("fw") or "")):
                r["fw_new"] = {"version": f["version"], "file": f["file"]}
            if r.get("connected") and not r.get("local") and "ota" in (r.get("caps") or []):
                # прошивка другого варианта для этого чипа (обычная <-> со словом активации) — можно сменить
                mine = firmware.variant(str(r.get("fw") or ""))
                for (c, var), other in latest.items():
                    if c == chip and var != mine:
                        r["fw_other"] = {"version": other["version"], "file": other["file"],
                                         "title": firmware.VARIANT_TITLES.get(var, var)}
        music = self.music_state()
        for r in result:
            if r["id"] in music.get("rooms", {}):
                r["music"] = music["rooms"][r["id"]]
                r["music_volume"] = music["volumes"].get(r["id"])
        result.sort(key=lambda r: (not r["connected"], r["name"]))
        return result

    def music_state(self):
        """Линии музыки и какая комната что слушает (плагин Яндекс Музыки, мультирум Snapcast)."""
        fn = getattr(self.core, "music_status", None)
        if fn is None:
            return {}
        try:
            return fn()
        except Exception as e:
            logger.debug(f"music_status: {e}")
            return {}

    def api_state(self, params):
        return {
            "rooms": self.rooms_state(),
            "phrases": list(self.phrases),
            "log": list(self.log)[-150:],
            "system": self.system_info(),
            "music": self.music_state(),
            "restart_needed": self.restart_needed,
            "assistant_names": self.core.voiceAssNames,
        }

    def system_info(self):
        info = {"uptime": int(time.time() - self.started), "asr": self.server.asr.name,
                "tts": self.core.ttsEngineId}
        try:
            with open("/proc/self/status") as f:
                for line in f:
                    if line.startswith("VmRSS:"):
                        info["rss_mb"] = int(line.split()[1]) // 1024
            with open("/proc/meminfo") as f:
                mem = {l.split(":")[0]: int(l.split()[1]) for l in f}
            info["mem_total_mb"] = mem["MemTotal"] // 1024
            info["mem_avail_mb"] = mem["MemAvailable"] // 1024
            info["load"] = round(os.getloadavg()[0], 2)
            with open("/sys/class/thermal/thermal_zone0/temp") as f:
                info["temp_c"] = round(int(f.read()) / 1000)
        except Exception:
            pass
        try:
            st = os.statvfs(ROOT)
            info["disk_free_mb"] = st.f_bavail * st.f_frsize // (1024 * 1024)
        except Exception:
            pass
        return info

    def api_system(self, params):
        return self.system_info()

    def api_monitor(self, params):
        """Вкладка «Система»: процессор, память, zram, температура — сейчас и история за час."""
        d = self.sysmon.state(history=bool(params.get("history", True)))
        d.update(uptime=int(time.time() - self.started), disk_free_mb=self.system_info().get("disk_free_mb"),
                 restart=self._restart_info())
        return d

    # ---------------------------------------------------------------- модули и память
    def api_modules_get(self, params):
        import glob as _glob
        loaded = getattr(self.core, "plugin_manifests", {})
        disabled = set((self.core.plugin_options("core") or {}).get("disabled_plugins") or [])
        mem = getattr(self.core, "plugin_memory", {})
        items = []
        for path in sorted(_glob.glob(os.path.join(ROOT, "plugins", "plugin_*.py"))):
            mod = os.path.basename(path)[:-3]
            info = MODULES.get(mod, {})
            if info.get("hidden"):
                continue
            title = info.get("title") or (loaded.get(mod) or {}).get("name") or mod
            items.append({"id": mod, "title": title, "help": info.get("help", ""),
                          "group": info.get("group", "Прочее"), "required": bool(info.get("required")),
                          "loaded": mod in loaded, "disabled": mod in disabled,
                          "memory_mb": mem.get(mod)})
        order = ["Основа", "Голос", "Умный дом", "Музыка и радио", "Навыки"]
        items.sort(key=lambda m: order.index(m["group"]) if m["group"] in order else len(order))
        return {"modules": items, "tts": getattr(self.core, "ttsEngineId", "")}

    def api_modules_set(self, params):
        opts = self.core.plugin_options("core")
        want = {str(m) for m in params.get("disabled") or []}
        for mod in list(want):
            if MODULES.get(mod, {}).get("required"):
                want.discard(mod)
        engine = getattr(self.core, "ttsEngineId", "")
        tts_mods = {"silero": "plugin_tts_silero", "piper": "plugin_tts_piper"}
        if tts_mods.get(engine) in want:
            other = "Piper" if engine == "silero" else "Silero"
            raise ValueError(f"Сейчас Руслана говорит этим голосом. Сначала выберите {other} в «Голос» → "
                             "«Движок озвучки» и перезапустите Руслану")
        old = set(opts.get("disabled_plugins") or [])
        if want != old:
            opts["disabled_plugins"] = sorted(want)
            self.core.save_plugin_options("core", opts)
            self.restart_needed = True
            logger.warning(f"Модули: выключены {', '.join(sorted(want)) or 'нет'} — нужен перезапуск")
        return {"restart_needed": self.restart_needed, "changed": want != old}

    def api_memory(self, params):
        from jaa import _rss_mb
        import runva_rooms
        rss = _rss_mb()
        parts = []
        base = getattr(runva_rooms, "RSS_AT_IMPORT", None)
        if base:
            parts.append({"name": "Python и библиотеки", "mb": base})
        if getattr(self.server, "asr_memory", None) is not None:
            parts.append({"name": f"Распознавание речи ({self.server.asr.name})", "mb": self.server.asr_memory})
        loaded = getattr(self.core, "plugin_manifests", {})
        for mod, mb in sorted(getattr(self.core, "plugin_memory", {}).items(), key=lambda x: -x[1]):
            if mb >= 1:
                title = MODULES.get(mod, {}).get("title") or (loaded.get(mod) or {}).get("name") or mod
                parts.append({"name": f"Модуль: {title}", "mb": mb})
        for name, mb in getattr(self.core, "component_memory", {}).items():
            parts.append({"name": name, "mb": mb})
        known = sum(p["mb"] for p in parts)
        if rss is not None:
            parts.append({"name": "Набрано за время работы (кэши, буферы, фрагментация)", "mb": max(0, rss - known)})
        extra = []
        try:
            st = self._gigaedge().status(self.core) if self._gigaedge_loaded() else {}
            if st.get("rss_mb"):
                extra.append({"name": "GigaEdge: llama-server (отдельный процесс)", "mb": st["rss_mb"]})
        except Exception:
            pass
        return {"rss": rss, "parts": parts, "separate": extra, "trim": getattr(self.sysmon, "trim_stats", None)}

    # ---------------------------------------------------------------- GigaEdge (тест)
    @staticmethod
    def _gigaedge():
        import plugins.plugin_gigaedge as ge_plugin
        return ge_plugin

    def _gigaedge_loaded(self):
        return "plugin_gigaedge" in getattr(self.core, "plugin_manifests", {})

    def api_gigaedge_status(self, params):
        if not self._gigaedge_loaded():
            return {"not_loaded": True}
        return self._gigaedge().status(self.core)

    def api_gigaedge_test(self, params):
        if not self._gigaedge_loaded():
            raise ValueError("Модуль GigaEdge выключен («Настройки» → «Модули»)")
        return self._gigaedge().web_test(self.core, str(params.get("text") or ""),
                                         dry_run=bool(params.get("dry_run", True)), room=str(params.get("room") or ""))

    def api_gigaedge_refresh(self, params):
        if not self._gigaedge_loaded():
            raise ValueError("Модуль GigaEdge выключен («Настройки» → «Модули»)")
        return self._gigaedge().web_refresh(self.core)

    # ---------------------------------------------------------------- Assist из Home Assistant
    def _assist(self):
        if "plugin_ha_assist" not in getattr(self.core, "plugin_manifests", {}):
            raise ValueError("Модуль «Assist из Home Assistant» выключен («Настройки» → «Модули»)")
        import plugins.plugin_ha_assist as assist
        return assist

    def api_assist_test(self, params):
        return self._assist().web_test(self.core, str(params.get("text") or ""), str(params.get("room") or ""))

    def api_assist_agents(self, params):
        return {"agents": self._assist().web_agents(self.core)}

    def api_assist_last(self, params):
        if "plugin_ha_assist" not in getattr(self.core, "plugin_manifests", {}):
            return {"not_loaded": True, "last": []}
        return {"last": self._assist().web_last()}

    def _restart_info(self):
        o = self.server.options
        nxt = self.server.next_restart()
        return {"at": o.get("restart_at") or "", "days": list(o.get("restart_days") or []),
                "when_quiet": bool(o.get("restart_when_quiet", True)), "next": nxt}

    def api_restart_set(self, params):
        """Расписание перезапуска: at "ЧЧ:ММ" ("" — выключить), days [0..6] (пусто — каждый день), when_quiet."""
        at = str(params.get("at") or "").strip()
        if at and not re.fullmatch(r"([01]?\d|2[0-3])[:.][0-5]\d", at):
            raise ValueError("Время — в виде ЧЧ:ММ, например 04:30")
        days = sorted({int(d) for d in params.get("days") or [] if 0 <= int(d) <= 6})
        o = self.server.options
        if at:
            h, m = re.split(r"[:.]", at)
            at = f"{int(h):02d}:{m}"
        o["restart_at"] = at
        o["restart_days"] = [] if len(days) == 7 else days
        o["restart_when_quiet"] = bool(params.get("when_quiet", True))
        self.server.save_options()
        info = self._restart_info()
        if info["next"]:
            logger.warning(f"Перезапуск по расписанию: {time.strftime('%d.%m %H:%M', time.localtime(info['next']))}"
                           f"{' (когда станет тихо)' if info['when_quiet'] else ''}")
        else:
            logger.warning("Перезапуск по расписанию выключен")
        return info

    # ---------------------------------------------------------------- комнаты
    def _room(self, room_id):
        room = self.server.rooms.get(room_id)
        if room is None or not room.connected:
            raise ValueError("Комната не подключена")
        return room

    def api_room_volume(self, params):
        room = self._room(params["id"])
        room.volume = max(0, min(100, int(params["value"])))
        if room.local:
            self.server.options["local_volume"] = room.volume     # громкость голоса на этом компьютере
            self.server.save_options()
        else:
            room.send_json({"type": "volume", "value": room.volume})
        return room.volume

    def api_room_mic_gain(self, params):
        """Усиление микрофона. Пока только у микрофона этого компьютера; клиентам — с новой прошивкой."""
        room = self._room(params["id"])
        if not room.local:
            raise ValueError("Усиление клиента меняется на его странице (Setup)")
        value = max(-10, min(30, int(params["value"])))
        self.server.options["local_mic_gain_db"] = value
        self.server.save_options()
        return value

    def api_room_mic(self, params):
        """Настройки микрофона клиента (прошивка 2.0+): применяются сразу, без перезагрузки клиента."""
        room = self._room(params["id"])
        if "config" not in room.caps:
            raise ValueError("Прошивка клиента не умеет получать настройки — обновите её до 2.0")
        limits = {"gain": (0, 30), "vad": (30, 5000), "hang": (300, 3000), "agc_max": (0, 30), "wake_cut": (30, 99),
                  "ns_level": (0, 2)}
        cfg = {}
        for key, (lo, hi) in limits.items():
            if key in params:
                cfg[key] = max(lo, min(hi, int(params[key])))
        for key in ("agc", "aec", "ns", "wake", "barge", "hpf", "ns_asr", "aec_hq"):
            if key in params:
                cfg[key] = bool(params[key])
        if not cfg:
            raise ValueError("Нечего менять")
        room.send_json({"type": "config", **cfg})
        room.info.update(cfg)
        logger.info(f"{room.name}: настройки микрофона {cfg}")
        return cfg

    def api_music_assign(self, params):
        """Комната слушает линию музыки (line: id линии или null — выключить)."""
        fn = getattr(self.core, "music_assign", None)
        if fn is None:
            raise ValueError("Плагин Яндекс Музыки не загружен")
        fn(params["id"], params.get("line") or None)
        return self.music_state()

    def api_music_volume(self, params):
        fn = getattr(self.core, "music_assign", None)
        if fn is None:
            raise ValueError("Плагин Яндекс Музыки не загружен")
        fn(params["id"], None, volume=max(0, min(100, int(params["value"]))))
        return int(params["value"])

    # ---------------------------------------------------------------- прошивки клиентов (обновление по воздуху)
    def api_fw_list(self, params):
        return firmware.list_all()

    def api_fw_upload_begin(self, params):
        size = int(params.get("size") or 0)
        if not 0 < size <= firmware.MAX_SIZE:
            raise ValueError("Неверный размер файла")
        uid = secrets.token_hex(6)
        self.fw_uploads = {k: v for k, v in self.fw_uploads.items() if time.time() - v["t"] < 600}
        self.fw_uploads[uid] = {"name": str(params.get("name") or ""), "size": size, "data": bytearray(),
                                "t": time.time()}
        return uid

    def api_fw_upload_chunk(self, params):
        up = self.fw_uploads.get(params.get("id"))
        if up is None:
            raise ValueError("Загрузка не найдена — начните заново")
        up["data"] += base64.b64decode(params["data"])
        if len(up["data"]) > up["size"]:
            del self.fw_uploads[params["id"]]
            raise ValueError("Файл больше, чем заявлено")
        return len(up["data"])

    def api_fw_upload_end(self, params):
        up = self.fw_uploads.pop(params.get("id"), None)
        if up is None or len(up["data"]) != up["size"]:
            raise ValueError("Файл загрузился не полностью — попробуйте ещё раз")
        try:
            info = firmware.save(bytes(up["data"]), up["name"])
        except firmware.FirmwareError as e:
            raise ValueError(str(e))
        logger.warning(f"Загружена прошивка клиентов {info['version']} для "
                       f"{firmware.CHIP_TITLES.get(info['chip'], info['chip'])} ({info['size'] // 1024} КБ)")
        return info

    def api_fw_delete(self, params):
        firmware.delete(params["file"])
        return firmware.list_all()

    def api_fw_update(self, params):
        """Разослать прошивку клиентам. ids — список id или "all" (все подходящие с более старой версией)."""
        info = firmware.get(params.get("file"))
        if info is None:
            raise ValueError("Нет такой прошивки")
        ids = params.get("ids") or "all"
        port = self.fw_port or self.server.options["port"]
        key = urllib.parse.quote(self.server.options.get("token") or "")
        started, skipped = [], []
        for r in list(self.server.rooms.values()):
            if not r.connected or r.local or (ids != "all" and r.id not in ids):
                continue
            chip = r.info.get("target") or firmware.chip_of_model(r.info.get("chip") or "")
            if chip != info["chip"]:
                if ids != "all":
                    skipped.append(f"{r.name}: другой чип ({firmware.CHIP_TITLES.get(chip, chip or '?')})")
                continue
            if ids == "all" and (firmware.variant(str(r.info.get("fw"))) != firmware.variant(info["version"]) or
                                 firmware.version_tuple(str(r.info.get("fw"))) >= firmware.version_tuple(info["version"])):
                continue      # «все» — только клиенты с той же прошивкой (обычной или со словом активации) постарше
            if "ota" not in r.caps:
                skipped.append(f"{r.name}: прошивка {r.info.get('fw')} не умеет обновляться через сервер — "
                               "один раз обновите из Arduino IDE")
                continue
            host = getattr(r, "server_ip", "") or "ruslana.local"
            url = f"http://{host}:{port}/fw/{info['file']}?key={key}"
            r.send_json({"type": "ota", "url": url, "md5": info["md5"], "size": info["size"],
                         "version": info["version"]})
            r.info["ota"] = {"state": "start", "pct": 0, "version": info["version"], "t": time.time()}
            started.append(r.name)
            logger.warning(f"{r.name}: обновление прошивки {r.info.get('fw')} -> {info['version']}")
        return {"started": started, "skipped": skipped}

    def api_room_say(self, params):
        room = self.server.rooms.get(params.get("id") or "")
        text = str(params.get("text") or "Проверка связи. Меня хорошо слышно?").strip()
        self.server.run_in_commands(room, lambda: self.core.say(text))
        return True

    def api_room_stop(self, params):
        """Кнопка «Стоп» в карточке комнаты — то же, что «Руслана, стоп»."""
        room = self.server.rooms.get(params.get("id") or "")
        if room is None:
            raise ValueError("Нет такой комнаты")
        self.server.stop_room(room, "стоп", source="кнопка на странице")
        return True

    def api_room_assign(self, params):
        """Назначить клиенту комнату (зону Home Assistant). Имя хранится на сервере и важнее имени из клиента."""
        rid, name = str(params["id"]), str(params.get("name") or "").strip()
        names = dict(self.server.options.get("room_names") or {})
        if name:
            names[rid] = name
        else:
            names.pop(rid, None)
        self.server.options["room_names"] = names
        self.server.save_options()
        room = self.server.rooms.get(rid)
        if room is not None:
            room.name = name or getattr(room, "client_name", rid)
        logger.warning(f"Клиент «{rid}» назначен комнате «{room.name if room else name}»")
        return True

    def api_room_forget(self, params):
        return self.api_room_assign({"id": params["id"], "name": ""})

    def api_ha_areas(self, params):
        """Зоны Home Assistant — чтобы выбирать комнату из списка, а не вписывать руками."""
        try:
            import plugins.plugin_homeassistant as ha
            r = ha._api(self.core, "POST", "template",
                        {"template": "{{ areas() | map('area_name') | list | tojson }}"})
            return json.loads(r) if isinstance(r, str) else r
        except Exception as e:
            logger.info(f"Не удалось получить зоны Home Assistant: {e}")
            return []

    # ---------------------------------------------------------------- команды
    def api_command(self, params):
        """Выполнить команду текстом (как будто её сказали в комнате, без имени)."""
        text = str(params.get("text") or "").lower().strip()
        if not text:
            raise ValueError("Пустая команда")
        names = self.core.voiceAssNames
        words = text.split()
        if words and words[0] in names:
            text = " ".join(words[1:])
        room = self.server.rooms.get(params.get("room") or "")
        logger.info(f"Команда со страницы ({room.name if room else 'приставка'}): «{text}»")

        def run():
            if self.core.context is not None:
                self.core.run_input_str(text)
            else:
                self.core.execute_next(text, None)
        self.server.run_in_commands(room, run)
        return True

    def api_commands_list(self, params):
        result = []
        for plugin, cmds in sorted(self.core.plugin_commands.items()):
            name = (self.core.plugin_manifest(plugin) or {}).get("name", plugin)
            result.append({"plugin": plugin, "name": name, "commands": cmds})
        return result

    # ---------------------------------------------------------------- настройки
    def _options_of(self, file):
        if file == "rooms":
            return self.server.options
        return self.core.plugin_options(file)

    def api_settings_get(self, params):
        sections = []
        for sec in SETTINGS:
            opts = self._options_of(sec["file"])
            if opts is None:
                continue                       # плагин не загружен
            fields = []
            for f in sec["fields"]:
                if f["key"] not in opts and sec["file"] != "rooms":
                    continue
                item = dict(f)
                value = opts.get(f["key"])
                if f["type"] == "secret":
                    item["is_set"] = bool(value)
                    value = ""
                elif f["type"] == "list":
                    value = ", ".join(str(v) for v in (value or []))
                item["value"] = value
                fields.append(item)
            sections.append({"id": sec["id"], "title": sec["title"], "group": sec.get("group", "Другое"),
                             "fields": fields})
        return {"sections": sections, "restart_needed": self.restart_needed}

    def api_settings_set(self, params):
        sec = next(s for s in SETTINGS if s["id"] == params["section"])
        opts = self._options_of(sec["file"])
        changed, need_restart = [], False
        for f in sec["fields"]:
            if f["key"] not in params["values"]:
                continue
            value = params["values"][f["key"]]
            if f["type"] == "secret" and value in ("", None):
                continue                       # пустое поле — оставить прежний секрет
            if f["type"] == "number":
                value = float(value)
                value = int(value) if value.is_integer() and f.get("step", 1) >= 1 else value
            elif f["type"] == "bool":
                value = bool(value)
            elif f["type"] == "list":
                value = [x.strip() for x in str(value).split(",") if x.strip()]
            elif f["type"] == "select":
                kinds = {type(c[0]) for c in f["choices"]}
                value = int(value) if int in kinds else value
            else:
                value = str(value).strip()
            if opts.get(f["key"]) != value:
                opts[f["key"]] = value
                changed.append(f["label"])
                need_restart = need_restart or not f.get("live")
        if sec["file"] == "rooms":
            self.server.save_options()
            self.server.apply_live_options()
        else:
            self.core.save_plugin_options(sec["file"], opts)
        if need_restart:
            self.restart_needed = True
        if changed:
            logger.warning(f"Изменены настройки «{sec['title']}»: {', '.join(changed)}")
        return {"changed": changed, "restart_needed": self.restart_needed}

    def api_voice_test(self, params):
        opts = self.core.plugin_options("plugin_tts_silero")
        if params.get("speaker") and opts is not None:
            opts["speaker"] = str(params.get("speaker") or opts.get("speaker", "xenia"))
            self.core.save_plugin_options("plugin_tts_silero", opts)
        return self.api_room_say({"id": params.get("room"), "text": "Привет! Я Руслана. Так звучит мой голос."})

    def api_server_restart(self, params):
        self.server.restart("по команде со страницы")   # systemd/дополнение HA запустят Руслану заново
        return True

    # ---------------------------------------------------------------- сценарии
    def api_scenes_get(self, params):
        opts = self.core.plugin_options("plugin_scenes")
        if opts is None:
            raise ValueError("Плагин сценариев не загружен")
        return {"aliases": opts.get("aliases") or {}, "scenes": opts.get("scenes") or {},
                "quiet_steps": opts.get("quiet_steps", True)}

    def api_scenes_set(self, params):
        opts = self.core.plugin_options("plugin_scenes")
        if opts is None:
            raise ValueError("Плагин сценариев не загружен")
        clean = lambda s: " ".join(str(s).lower().replace("ё", "е").split())
        aliases = {clean(k): clean(v) for k, v in (params.get("aliases") or {}).items() if clean(k) and clean(v)}
        scenes = {}
        for k, steps in (params.get("scenes") or {}).items():
            steps = [str(s).strip() for s in steps if str(s).strip()]
            if clean(k) and steps:
                scenes[clean(k)] = steps
        opts["aliases"], opts["scenes"] = aliases, scenes
        opts["quiet_steps"] = bool(params.get("quiet_steps", True))
        self.core.save_plugin_options("plugin_scenes", opts)
        import plugins.plugin_scenes as scenes_plugin
        self.server.run_in_commands(None, lambda: scenes_plugin.reload(self.core), wait=True)
        logger.warning(f"Сценарии сохранены: псевдонимов {len(aliases)}, сценариев {len(scenes)}")
        return True

    # ---------------------------------------------------------------- записи фраз
    def api_dump_list(self, params):
        folder = self.server.options.get("dump_audio") or ""
        if not folder or not os.path.isdir(folder):
            return {"enabled": bool(folder), "files": []}
        files = sorted((f for f in os.listdir(folder) if f.endswith(".wav")), reverse=True)[:100]
        return {"enabled": True, "files": [{"name": f, "size": os.path.getsize(os.path.join(folder, f))}
                                           for f in files]}

    # ---------------------------------------------------------------- вход в Яндекс Музыку
    def api_yandex_login(self, params):
        """Вход в Яндекс Музыку по коду. mode: music — только права Музыки (по умолчанию),
        music_login — плюс имя аккаунта по желанию, all — все права приложения, как раньше."""
        from utils import yandex_oauth as yo
        if self.yandex_login.get("state") == "waiting":
            self._yandex_cancel = True                     # новый вход отменяет предыдущий
            time.sleep(0.2)
        mode = params.get("mode") if params.get("mode") in yo.MODES else "music"
        try:
            code = yo.request_code(mode)
        except yo.OAuthError as e:
            hint = " Попробуйте «все права приложения»." if e.code == "invalid_scope" else ""
            self.yandex_login = {"state": "error", "message": f"Яндекс отклонил запрос: {e}.{hint}"}
            return self.yandex_login
        except Exception as e:
            self.yandex_login = {"state": "error", "message": f"Нет связи с Яндексом: {e}"}
            return self.yandex_login
        self._yandex_cancel = False
        self.yandex_login = {"state": "waiting", "url": code.get("verification_url", "https://ya.ru/device"),
                             "code": code.get("user_code"), "mode": yo.MODE_TITLES[mode]}

        def run():
            try:
                token = yo.wait_token(code, should_cancel=lambda: self._yandex_cancel)["access_token"]
                ok, text = yo.check_token(token)
                if not ok:
                    hint = " Попробуйте вход с правом «имя аккаунта»." if mode == "music" else ""
                    raise RuntimeError(text + hint)
                opts = self.core.plugin_options("plugin_yandex_music")
                if opts is None:
                    raise RuntimeError("плагин Яндекс Музыки не загружен")
                opts["token"] = token
                self.core.save_plugin_options("plugin_yandex_music", opts)
                try:
                    os.chmod(os.path.join(self.core.jaaOptionsPath, "plugin_yandex_music.json"), 0o600)
                except OSError:
                    pass
                self.restart_needed = True
                self.yandex_login = {"state": "done", "message": text}
                logger.warning(f"Яндекс Музыка: {text}, права: {yo.MODE_TITLES[mode]}")
            except yo.OAuthError as e:
                if e.code == "cancelled":
                    return
                self.yandex_login = {"state": "error", "message": str(e)}
            except Exception as e:
                self.yandex_login = {"state": "error", "message": str(e)}
            self.emit("yandex", self.yandex_login)

        threading.Thread(target=run, name="yandex-login", daemon=True).start()
        return self.yandex_login
