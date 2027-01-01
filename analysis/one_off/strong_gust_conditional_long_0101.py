"""When the forecast itself says >= thr mph, does URMA gust come in higher? Walk-forward additive correction. Open wind directions, leads 2-47h."""
import json, re
from collections import defaultdict
from datetime import date, timedelta
import numpy as np
from analysis._cache import cached_path
from analysis import truth_compare as tc
from analysis.ship_rule import issued_after_change, day_block_gain, verdict

G = tc._urma("GUST", "urma_truth_gust.json")
rx = re.compile(r'"field": ?"wg"')
rows = []; seen = set()
import itertools; from pathlib import Path
C = Path.home()/".cache/myweather"
with open(C/"forecast_error_log_backstamped.jsonl") as f1, open(cached_path(tc.PAIR_LOG_URL)) as f2:
    fh = itertools.chain(f1, f2)
    for line in fh:
        if not rx.search(line):
            continue
        r = json.loads(line)
        lead, vt = r.get("lead_h"), r.get("valid_time") or ""
        s, o, b = tc._prod_error(r), r.get("observed"), r.get("error_raw_nbm")
        if lead is None or not 2 <= lead < 48 or s is None or o is None or not tc.wind_open(r):
            continue
        k = (r.get("run_time"), vt)
        if b is None or k in seen:
            continue
        seen.add(k)
        u = G.get(tc._utc_hour(vt))
        if u is None:
            continue
        rows.append((vt[:10], s + o, None if b is None else b + o, u, issued_after_change("wg", lead, r.get("run_time"))))
print(f"{len(rows)} rows {min(x[0] for x in rows)}..{max(x[0] for x in rows)}")

for label, sel in (("raw NBM, backfilled + live", [(d, b, u) for d, s, b, u, _ in rows]),):
    print(f"\n== {label}")
    for thr in (20, 25, 30):
        hi = [(d, f, u) for d, f, u in sel if f >= thr]
        days = sorted({d for d, _, _ in hi})
        if not hi:
            print(f"  fc >= {thr}: none"); continue
        res = np.array([u - f for _, f, u in hi])
        dayres = defaultdict(list)
        for d, f, u in hi:
            dayres[d].append(u - f)
        dm = [np.mean(v) for v in dayres.values()]
        print(f"  fc >= {thr}: {len(hi)} rows, {len(days)} days; actual minus forecast mean {res.mean():+.2f} mph, by day {np.mean(dm):+.2f}; days actual higher {sum(x > 0 for x in dm)}/{len(dm)}")
        per = {}
        for d in days:
            cut = (date.fromisoformat(d) - timedelta(2)).isoformat()
            past = [np.mean(dayres[k]) for k in days if k < cut]
            if len(past) < 10:
                continue
            c = float(np.mean(past))
            per[d] = (sum(abs(v) for v in dayres[d]), sum(abs(v - c) for v in dayres[d]), len(dayres[d]))
        if len(per) >= 10:
            g = day_block_gain(per)
            print(f"      walk-forward correction: {verdict(g)}")
        else:
            print(f"      correction not testable: {len(per)} scoreable days")
