#!/usr/bin/env python3
"""Узнавание по голосу: замер на своей приставке и своих голосах перед тем, как включать его в Руслане.

Что считает для каждой модели (CAM++ из sherpa-onnx; файлы — scripts/rk3528/get_speaker_model.sh):
  - память и время загрузки модели, время на одну фразу;
  - как ошибка зависит от длины фразы: из каждой записи берутся первые 0,5 / 0,8 / 1 / 1,5 / 2 / 3 с речи,
    и для каждой длины — доля правильно узнанных (из всех людей), EER (равная доля ложных «чужих» и «своих»)
    и порог сходства, при котором чужой голос почти никогда не примется за своего;
  - советует минимальную длительность речи и пороги для Русланы.

Как собрать записи (5–15 фраз на человека; лучше разные — короткие команды и пара длинных вопросов, 3–5 с):
  1. Веб-интерфейс → Настройки → комнаты: «Сохранять фразы» (dump_audio), например data/dump; перезапуск.
  2. Человек говорит фразы своему обычному клиенту (ESP32, браузеру), как обычно.
  3. Разложить записи по людям — всё, что накопилось в папке, переносится в папку этого человека:
        .venv/bin/python scripts/speaker_bench.py --collect Ксения
     и так для каждого (между людьми — по команде --collect).
  4. Замер:  .venv/bin/python scripts/speaker_bench.py
     (папка с записями — data/voices/<имя>/*.wav; можно указать другую: --voices ПАПКА)

Или целиком на ноутбуке/компьютере (Windows, Linux, macOS) с его микрофоном:
     pip install sherpa-onnx numpy sounddevice
     python scripts/speaker_bench.py --record Ксения       (и так для каждого: 14 фраз с подсказками)
     python scripts/speaker_bench.py
  Модели — из get_speaker_model.sh, или скачать два файла .onnx (адреса там же) в models/speaker/.
  Память и скорость тогда — ноутбука, а не приставки; качество узнавания — для этого микрофона.

Отчёт сохраняется в data/voices/bench.json — пришлите его вместе с выводом.
"""

import argparse
import glob
import json
import os
import shutil
import sys
import time
import wave

import numpy as np

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MODELS = os.path.join(REPO, "models", "speaker")
DEFAULT_MODELS = ["3dspeaker_speech_campplus_sv_zh_en_16k-common_advanced.onnx",
                  "3dspeaker_speech_campplus_sv_en_voxceleb_16k.onnx"]
LENGTHS = [0.5, 0.8, 1.0, 1.5, 2.0, 3.0]          # секунд речи от начала фразы; плюс «вся фраза»
GOAL_ACC = 0.95                                     # минимальная длительность: доля узнанных не ниже…
GOAL_EER = 0.05                                     # …и EER не выше


def rss_mb():
    try:
        with open("/proc/self/status") as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) / 1024
    except OSError:
        pass
    return 0.0


def read_wav(path):
    with wave.open(path) as w:
        if w.getsampwidth() != 2:
            raise ValueError("нужен 16-битный WAV")
        rate, ch = w.getframerate(), w.getnchannels()
        a = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype(np.float32) / 32768.0
    if ch > 1:
        a = a.reshape(-1, ch).mean(axis=1)
    return a, rate


