#!/usr/bin/env python3
"""Замер распознавания речи: Vosk (как сейчас у Русланы) против TinyASR и GigaAM v4 — на ваших записях.

    python3 scripts/asr_bench.py --prepare     собрать data/asr_refs.tsv: записи и их правильный текст
    python3 scripts/asr_bench.py               замер: Vosk и TinyASR (если стоит: scripts/rk3528/get_tinyasr.sh)
    python3 scripts/asr_bench.py --limit 40    только 40 записей (быстрее)
    python3 scripts/asr_bench.py --tiny "tinyasr,tinyasr:1,tinyasr@4"
                                               варианты TinyASR: «:N» — ширина луча (1 — жадный, быстрее),
                                               «@N» — потоков (по умолчанию 2), «!» — без экономного режима
    python3 scripts/asr_bench.py --models v4_rnnt_int8   добавить GigaAM (scripts/rk3528/get_gigaam.sh)
    python3 scripts/asr_bench.py --threads 4   потоков для GigaAM (Vosk — как в настройках Русланы)

Записи:
  * data/voices/<имя>/*_NN.wav — записанные `speaker_bench.py --record`: текст известен (фраза номер NN);
  * сохранённые фразы с клиентов (настройка «Сохранять фразы в WAV», папка dump_audio) — речь издалека,
    как в жизни. Правильного текста у них нет: --prepare подставляет то, что услышал Vosk, и помечает
    строку «нет» в третьем столбце. Откройте data/asr_refs.tsv, исправьте текст, где Vosk ошибся
    (послушать фразу можно в веб-интерфейсе: «Журнал» → «Записи фраз»), и поставьте «да».
    Ошибки (WER) считаются только по строкам «да»; по остальным показывается, где модели расходятся.

Каждая модель работает в своём процессе: Vosk — в окружении Русланы (.venv), GigaAM — в окружении
из scripts/rk3528/get_gigaam.sh. Так честно мерится память каждой. Отчёт: data/asr_bench.json.
"""
import argparse
import glob
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import wave

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REFS = os.path.join(ROOT, "data", "asr_refs.tsv")
REPORT = os.path.join(ROOT, "data", "asr_bench.json")
RUSLANA_PY = os.environ.get("RUSLANA_PY") or os.path.join(ROOT, ".venv", "bin", "python")
GIGAAM_PY = os.environ.get("GIGAAM_PY") or os.path.expanduser("~/.cache/ruslana-gigaam/venv/bin/python")
GIGAAM_DIR = os.path.join(ROOT, "models", "gigaam")

# фразы speaker_bench.py --record (номер файла *_NN.wav -> текст)
PROMPTS = ["включи свет", "который час", "включи радио", "какая погода завтра", "стоп",
           "поставь таймер на пять минут", "выключи музыку на кухне", "расскажи анекдот",
           "сделай погромче", "включи мою волну", "почему небо голубое, а закат бывает красным",
           "напомни мне завтра утром купить хлеб и молоко",
           "расскажи, какая погода будет в выходные и стоит ли брать зонт",
           "включи на кухне свет, а в спальне закрой шторы"]


# ---------------------------------------------------------------- текст и ошибки
def norm(text: str) -> list:
    text = text.lower().replace("ё", "е")
    text = re.sub(r"[^\w\s]", " ", text)
    return text.split()


def edit_distance(a: list, b: list) -> int:
    prev = list(range(len(b) + 1))
    for i, x in enumerate(a, 1):
        cur = [i]
        for j, y in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (x != y)))
        prev = cur
    return prev[-1]


def read_wav(path):
    with wave.open(path, "rb") as w:
        if w.getframerate() != 16000 or w.getsampwidth() != 2:
            raise ValueError("нужен WAV 16 кГц, 16 бит")
        pcm = w.readframes(w.getnframes())
        ch = w.getnchannels()
    if ch > 1:                                       # первый канал
        import array
        a = array.array("h", pcm)
        pcm = a[::ch].tobytes()
    return pcm


