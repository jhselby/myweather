"""Card d6/d7 high and low: NBM gridded TMAX/TMIN at the Cove gridpoint (12Z run) vs served. URMA truth."""
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from pathlib import Path
import numpy as np
from analysis import multiday_backtest as mb
from analysis.ship_rule import day_block_gain, verdict
from weather_collector.fetchers import nbm_point as nb

CACHE = Path("analysis/output/nbm_grid_txn_12z.json")
cache = json.loads(CACHE.read_text()) if CACHE.exists() else {}
# (card day n, kind) -> (forecast hour of the 12Z run made n days before the day, grib element)
SPEC = {(6, "hi"): (156, "TMAX"), (7, "hi"): (180, "TMAX"), (6, "lo"): (168, "TMIN"), (7, "lo"): (192, "TMIN")}

def get(job):
    run, f, el = job
    ymd = run.replace("-", "")
    url = f"{nb.NBM_BASE}/blend.{ymd}/12/core/blend.t12z.core.f{f:03d}.co.grib2"
    try:
        lines = nb._fetch_idx(ymd, "12", f).splitlines()
        i = next(i for i, l in enumerate(lines) if f":{el}:2 m above ground:" in l and "ens std" not in l)
        start = int(lines[i].split(":")[1])
        end = int(lines[i + 1].split(":")[1]) - 1 if i + 1 < len(lines) else None
        k = nb._extract_point(nb._fetch_range(url, start, end), nb.LAT, nb.LON)
        return job, (k - 273.15) * 9 / 5 + 32, None
    except Exception as e:
        return job, None, repr(e)

src = mb.pull()
res = mb.score_temps(src)
U = mb._urma_t(); ut = sorted(U)
truth = mb.periods([f"{h}:00" for h in ut], [U[h] for h in ut])
run_of = lambda day, n: (date.fromisoformat(day) - timedelta(days=n)).isoformat()
jobs = sorted({(run_of(day, n), f, el) for (n, kind), (f, el) in SPEC.items() for day, _ in res[n][kind]})
jobs = [j for j in jobs if f"{j[0]}_{j[1]}" not in cache]
print(f"fetching {len(jobs)} messages", flush=True)
errs = []
with ThreadPoolExecutor(4) as ex:
    for k, (job, val, err) in enumerate(ex.map(get, jobs), 1):
        if val is None:
            errs.append((job, err))
        else:
            cache[f"{job[0]}_{job[1]}"] = val
        if k % 40 == 0:
            CACHE.write_text(json.dumps(cache)); print(f"  {k}/{len(jobs)} ({len(errs)} failed)", flush=True)
CACHE.write_text(json.dumps(cache))
print(f"failed: {len(errs)}", errs[:3])

for (n, kind), (f, el) in SPEC.items():
    have = {}
    for day, e in res[n][kind]:
        v = cache.get(f"{run_of(day, n)}_{f}")
        if v is not None:
            have[day] = (e["nbm"], v - truth[(day, kind)])
    rows = [(day, s, x) for day, (s, x) in have.items()]
    deb = []
    for day, (s, x) in have.items():
        d0 = date.fromisoformat(day)
        past = [have[k][1] for o in range(n + 1, n + 31) if (k := (d0 - timedelta(o)).isoformat()) in have]
        if len(past) >= 15:
            deb.append((day, s, x - float(np.mean(past))))
    for label, rr in (("raw", rows), ("debiased", deb)):
        if len(rr) < 20:
            print(f"d{n} {kind} {label}: only {len(rr)} days"); continue
        served = np.array([r[1] for r in rr]); new = np.array([r[2] for r in rr])
        print(f"\nd{n} {kind} {label}: {len(rr)} days {rr[0][0]}..{rr[-1][0]}  bias served {served.mean():+.2f} grid {new.mean():+.2f}")
        for name, c in (("grid", new), ("half_half", (served + new) / 2)):
            h = len(rr) // 2
            halves = [1 - np.abs(c[s]).mean() / np.abs(served[s]).mean() for s in (slice(0, h), slice(h, None))]
            g = day_block_gain({r[0]: (abs(r[1]), abs(x), 1) for r, x in zip(rr, c)})
            print(f"  {name}: MAE {np.abs(served).mean():.2f} -> {np.abs(c).mean():.2f}  halves {halves[0]*100:+.1f}/{halves[1]*100:+.1f}%  {verdict(g)}  {g}")
