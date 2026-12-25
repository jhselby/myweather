"""pa (hourly rain amount) 12-25: two candidates vs raw NBM on MRMS radar truth, MAE, day-block bootstrap.
  B  half-shift: mean(NBM[V], NBM[V+1]) of the same run (NBM rain ran late 11-25..12-25)
  E  0.75 * half-shift + 0.25 * moving-radar nowcast (MRMS PrecipRate at H:00 and H-30, one motion vector, advected)
k = valid hour minus run hour; h1 = first full hour after the run hour, h2-3, h4-6.

FORWARD RULES, written 12-25 before any forward data. Score only valid days >= 2026-12-26. Candidates: E at h1, B at h4-6.
Ship bar: ship_rule (lo > 0, halves positive) on >= 10 days with wet hours, and no loss against SERVED pa on the same rows.

    PYTHONPATH=. .venv/bin/python analysis/pa_nowcast_wf.skip.py [--from 2026-12-26]
Frames are cached in ~/.cache/myweather/mrms_frames (about 2 GB per month; safe to delete).
"""
import collections, gzip, json, re, sys, urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
import eccodes, numpy as np
from scipy.ndimage import uniform_filter, map_coordinates
from analysis.losing_list import LOG, _mrms_in
from analysis.ship_rule import day_block_gain, verdict
from analysis.truth_compare import _utc_hour
from weather_collector.config import LAT, LON
FROM = sys.argv[sys.argv.index("--from") + 1] if "--from" in sys.argv else "2026-11-25"
C = 400
OUT = F = Path.home() / ".cache" / "myweather" / "mrms_frames"; OUT.mkdir(parents=True, exist_ok=True)
HALF = 400  # +/- 4 deg
i = int(round(((LON % 360) - 230.005) / .01)); j = int(round((54.995 - LAT) / .01))
rx = re.compile(r'"field": ?"pa"'); hours = set()
with open(LOG) as fh:
    for line in fh:
        if rx.search(line):
            r = json.loads(line)
            if r.get("forecast_raw_nbm") is not None and r.get("lead_h") is not None and r["lead_h"] < 7 and r.get("run_time"):
                h = _utc_hour(r["run_time"])
                if h: hours.add(h)
def get(t):
    p = OUT / f"{t:%Y%m%d%H%M}.npy"
    if p.exists(): return True
    u = f"https://noaa-mrms-pds.s3.amazonaws.com/CONUS/PrecipRate_00.00/{t:%Y%m%d}/MRMS_PrecipRate_00.00_{t:%Y%m%d-%H%M}00.grib2.gz"
    try:
        raw = gzip.decompress(urllib.request.urlopen(u, timeout=60).read())
        g = eccodes.codes_new_from_message(raw)
        v = eccodes.codes_get_values(g).reshape(eccodes.codes_get(g, "Nj"), eccodes.codes_get(g, "Ni"))
        eccodes.codes_release(g)
    except Exception as e:
        return False
    np.save(p, np.clip(v[j-HALF:j+HALF+1, i-HALF:i+HALF+1], 0, None).astype(np.float16)); return True
ts = [datetime.strptime(h, "%Y-%m-%dT%H") - timedelta(minutes=m) for h in sorted(hours) for m in (0, 30)]
print("issue hours", len(hours), min(hours), max(hours), flush=True)
with ThreadPoolExecutor(4) as ex:
    res = list(ex.map(get, ts))
print("frames ok", sum(res), "of", len(res))
def load(t):
    p = F / f"{t:%Y%m%d%H%M}.npy"
    return np.load(p).astype(np.float32) if p.exists() else None
def small(a): return np.log1p(uniform_filter(a, 4)[::4, ::4])
def motion(prev, now):
    """shift (rows, cols) in full cells over 30 min, or None if too little rain to track"""
    a, b = small(prev), small(now)
    if (a > 0.1).sum() < 50 or (b > 0.1).sum() < 50: return None
    best, arg = -2, None
    M = 22  # 88 cells / 30 min
    core = b[M:-M, M:-M] - b[M:-M, M:-M].mean(); nc = np.linalg.norm(core)
    if nc == 0: return None
    for dy in range(-M, M+1):
        for dx in range(-M, M+1):
            s = a[M-dy:a.shape[0]-M-dy, M-dx:a.shape[1]-M-dx]; s = s - s.mean(); n = np.linalg.norm(s)
            if n:
                v = float((core*s).sum()/(n*nc))
                if v > best: best, arg = v, (dy*4, dx*4)
    return arg if best > 0.2 else None
cache = {}
def nowcast(H):
    """{k: inches in hour (H+k-1, H+k]} for k=1..6"""
    if H in cache: return cache[H]
    now, prev = load(H), load(H - timedelta(minutes=30))
    if now is None or prev is None: cache[H] = None; return None
    mv = motion(prev, now); d = mv or (0, 0)
    sm = {n: uniform_filter(now, n) for n in (5, 15, 31)}
    out = {}
    for k in range(1, 7):
        f = sm[5 if k <= 1 else 15 if k <= 3 else 31]
        taus = (k - 1) * 60 + np.arange(5, 60, 10)
        pts = np.array([C - d[0]*taus/30.0, C - d[1]*taus/30.0])
        out[k] = float(map_coordinates(f, pts, order=1, mode="constant").mean()) / 25.4
    cache[H] = (out, mv); return cache[H]
tr = _mrms_in(); rx = re.compile(r'"field": ?"pa"')
rows = {}
with open(LOG) as fh:
    for line in fh:
        if not rx.search(line): continue
        r = json.loads(line)
        v, rt, nb = r.get("valid_time") or "", r.get("run_time"), r.get("forecast_raw_nbm")
        if r.get("field") == "pa" and nb is not None and rt and v: rows[(rt, _utc_hour(v))] = (r.get("lead_h"), nb, v[:10])
per = collections.defaultdict(lambda: collections.defaultdict(lambda: [0., 0., 0]))
def fmt(d): return d.strftime("%Y-%m-%dT%H")
for (rt, v), (lead, nb, day) in rows.items():
    if lead is None or lead >= 7 or v not in tr or day < FROM: continue
    V = datetime.strptime(v, "%Y-%m-%dT%H"); H = datetime.strptime(_utc_hour(rt), "%Y-%m-%dT%H")
    k = int((V - H).total_seconds() // 3600)
    nx = rows.get((rt, fmt(V + timedelta(hours=1))))
    if not 1 <= k <= 6 or nx is None: continue
    nc = nowcast(H)
    if nc is None: continue
    p, y, n1 = nc[0][k], tr[v], nx[1]; half = (nb + n1) / 2
    band = "h1" if k == 1 else "h2-3" if k <= 3 else "h4-6"
    for name, c, b in (("A shift NBM 1h earlier vs nbm", n1, nb), ("B half-shift vs nbm", half, nb),
                       ("C radar25 vs nbm", .75*nb + .25*p, nb), ("D radar25 on half-shift vs half-shift", .75*half + .25*p, half),
                       ("E radar25 on half-shift vs nbm", .75*half + .25*p, nb)):
        a = per[(band, name)][day]; a[0] += abs(b - y); a[1] += abs(c - y); a[2] += 1
for key in sorted(per):
    print(key, verdict(day_block_gain({d: tuple(x) for d, x in per[key].items()}, holdout_only=False)).split(" (ALL")[0])
