#!/usr/bin/env python3
"""Замер GigaEdge-LLM на приставке — без Русланы.

    python3 scripts/gigaedge_bench.py                     стандартный список фраз, ничего не выполняется в HA
    python3 scripts/gigaedge_bench.py --room Кухня "выключи свет и закрой жалюзи" "ярче"
    python3 scripts/gigaedge_bench.py --phrases my.txt     фразы из файла, по одной в строке
    python3 scripts/gigaedge_bench.py --execute            выполнять вызовы в Home Assistant по-настоящему

Берёт адрес и токен HA из options/plugin_homeassistant.json. Если llama-server Русланы (порт 8091) уже работает —
спрашивает его, иначе запускает свой models/gigaedge/llama-server на порту 8092 и мерит загрузку и память.
Пишет data/gigaedge_bench.json — пришлите его, если что-то не так.
"""
import argparse
import json
import os
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
# запустили системным python3 — перезапускаемся Python-ом Русланы (.venv), там есть requests и websockets
_VENV = os.path.join(ROOT, ".venv", "bin", "python")
if os.path.exists(_VENV) and os.path.realpath(sys.prefix) != os.path.realpath(os.path.join(ROOT, ".venv")):
    os.execv(_VENV, [_VENV] + sys.argv)
from utils import gigaedge as ge          # noqa: E402

PHRASES = [
    "включи свет",
    "выключи свет на кухне",
    "включи свет в гостиной и на кухне",
    "выключи весь свет",
    "сделай свет ярче",
    "поставь яркость пятьдесят процентов",
    "сделай свет красным",
    "сделай свет потеплее",
    "открой шторы наполовину",
    "закрой жалюзи",
    "какая температура в гостиной",
    "какая влажность",
    "поставь кондиционер на двадцать два градуса",
    "включи вентилятор на максимум",
    "сделай яркость торшера как у люстры",
    "выключи свет на кухне и закрой жалюзи на кухне",
    "горит ли свет в спальне",
    "включи сценарий спокойной ночи",
    "включи музыку",
    "расскажи анекдот",
]


def rss_mb(pid):
    try:
        with open(f"/proc/{pid}/status") as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) // 1024
    except OSError:
        return None