# ---------------------------------------------------------------- --prepare
def load_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def prepare(args):
    rows = {}
    if os.path.exists(REFS):
        for line in open(REFS, encoding="utf-8"):
            parts = line.rstrip("\n").split("\t")
            if len(parts) >= 2 and not line.startswith("#"):
                rows[parts[0]] = (parts[1], parts[2] if len(parts) > 2 else "нет")
    added = 0
    voices = sorted(glob.glob(os.path.join(ROOT, "data", "voices", "*", "*.wav")))
    for path in voices:
        rel = os.path.relpath(path, ROOT)
        m = re.fullmatch(r"\d{8}-\d{6}_(\d{2})\.wav", os.path.basename(path))   # speaker_bench.py --record
        if m and rel not in rows and 1 <= int(m.group(1)) <= len(PROMPTS):
            rows[rel] = (PROMPTS[int(m.group(1)) - 1], "да")
            added += 1
    opts = load_json(os.path.join(ROOT, "options", "rooms.json"))
    folder = args.dumps or opts.get("dump_audio") or ""
    if folder and not os.path.isabs(folder):
        folder = os.path.join(ROOT, folder)
    dumps = sorted(glob.glob(os.path.join(folder, "*.wav"))) if folder else []
    # фразы с клиентов, перенесённые в data/voices командой speaker_bench.py --collect, — тоже сюда
    for path in dumps + voices:
        rel = os.path.relpath(path, ROOT)
        if rel in rows:
            continue
        m = re.match(r"\d{8}-\d{6}_[^_]+_\d+_(.*)\.wav$", os.path.basename(path))
        heard = (m.group(1) if m else "").replace("_", " ").strip()
        if not heard or heard == "тишина":
            continue
        rows[rel] = (heard, "нет")
        added += 1
    # текст из имени файла обрезан до 40 знаков — подставляем полный, распознав запись Vosk.
    # Так же чиним строки, где текст всё ещё совпадает с обрезком из имени (их не правили вручную).
    def from_name(rel):
        m = re.match(r"\d{8}-\d{6}_[^_]+_\d+_(.*)\.wav$", os.path.basename(rel))
        return (m.group(1) if m else "").replace("_", " ").strip()
    todo = [rel for rel, (text, ok) in rows.items() if from_name(rel) and text == from_name(rel)]
    if todo:
        print(f"Распознаю Vosk {len(todo)} записей, чтобы подставить полный текст (в имени файла он обрезан)…")
        full = run_worker("vosk", RUSLANA_PY, todo, args)
        if full:
            fixed = 0
            for res in full["results"]:
                text = res["texts"].get("raw", "").strip()
                old, ok = rows[res["file"]]
                if text and text != old:
                    rows[res["file"]] = (text, "нет")      # текст изменился — проверьте заново
                    fixed += 1
            print(f"Полный текст подставлен в {fixed} строк (они помечены «нет»)")
        else:
            print("Не удалось распознать Vosk — оставляю текст из имён файлов (он обрезан до 40 знаков!)")
    os.makedirs(os.path.dirname(REFS), exist_ok=True)
    with open(REFS, "w", encoding="utf-8") as f:
        f.write("# запись<TAB>что сказано на самом деле<TAB>проверено: да/нет\n")
        f.write("# Исправьте текст, где он неверный, и поставьте «да». Строку можно удалить.\n")
        for rel, (text, ok) in rows.items():
            f.write(f"{rel}\t{text}\t{ok}\n")
    checked = sum(1 for _, ok in rows.values() if ok == "да")
    print(f"{REFS}: {len(rows)} записей (новых {added}), проверенных {checked}")
    if not folder:
        print("Папка сохранённых фраз не задана: включите «Сохранять фразы в WAV» в настройках сервера "
              "или укажите --dumps <папка>")
    elif not dumps:
        print(f"В {folder} нет записей фраз")
    print("Откройте файл, исправьте текст у строк «нет» и поставьте «да» — тогда по ним посчитаются ошибки.")


# ---------------------------------------------------------------- рабочие процессы
def rss_mb():
    try:
        for line in open("/proc/self/status"):
            if line.startswith("VmRSS:"):
                return int(line.split()[1]) // 1024
    except OSError:
        return None