def speech_only(a, rate):
    """Обрезать тишину в начале и в конце (по уровню, кадры 20 мс): длина фразы — это длина речи."""
    n = int(rate * 0.02)
    if len(a) < n * 5:
        return a
    frames = a[: len(a) // n * n].reshape(-1, n)
    level = np.sqrt((frames ** 2).mean(axis=1) + 1e-12)
    floor = np.percentile(level, 10)
    loud = np.where(level > max(floor * 3.0, 0.003))[0]
    if not len(loud):
        return a
    start, end = max(0, loud[0] - 3), min(len(frames), loud[-1] + 4)   # 60–80 мс запаса
    return a[start * n: end * n]


def collect(name, voices):
    try:
        opts = json.load(open(os.path.join(REPO, "options", "rooms.json"), encoding="utf-8"))
    except (OSError, ValueError):
        opts = {}
    dump = opts.get("dump_audio") or ""
    if not dump:
        sys.exit("Сохранение фраз выключено: веб-интерфейс → Настройки → комнаты → «Сохранять фразы» (dump_audio)")
    dump = dump if os.path.isabs(dump) else os.path.join(REPO, dump)
    files = sorted(glob.glob(os.path.join(dump, "*.wav")))
    if not files:
        sys.exit(f"В {dump} нет записей — пусть {name} скажет несколько фраз своему клиенту")
    dst = os.path.join(voices, name)
    os.makedirs(dst, exist_ok=True)
    for f in files:
        shutil.move(f, os.path.join(dst, os.path.basename(f)))
    total = len(glob.glob(os.path.join(dst, "*.wav")))
    print(f"{name}: перенесено {len(files)} записей, всего {total} ({dst})")
    if total < 5:
        print("  Мало: для замера нужно хотя бы 5 фраз на человека, лучше 10–15")


PROMPTS = [  # (текст, секунд записи): короткие команды, как обычно, и несколько длинных фраз
    ("включи свет", 3), ("который час", 3), ("включи радио", 3), ("какая погода завтра", 3), ("стоп", 2),
    ("поставь таймер на пять минут", 4), ("выключи музыку на кухне", 4), ("расскажи анекдот", 3),
    ("сделай погромче", 3), ("включи мою волну", 3),
    ("почему небо голубое, а закат бывает красным", 6), ("напомни мне завтра утром купить хлеб и молоко", 6),
    ("расскажи, какая погода будет в выходные и стоит ли брать зонт", 7),
    ("включи на кухне свет, а в спальне закрой шторы", 6)]


def record(name, voices, device):
    try:
        import sounddevice as sd
    except ImportError:
        sys.exit("Нужен sounddevice: pip install sounddevice")
    if device == "list":
        print(sd.query_devices())
        return
    dev = int(device) if device and device.isdigit() else (device or None)
    dst = os.path.join(voices, name)
    os.makedirs(dst, exist_ok=True)
    print(f"Запись голоса: {name}. Микрофон: {sd.query_devices(dev, 'input')['name']}")
    print("Говорите обычно, с того места, откуда будете говорить с Русланой. Enter — запись, «п» + Enter — пропустить.\n")
    for i, (text, sec) in enumerate(PROMPTS, 1):
        if input(f"{i:2}/{len(PROMPTS)}  «{text}»  [Enter] ").strip().lower().startswith("п"):
            continue
        a = sd.rec(int(sec * 16000), samplerate=16000, channels=1, dtype="int16", device=dev)
        for left in range(sec, 0, -1):
            print(f"\r    говорите… {left} ", end="", flush=True)
            time.sleep(1)
        sd.wait()
        peak = int(np.abs(a).max())
        path = os.path.join(dst, f"{time.strftime('%Y%m%d-%H%M%S')}_{i:02}.wav")
        with wave.open(path, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(16000)
            w.writeframes(a.tobytes())
        note = "  — очень тихо, ближе к микрофону?" if peak < 1500 else ("  — перегруз" if peak >= 32000 else "")
        print(f"\r    записано ({os.path.basename(path)}, пик {peak}){note}")
    print(f"\nГотово: {len(glob.glob(os.path.join(dst, '*.wav')))} записей в {dst}")


def cosine_matrix(test, enroll):
    return test @ enroll.T            # векторы уже нормированы


def eer(target, nontarget):
    """EER и порог, при котором доли ошибок «свой отвергнут» и «чужой принят» равны."""
    if not len(target) or not len(nontarget):
        return float("nan"), float("nan")
    thr = np.sort(np.concatenate([target, nontarget]))
    frr = np.array([(target < t).mean() for t in thr])
    far = np.array([(nontarget >= t).mean() for t in thr])
    i = int(np.argmin(np.abs(frr - far)))
    return float((frr[i] + far[i]) / 2), float(thr[i])


def far_threshold(nontarget, far=0.01):
    """Порог, выше которого чужой голос принимается не чаще far."""
    if not len(nontarget):
        return float("nan")
    return float(np.quantile(nontarget, 1 - far))


def bench_model(path, people, threads):
    import sherpa_onnx

    r0 = rss_mb()
    t0 = time.time()
    ex = sherpa_onnx.SpeakerEmbeddingExtractor(
        sherpa_onnx.SpeakerEmbeddingExtractorConfig(model=path, num_threads=threads, debug=False, provider="cpu"))
    load_s, r1 = time.time() - t0, rss_mb()

    spent, audio_s = 0.0, 0.0

    def embed(a, rate):
        nonlocal spent, audio_s
        s = ex.create_stream()
        s.accept_waveform(sample_rate=rate, waveform=a)
        s.input_finished()
        if not ex.is_ready(s):
            return None
        t = time.time()
        v = np.array(ex.compute(s), dtype=np.float32)
        spent += time.time() - t
        audio_s += len(a) / rate
        return v / (np.linalg.norm(v) + 1e-9)

    # вектор всей фразы (для «знакомства») и её начала каждой длины (для проверки)
    rows = []          # (человек, № записи, {длина: вектор})
    for person, files in people.items():
        for i, (a, rate, _name) in enumerate(files):
            dur = len(a) / rate
            vecs = {"full": embed(a, rate)}
            for L in LENGTHS:
                if dur >= L + 0.05:
                    vecs[L] = embed(a[: int(L * rate)], rate)
            rows.append((person, i, dur, vecs))
    r2 = rss_mb()

    names = sorted(people)
    result = {"model": os.path.basename(path), "dim": ex.dim, "load_s": round(load_s, 2),
              "rss_model_mb": round(r1 - r0, 1), "rss_peak_mb": round(r2, 1),
              "ms_per_audio_s": round(spent / max(audio_s, 1e-9) * 1000, 1), "threads": threads, "lengths": {}}
    for L in LENGTHS + ["full"]:
        correct = total = 0
        target, nontarget = [], []
        for person, i, _dur, vecs in rows:
            v = vecs.get(L)
            if v is None:
                continue
            # «знакомство»: среднее по ВСЕМ ДРУГИМ фразам каждого человека (эта фраза в профиль не входит)
            cents = []
            for p in names:
                ref = [vv["full"] for pp, j, _, vv in rows if pp == p and not (pp == person and j == i)
                       and vv["full"] is not None]
                if not ref:
                    cents = None
                    break
                c = np.mean(ref, axis=0)
                cents.append(c / (np.linalg.norm(c) + 1e-9))
            if cents is None:
                continue
            sc = cosine_matrix(v[None, :], np.array(cents))[0]
            total += 1
            correct += names[int(np.argmax(sc))] == person
            for p, s in zip(names, sc):
                (target if p == person else nontarget).append(float(s))
        if not total:
            continue
        e, thr = eer(np.array(target), np.array(nontarget))
        result["lengths"][str(L)] = {
            "tests": total, "accuracy": round(correct / total, 3), "eer": round(e, 3), "eer_threshold": round(thr, 3),
            "far1_threshold": round(far_threshold(np.array(nontarget), 0.01), 3),
            "target_mean": round(float(np.mean(target)), 3), "nontarget_mean": round(float(np.mean(nontarget)), 3),
            "nontarget_max": round(float(np.max(nontarget)), 3)}
    # подозрительные записи: на всей фразе ближе к чужому профилю, чем к своему (или почти) — чужой голос,
    # телевизор, сама Руслана, шум; они портят и профиль, и замер
    odd = []
    for person, i, dur, vecs in rows:
        v = vecs.get("full")
        if v is None:
            continue
        sc = {}
        for p in names:
            ref = [vv["full"] for pp, j, _, vv in rows if pp == p and not (pp == person and j == i) and vv["full"] is not None]
            if ref:
                c = np.mean(ref, axis=0)
                sc[p] = float(v @ (c / (np.linalg.norm(c) + 1e-9)))
        if person in sc and len(sc) > 1:
            other = max(s for p, s in sc.items() if p != person)
            odd.append((sc[person] - other, person, people[person][i][2], round(sc[person], 2), round(other, 2), round(dur, 1)))
    odd.sort()
    result["suspicious"] = [{"person": p, "file": f, "own": o, "other": t, "speech_s": d}
                            for m, p, f, o, t, d in odd[:12] if m < 0.12]
    # минимальная длительность: самая короткая, начиная с которой цель держится и дальше
    min_len = None
    for L in reversed(LENGTHS):
        m = result["lengths"].get(str(L))
        if not m or m["tests"] < 4:
            continue                       # такой длины в записях нет (все фразы короче)
        if m["accuracy"] >= GOAL_ACC and m["eer"] <= GOAL_EER:
            min_len = L
        else:
            break
    result["min_speech_s"] = min_len
    ref = result["lengths"].get(str(min_len)) if min_len else result["lengths"].get("full")
    if ref:
        result["suggest_threshold"] = round(max(ref["eer_threshold"], ref["far1_threshold"]), 2)
    return result


def main():
    ap = argparse.ArgumentParser(description="Замер узнавания по голосу (sherpa-onnx, CAM++)")
    ap.add_argument("--voices", default=os.path.join(REPO, "data", "voices"), help="папка: <имя>/*.wav")
    ap.add_argument("--collect", metavar="ИМЯ", help="перенести сохранённые фразы в папку этого человека")
    ap.add_argument("--record", metavar="ИМЯ", help="записать фразы этого человека с микрофона компьютера")
    ap.add_argument("--device", help="микрофон для --record: номер или часть имени; list — список")
    ap.add_argument("--model", action="append", help="файл модели (можно несколько); по умолчанию обе CAM++")
    ap.add_argument("--threads", type=int, default=1)
    a = ap.parse_args()
    if a.collect:
        collect(a.collect, a.voices)
        return
    if a.record or a.device == "list":
        record(a.record or "", a.voices, a.device)
        return

    people = {}
    for d in sorted(glob.glob(os.path.join(a.voices, "*"))):
        if not os.path.isdir(d):
            continue
        recs = []
        for f in sorted(glob.glob(os.path.join(d, "*.wav"))):
            try:
                x, rate = read_wav(f)
            except (OSError, ValueError, wave.Error) as e:
                print(f"  пропуск {f}: {e}")
                continue
            x = speech_only(x, rate)
            if len(x) / rate >= 0.3:
                recs.append((x, rate, os.path.basename(f)))
        if len(recs) >= 2:
            people[os.path.basename(d)] = recs
        else:
            print(f"  {os.path.basename(d)}: меньше 2 записей — пропускаю")
    if len(people) < 2:
        sys.exit(f"Нужны записи хотя бы двух человек в {a.voices}/<имя>/*.wav (см. --collect)")
    print("Записи (длина речи без тишины):")
    for p, recs in people.items():
        d = [len(x) / r for x, r, _ in recs]
        print(f"  {p:12} {len(recs):3} фраз, {min(d):.1f}–{max(d):.1f} с, в среднем {np.mean(d):.1f} с")

    models = a.model or [os.path.join(MODELS, m) for m in DEFAULT_MODELS]
    import platform
    report = {"people": {p: len(r) for p, r in people.items()}, "cpu": platform.machine(),
              "system": platform.platform(), "models": []}
    for m in models:
        if not os.path.isfile(m):
            print(f"\nНет модели {m}: bash scripts/rk3528/get_speaker_model.sh")
            continue
        print(f"\n== {os.path.basename(m)}")
        r = bench_model(m, people, a.threads)
        report["models"].append(r)
        mem = (f"память модели +{r['rss_model_mb']:.0f} МБ (процесс {r['rss_peak_mb']:.0f} МБ)"
               if r["rss_peak_mb"] else "память — только на Linux")
        print(f"Вектор {r['dim']}, загрузка {r['load_s']} с, {mem}, {r['ms_per_audio_s']:.0f} мс на секунду речи "
              f"({a.threads} поток)")
        print(f"{'речь':>6} {'фраз':>5} {'узнано':>7} {'EER':>6} {'порог EER':>10} {'порог 1%':>9} "
              f"{'свой':>6} {'чужой':>6} {'чужой max':>9}")
        for L, s in r["lengths"].items():
            lab = "вся" if L == "full" else f"{float(L):.1f} с"
            print(f"{lab:>6} {s['tests']:5} {s['accuracy'] * 100:6.0f}% {s['eer'] * 100:5.1f}% "
                  f"{s['eer_threshold']:10.2f} {s['far1_threshold']:9.2f} {s['target_mean']:6.2f} "
                  f"{s['nontarget_mean']:6.2f} {s['nontarget_max']:9.2f}")
        if r.get("suspicious"):
            print("Подозрительные записи (свой голос почти не отличим от чужого — послушайте; если там не этот "
                  "человек, телевизор или сама Руслана — удалите и запустите замер снова):")
            for x in r["suspicious"]:
                print(f"  {x['person']:10} {x['file']}  свой {x['own']:.2f} / чужой {x['other']:.2f}, речи {x['speech_s']} с")
        if r["min_speech_s"]:
            print(f"Совет: узнавать, если речи не меньше {r['min_speech_s']} с; порог сходства "
                  f"{r.get('suggest_threshold')} (ниже — «не узнала», команда с общими настройками)")
        else:
            print(f"Совет: при таких записях цели (узнано ≥ {GOAL_ACC:.0%}, EER ≤ {GOAL_EER:.0%}) не достигнуты "
                  "ни на какой длине — больше фраз на человека, или клиент ближе к говорящему")
    os.makedirs(a.voices, exist_ok=True)
    out = os.path.join(a.voices, "bench.json")
    with open(out, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)
    print(f"\nОтчёт: {out}")


if __name__ == "__main__":
    main()