def load_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("phrases", nargs="*")
    ap.add_argument("--phrases", dest="file")
    ap.add_argument("--room", default="", help="зона HA, где «стоит» помощник")
    ap.add_argument("--persona", default="female/informal")
    ap.add_argument("--execute", action="store_true", help="выполнять вызовы в Home Assistant")
    ap.add_argument("--url", default="", help="адрес llama-server (по умолчанию 8091, иначе запустить свой)")
    ap.add_argument("--threads", type=int, default=3, help="потоки генерации")
    ap.add_argument("--threads-batch", type=int, default=4, help="потоки чтения промпта")
    ap.add_argument("--extra", default="", help="доп. аргументы llama-server")
    ap.add_argument("--own", action="store_true", help="свой llama-server (порт 8092), даже если работает сервер Русланы")
    ap.add_argument("--no-quick", action="store_true", help="ответ всегда формулирует модель (второй раунд)")
    a = ap.parse_args()

    ha_o = load_json(os.path.join(ROOT, "options", "plugin_homeassistant.json"))
    ge_o = load_json(os.path.join(ROOT, "options", "plugin_gigaedge.json"))
    if not ha_o.get("token"):
        sys.exit("Нет токена Home Assistant в options/plugin_homeassistant.json")
    phrases = a.phrases or ([ln.strip() for ln in open(a.file, encoding="utf-8") if ln.strip()] if a.file else PHRASES)
    report = {"time": time.strftime("%Y-%m-%d %H:%M:%S"), "room": a.room, "results": []}

    proc = None
    url = a.url or "http://127.0.0.1:8091"
    client = ge.LlamaClient(url, timeout=60)
    if a.own or not client.health():
        binp = ge_o.get("server_bin") or os.path.join(ROOT, "models", "gigaedge", "llama-server")
        model = ge_o.get("model_path") or os.path.join(ROOT, "models", "gigaedge", "function_calling.gguf")
        if not (os.path.isfile(binp) and os.path.isfile(model)):
            sys.exit("Нет models/gigaedge/llama-server или модели — запустите scripts/rk3528/get_gigaedge.sh")
        url = "http://127.0.0.1:8092"
        args = [binp, "-m", model, "--host", "127.0.0.1", "--port", "8092", "-c", "3072", "-t", str(a.threads),
                "-tb", str(a.threads_batch), "-b", "128", "-ub", "128", "-np", "1", "-fa", "on", "--swa-full", "--special", "--cache-ram", "256",
                "--no-webui", "--temp", "0"] + a.extra.split()
        print("Запускаю:", " ".join(args))
        t0 = time.time()
        log = open(os.path.join("/tmp", "gigaedge-bench-server.log"), "w")
        proc = subprocess.Popen(args, stdout=log, stderr=subprocess.STDOUT)
        client = ge.LlamaClient(url, timeout=60)
        while not client.health():
            if proc.poll() is not None:
                sys.exit("llama-server завершился — см. /tmp/gigaedge-bench-server.log")
            time.sleep(0.3)
        report["load_sec"] = round(time.time() - t0, 2)
        print(f"Модель загружена за {report['load_sec']} с, память {rss_mb(proc.pid)} МБ")
        with open("/tmp/gigaedge-bench-server.log", errors="replace") as f:
            for ln in f:
                if any(k in ln for k in ("system_info", "n_threads", "NEON", "CPU_REPACK", "DOTPROD")):
                    print("  " + ln.strip()[:300])
                    report.setdefault("system_info", []).append(ln.strip())
    try:
        ha = ge.HaRest(ha_o.get("url"), ha_o.get("token"))
        house = ha.load_house(ge.House(), exclude=ge_o.get("exclude") or [],
                              scenario_prefix=ge_o.get("scenario_prefix", "Сценарий"),
                              with_area_only=bool(ge_o.get("with_area_only")),
                              assist_only=bool(ge_o.get("assist_only", True)), rename=ge_o.get("rename") or [])
        print(f"\nДом глазами модели ({len(house.devices)} устройств, {len(house.text)} знаков; {house.source}):\n{house.text}")
        for i in house.issues:
            print("  пропущено:", i)
        report.update(devices=len(house.devices), scene=house.text, issues=house.issues)
        system = ge.system_prompt(a.persona, a.room)
        assistant = ge.Assistant(client)
        t0 = time.time()
        r = client.complete(ge.render_prefix(system, house.text), warm=True)
        report["warm"] = {"sec": round(time.time() - t0, 2), "tokens": r.get("prompt_n")}
        print(f"\nПрогрев (система + дом, {r.get('prompt_n')} токенов): {time.time() - t0:.2f} с")
        ex = ge.Executor(house, ha, dry_run=not a.execute)
        print("\n" + ("ВЫПОЛНЯЮ в Home Assistant" if a.execute else "Без выполнения в Home Assistant (--execute — выполнять)"))
        totals = []
        for q in phrases:
            turn = assistant.ask(q, system, house, ex, use_history=False, quick=not a.no_quick, persona=a.persona,
                                 room=a.room)
            d = turn.as_dict()
            report["results"].append(d)
            totals.append(d["total_ms"])
            print(f"\n«{q}» — {d['total_ms'] / 1000:.2f} с (модель {d['llm_ms'] / 1000:.2f} с)")
            for x in d["log"]:
                if "call" in x:
                    print(f"   {'+ Руслана' if x.get('added') else 'вызов '}  {x['call'].replace(ge.CALL, '')}  [{x['entity']}]  -> {x['result']}"
                          f"  (на {x.get('ms', 0) / 1000:.1f} с)")
                else:
                    print(f"   модель промпт {x['prompt_tokens']} ток. / {x['prompt_ms'] or 0:.0f} мс, "
                          f"ответ {x['gen_tokens']} ток. / {x['gen_ms'] or 0:.0f} мс")
            print(f"   ответ  «{d['reply']}»" + (" (быстрый)" if d["quick"] else "")
                  + (" (ждёт ответа)" if d["await_user"] else "") + (f"  (ошибка: {d['error']})" if d["error"] else ""))
        if totals:
            totals.sort()
            print(f"\nИтого {len(totals)} фраз: медиана {totals[len(totals) // 2] / 1000:.2f} с, "
                  f"худшая {totals[-1] / 1000:.2f} с")
        if proc is not None:
            report["rss_mb"] = rss_mb(proc.pid)
            print(f"Память llama-server: {report['rss_mb']} МБ")
    finally:
        if proc is not None:
            proc.terminate()
    os.makedirs(os.path.join(ROOT, "data"), exist_ok=True)
    out = os.path.join(ROOT, "data", "gigaedge_bench.json")
    with open(out, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=1)
    print("Отчёт:", out)


if __name__ == "__main__":
    main()