def worker(args):
    files = json.load(open(args.worker_files, encoding="utf-8"))
    out = {"engine": args.worker, "rss_start": rss_mb(), "results": []}
    t0 = time.time()
    if args.worker.startswith("tinyasr"):
        sys.path.insert(0, ROOT)
        from utils.tinyasr_backend import TinyAsrBackend
        spec = args.worker[len("tinyasr"):]
        beam = int(re.search(r":(\d+)", spec).group(1)) if ":" in spec else 4
        threads = int(re.search(r"@(\d+)", spec).group(1)) if "@" in spec else 2
        out["rss_imports"] = rss_mb()
        backend = TinyAsrBackend(threads=threads, beam=beam, low_cpu="!" not in spec)
        opts = load_json(os.path.join(ROOT, "options", "core.json"))
        backend.set_context(str(opts.get("voiceAssNames") or "руслана").split("|")[0].capitalize())
        out["model"] = f"{backend.model_file}, луч {beam}"
        out["threads"] = threads

        def run(pcm):
            s = backend.session(endpointing=False)
            t = time.time()
            step = 3200                                  # 0,1 с — как приходит с клиента
            for i in range(0, len(pcm), step):
                s.accept(pcm[i:i + step])
            t_end = time.time()
            text = s.finish()
            return {"raw": text, "punct": s.raw}, time.time() - t, time.time() - t_end
    elif args.worker == "vosk":
        sys.path.insert(0, ROOT)
        from utils.asr_backends import SherpaBackend
        opts = load_json(os.path.join(ROOT, "options", "rooms.json"))
        model = opts.get("sherpa_model", "model-sherpa")
        if not os.path.isabs(model):
            model = os.path.join(ROOT, model)
        backend = SherpaBackend(model, args.vosk_threads or int(opts.get("asr_threads", 2)))
        out["model"] = os.path.basename(os.path.realpath(model))
        out["threads"] = args.vosk_threads or int(opts.get("asr_threads", 2))

        def run(pcm):
            s = backend.session(endpointing=False)
            t = time.time()
            step = 3200                                  # 0,1 с — как приходит с клиента
            for i in range(0, len(pcm), step):
                s.accept(pcm[i:i + step])
            t_end = time.time()
            text = s.finish()
            return {"raw": text}, time.time() - t, time.time() - t_end
    else:
        import numpy as np
        from gigaam.onnx_utils import infer_onnx, load_onnx
        name = args.worker                                 # v4_rnnt_int8 / v4_ctc_int8 / ..._fp32
        folder = os.path.join(GIGAAM_DIR, name)
        version = name.rsplit("_", 1)[0]
        import logging
        logging.disable(logging.WARNING)
        out["rss_imports"] = rss_mb()
        sessions, cfg = load_onnx(folder, version, "CPUExecutionProvider", num_threads=args.threads)
        out["model"] = name
        out["threads"] = args.threads
        lang = ["ru"]

        def run(pcm):
            audio = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0
            t = time.time()
            try:
                res = infer_onnx([audio], cfg, sessions, batch_size=1, progress=False, language=lang[0])
            except Exception:
                if lang[0] is None:
                    raise
                lang[0] = None                             # модель без выбора языка
                res = infer_onnx([audio], cfg, sessions, batch_size=1, progress=False)
            dt = time.time() - t
            texts = {k: v[0] for k, v in res.items()} if isinstance(res, dict) else {"raw": res[0]}
            return texts, dt, dt                           # не потоковая: весь расчёт — после конца фразы
    out["load_sec"] = round(time.time() - t0, 2)
    out["rss_loaded"] = rss_mb()
    if files:                                              # прогрев: первый вызов всегда медленнее
        run(read_wav(os.path.join(ROOT, files[0])))
    peak = out["rss_loaded"] or 0
    for rel in files:
        pcm = read_wav(os.path.join(ROOT, rel))
        texts, total, after = run(pcm)
        out["results"].append({"file": rel, "sec": round(len(pcm) / 32000, 2), "texts": texts,
                               "total": round(total, 3), "after_end": round(after, 3)})
        peak = max(peak, rss_mb() or 0)
    out["rss_peak"] = peak
    json.dump(out, sys.stdout, ensure_ascii=False)


