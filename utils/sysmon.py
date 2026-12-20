"""Загрузка приставки для веб-интерфейса: процессор, память, zram, температура — сейчас и за последний час.

Читает /proc и /sys раз в 5 с (Linux; на других системах — только то, что доступно). Своих потоков не держит,
кроме одного: замер — доли миллисекунды.
"""

import collections
import os
import threading
import time

PERIOD = 5                 # секунд между замерами
HISTORY = 720              # замеров в истории (час)
TRIM_EVERY = 600           # секунд между malloc_trim


def _libc_trim():
    """malloc_trim(0) из glibc: вернуть системе свободные страницы куч Python и библиотек (озвучка, музыка,
    распознавание выделяют и отпускают десятки МБ — без этого RSS со временем только растёт)."""
    try:
        import ctypes
        libc = ctypes.CDLL("libc.so.6")
        return libc.malloc_trim
    except (OSError, AttributeError):
        return None


def _read(path, default=None):
    try:
        with open(path) as f:
            return f.read()
    except OSError:
        return default


def _cpu_times():
    """(занято, всего) по всем ядрам из /proc/stat — в тиках."""
    line = (_read("/proc/stat", "") or "").split("\n", 1)[0].split()
    if not line or line[0] != "cpu":
        return None
    v = [int(x) for x in line[1:]]
    idle = v[3] + (v[4] if len(v) > 4 else 0)            # idle + iowait
    total = sum(v[:8])                                    # без guest (уже входит в user)
    return total - idle, total


def _proc_ticks():
    """Время процессора этого процесса (все потоки) в тиках."""
    s = _read("/proc/self/stat")
    if not s:
        return None
    f = s.rsplit(")", 1)[1].split()
    return int(f[11]) + int(f[12])                        # utime + stime


def _meminfo():
    m = {}
    for line in (_read("/proc/meminfo", "") or "").splitlines():
        parts = line.split()
        if len(parts) >= 2:
            m[parts[0].rstrip(":")] = int(parts[1]) // 1024  # МБ
    return m


def _swaps():
    """[(устройство, размер МБ, занято МБ)] из /proc/swaps."""
    out = []
    for line in (_read("/proc/swaps", "") or "").splitlines()[1:]:
        p = line.split()
        if len(p) >= 4:
            out.append((p[0], int(p[2]) // 1024, int(p[3]) // 1024))
    return out


def _zram(dev):
    """Сколько данных лежит в zram, сколько они занимают сжатыми и сколько памяти съел zram (МБ)."""
    name = os.path.basename(dev)
    mm = (_read(f"/sys/block/{name}/mm_stat", "") or "").split()
    if len(mm) >= 3:
        orig, compr, used = (int(x) / 1048576 for x in mm[:3])
        algo = (_read(f"/sys/block/{name}/comp_algorithm", "") or "")
        algo = next((a.strip("[]") for a in algo.split() if a.startswith("[")), algo.strip())
        return {"orig_mb": round(orig), "compr_mb": round(compr), "ram_mb": round(used), "algo": algo}
    return {}


def _temp():
    best = None
    for i in range(8):
        t = _read(f"/sys/class/thermal/thermal_zone{i}/temp")
        if t is None:
            break
        try:
            c = int(t) / 1000
        except ValueError:
            continue
        best = c if best is None else max(best, c)
    return round(best) if best is not None else None


class SysMon:
    def __init__(self):
        self.history = collections.deque(maxlen=HISTORY)
        self.now = {}
        self._cpu = _cpu_times()
        self._proc = _proc_ticks()
        self._t = time.time()
        self.cores = os.cpu_count() or 1
        self.hz = os.sysconf("SC_CLK_TCK") if hasattr(os, "sysconf") else 100
        self.lock = threading.Lock()
        self._trim = _libc_trim()
        self._trim_t = time.time()
        self.trim_stats = {"count": 0, "last_mb": -1, "total_mb": 0} if self._trim else None
        try:
            self.sample()              # память и zram видны сразу; процессор — со следующего замера
            self.history.clear()
        except Exception:
            pass
        threading.Thread(target=self._loop, name="sysmon", daemon=True).start()

    def _loop(self):
        while True:
            time.sleep(PERIOD)
            try:
                self.sample()
            except Exception:
                pass
            if self._trim and time.time() - self._trim_t >= TRIM_EVERY:
                self._trim_t = time.time()
                self.trim()

    def trim(self):
        before = self._rss()
        try:
            self._trim(0)
        except Exception:
            return
        after = self._rss()
        st = self.trim_stats
        st["count"] += 1
        if before is not None and after is not None:
            st["last_mb"] = max(0, before - after)
            st["total_mb"] += st["last_mb"]

    @staticmethod
    def _rss():
        for line in (_read("/proc/self/status", "") or "").splitlines():
            if line.startswith("VmRSS:"):
                return int(line.split()[1]) // 1024
        return None

    def sample(self):
        t = time.time()
        d = {"t": round(t)}
        cpu = _cpu_times()
        if cpu and self._cpu and cpu[1] > self._cpu[1]:
            d["cpu"] = round(100 * (cpu[0] - self._cpu[0]) / (cpu[1] - self._cpu[1]), 1)
        self._cpu = cpu
        pt = _proc_ticks()
        if pt is not None and self._proc is not None and t > self._t:
            # доля всего процессора (всех ядер), которую берёт Руслана
            d["proc_cpu"] = round(100 * (pt - self._proc) / self.hz / (t - self._t) / self.cores, 1)
        self._proc, self._t = pt, t
        m = _meminfo()
        if m:
            d["mem_total"] = m.get("MemTotal", 0)
            d["mem_avail"] = m.get("MemAvailable", m.get("MemFree", 0))
            d["mem_used"] = d["mem_total"] - d["mem_avail"]
        rss = None
        for line in (_read("/proc/self/status", "") or "").splitlines():
            if line.startswith("VmRSS:"):
                rss = int(line.split()[1]) // 1024
        if rss is not None:
            d["rss"] = rss
        zram, other = [], []
        for dev, size, used in _swaps():
            (zram if "/zram" in dev else other).append((dev, size, used))
        if zram:
            d["zram_size"] = sum(z[1] for z in zram)
            d["zram_used"] = sum(z[2] for z in zram)
            z = {"orig_mb": 0, "compr_mb": 0, "ram_mb": 0, "algo": ""}
            for dev, _, _ in zram:
                for k, v in _zram(dev).items():
                    z[k] = z[k] + v if k != "algo" else v
            d["zram_ram"] = z["ram_mb"]
            d["zram_orig"] = z["orig_mb"]
            d["zram_algo"] = z["algo"]
        if other:
            d["swap_size"] = sum(s[1] for s in other)
            d["swap_used"] = sum(s[2] for s in other)
        temp = _temp()
        if temp is not None:
            d["temp"] = temp
        try:
            d["load"] = [round(x, 2) for x in os.getloadavg()]
        except (OSError, AttributeError):
            pass
        with self.lock:
            self.now = d
            self.history.append({k: d.get(k) for k in ("t", "cpu", "proc_cpu", "mem_used", "zram_used", "temp")})
        return d

    def state(self, history=True):
        with self.lock:
            out = dict(self.now)
            out["cores"] = self.cores
            if history:
                out["history"] = list(self.history)
        return out