def run_worker(name, py, files, args):
    if not (os.path.exists(py) or shutil.which(py)):
        print(f"{name}: нет {py}, пропускаю")
        return None
    tmp = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8")
    json.dump(files, tmp, ensure_ascii=False)
    tmp.close()
    try:
        cmd = [py, os.path.abspath(__file__), "--worker", name, "--worker-files", tmp.name,
               "--threads", str(args.threads)] + (["--vosk-threads", str(args.vosk_threads)] if args.vosk_threads else [])
        p = subprocess.run(cmd, capture_output=True, text=True)
    finally:
        os.unlink(tmp.name)
    if p.returncode != 0:
        print(f"{name}: ошибка\n{p.stderr[-2000:]}")
        return None
    return json.loads(p.stdout[p.stdout.index("{"):])


# ---------------------------------------------------------------- замер
def bench(args):
    if not os.path.exists(REFS):
        sys.exit("Сначала: python3 scripts/asr_bench.py --prepare")
    rows = []
    for line in open(REFS, encoding="utf-8"):
        parts = line.rstrip("\n").split("\t")
        if len(parts) >= 2 and not line.startswith("#") and os.path.exists(os.path.join(ROOT, parts[0])):
            rows.append((parts[0], parts[1], (parts[2] if len(parts) > 2 else "нет").strip() == "да"))
    if args.limit:
        rows = rows[:args.limit]
    if not rows:
        sys.exit(f"В {REFS} нет записей, которые есть на диске")
    engines = [("vosk", RUSLANA_PY)]
    tiny_ok = os.path.isfile(os.path.join(ROOT, "model-tinyasr", "libtinyasr.so"))
    for name in [n.strip() for n in args.tiny.split(",") if n.strip()]:
        if not tiny_ok:
            print("Нет TinyASR (model-tinyasr/libtinyasr.so) — запустите scripts/rk3528/get_tinyasr.sh; пропускаю")
            break
        engines.append((name, RUSLANA_PY))
    for name in args.models.split(","):
        name = name.strip()
        if not name:
            continue
        if not os.path.isfile(os.path.join(GIGAAM_DIR, name, "DONE")):
            print(f"Нет {name} в models/gigaam — запустите scripts/rk3528/get_gigaam.sh; пропускаю")
            continue
        engines.append((name, GIGAAM_PY))
    files = [r[0] for r in rows]
    results = {}
    total_audio = sum(len(read_wav(os.path.join(ROOT, f))) / 32000 for f in files)
    print(f"{len(rows)} записей, {total_audio:.0f} с речи, проверенных {sum(r[2] for r in rows)}\n")
    for name, py in engines:
        print(f"{name}: распознаю…", flush=True)
        r = run_worker(name, py, files, args)
        if r is not None:
            results[name] = r
    if not results:
        sys.exit("Ни одна модель не отработала")

    # ---- сводка
    print("\n" + "=" * 100)
    head = f"{'модель':<18}{'ошибок (WER)':>14}{'фраз без ошибок':>17}{'после конца фразы':>19}" \
           f"{'на 1 с речи':>13}{'загрузка':>10}{'память':>9}"
    print(head)
    summary = {}
    for name, r in results.items():
        errs = words = exact = checked = 0
        for row, res in zip(rows, r["results"]):
            if not row[2]:
                continue
            ref, hyp = norm(row[1]), norm(res["texts"].get("raw", ""))
            e = edit_distance(ref, hyp)
            errs, words, exact, checked = errs + e, words + len(ref), exact + (e == 0), checked + 1
        after = sorted(x["after_end"] for x in r["results"])
        per_sec = sum(x["total"] for x in r["results"]) / max(1e-9, sum(x["sec"] for x in r["results"]))
        mem = (r.get("rss_peak") or 0) - (r.get("rss_imports") or r.get("rss_start") or 0)
        wer = 100 * errs / words if words else None
        summary[name] = {"wer": wer, "exact": exact, "checked": checked, "after_median": after[len(after) // 2],
                         "after_max": after[-1], "rtf": per_sec, "load": r["load_sec"], "mem_mb": mem,
                         "threads": r.get("threads"), "model": r.get("model")}
        wer_s = f"{wer:.1f}%" if wer is not None else "—"
        exact_s = f"{exact}/{checked}" if checked else "—"
        after_s = f"{after[len(after) // 2]:.2f} с"
        print(f"{name:<18}{wer_s:>14}{exact_s:>17}{after_s:>19}{per_sec:>11.2f} с{r['load_sec']:>8.1f} с{mem:>7} МБ")
    print("\n«после конца фразы» — медиана задержки текста после того, как человек договорил (у Vosk почти всё "
          "считается по ходу речи);\n«на 1 с речи» — сколько секунд счёта на секунду звука; «память» — сколько "
          "добавила модель (без PyTorch и прочих библиотек).")

    # ---- где расходятся
    names = list(results)
    print("\n" + "=" * 100 + "\nГде модели расходятся (✓ — совпало с проверенным текстом):\n")
    diffs = 0
    for i, row in enumerate(rows):
        hyps = {n: results[n]["results"][i]["texts"].get("raw", "") for n in names}
        if len({" ".join(norm(h)) for h in hyps.values()}) == 1 and not (row[2] and norm(row[1]) != norm(hyps[names[0]])):
            continue
        diffs += 1
        if diffs > args.show:
            continue
        mark = "проверено" if row[2] else "не проверено"
        print(f"{row[0]}  ({mark}: «{row[1]}»)")
        for n in names:
            ok = " ✓" if row[2] and norm(hyps[n]) == norm(row[1]) else ""
            print(f"    {n:<16} «{hyps[n]}»{ok}")
            e2e = results[n]["results"][i]["texts"].get("e2e")
            if e2e:
                print(f"    {'':<14} e2e: «{e2e}»")
    if diffs > args.show:
        print(f"… и ещё {diffs - args.show} (всё — в {REPORT})")
    print(f"\nРасхождений: {diffs} из {len(rows)}")

    os.makedirs(os.path.dirname(REPORT), exist_ok=True)
    with open(REPORT, "w", encoding="utf-8") as f:
        json.dump({"time": time.strftime("%Y-%m-%d %H:%M:%S"), "summary": summary,
                   "rows": [{"file": r[0], "ref": r[1], "checked": r[2],
                             **{n: results[n]["results"][i] for n in names}} for i, r in enumerate(rows)],
                   "engines": {n: {k: v for k, v in r.items() if k != "results"} for n, r in results.items()}},
                  f, ensure_ascii=False, indent=1)
    print(f"Отчёт: {REPORT}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--prepare", action="store_true", help="собрать data/asr_refs.tsv")
    ap.add_argument("--dumps", default="", help="папка сохранённых фраз (по умолчанию — из настроек сервера)")
    ap.add_argument("--models", default="",
                    help="какие GigaAM сравнивать (папки в models/gigaam), через запятую: v4_rnnt_int8,v4_ctc_int8")
    ap.add_argument("--tiny", default="tinyasr,tinyasr:1",
                    help="варианты TinyASR через запятую: tinyasr[:луч][@потоков][!] (по умолчанию луч 4 и 1)")
    ap.add_argument("--threads", type=int, default=4, help="потоков для GigaAM")
    ap.add_argument("--vosk-threads", type=int, default=0, help="потоков для Vosk (по умолчанию — из настроек)")
    ap.add_argument("--limit", type=int, default=0, help="не больше стольких записей")
    ap.add_argument("--show", type=int, default=40, help="сколько расхождений показать")
    ap.add_argument("--worker", help=argparse.SUPPRESS)
    ap.add_argument("--worker-files", help=argparse.SUPPRESS)
    a = ap.parse_args()
    if a.worker:
        worker(a)
    elif a.prepare:
        prepare(a)
    else:
        bench(a)


if __name__ == "__main__":
    main()
