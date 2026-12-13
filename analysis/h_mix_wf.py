"""h (12-13): candidates vs the served 50/50 mean(served, weather.gov) at 2-47h on the Mesonet (observed_stations), all holdout
days, walk-forward where fitted. Pre-mix served recovered on hmix rows (2*mix - weather.gov).
  mean3   = mean(served_pre, weather.gov, raw NBM)
  deb_mix = mean(served_pre - trailing 14d bias (gap 2), weather.gov)
  deb3    = mean(served_pre - bias_s, weather.gov - bias_w, NBM - bias_n), each bias trailing 14d (gap 2)

    PYTHONPATH=. .venv/bin/python -m analysis.h_mix_wf [--record]
"""
import collections
import json
import re
import sys
from datetime import datetime, timedelta

from analysis.ship_rule import FIT_GAP_DAYS, day_block_gain, record, verdict
from analysis.urma_blend_wf import LOG

BANDS = [("2-5", 2, 6), ("6-11", 6, 12), ("12-23", 12, 24), ("24-47", 24, 48)]
rx = re.compile(r'"field": ?"h"')
rows = collections.defaultdict(lambda: collections.defaultdict(list))
with open(LOG) as fh:
    for line in fh:
        if not rx.search(line):
            continue
        r = json.loads(line)
        ap = r.get("applied_layer")
        sv = r.get("forecast_" + ap) if ap else None
        if sv is None:
            sv = r.get("forecast")
        nw, nb, ob, lead, vt = r.get("forecast_nws"), r.get("forecast_raw_nbm"), r.get("observed_stations"), r.get("lead_h"), r.get("valid_time") or ""
        if None in (sv, nw, nb, ob, lead) or len(vt) < 10:
            continue
        if ap == "hmix":
            sv = 2 * sv - nw
        b = next((n for n, lo, hi in BANDS if lo <= lead < hi), None)
        if b:
            rows[b][vt[:10]].append((float(sv), float(nw), float(nb), float(ob)))
for b, _, _ in BANDS:
    byday = rows[b]; days = sorted(byday)
    per = collections.defaultdict(dict)
    for D in days:
        d0 = datetime.strptime(D, "%Y-%m-%d")
        fit = [x for d in days if d0 - timedelta(days=14 + FIT_GAP_DAYS) <= datetime.strptime(d, "%Y-%m-%d") < d0 - timedelta(days=FIT_GAP_DAYS) for x in byday[d]]
        if len({d for d in days if d0 - timedelta(days=14 + FIT_GAP_DAYS) <= datetime.strptime(d, "%Y-%m-%d") < d0 - timedelta(days=FIT_GAP_DAYS)}) < 10:
            continue
        bs = sum(x[0] - x[3] for x in fit) / len(fit); bw = sum(x[1] - x[3] for x in fit) / len(fit); bn = sum(x[2] - x[3] for x in fit) / len(fit)
        t = byday[D]
        base = sum(abs((s + w) / 2 - o) for s, w, n, o in t)
        for k, f in (("mean3", lambda s, w, n: (s + w + n) / 3), ("deb_mix", lambda s, w, n: (s - bs + w) / 2),
                     ("deb3", lambda s, w, n: (s - bs + w - bw + n - bn) / 3)):
            per[k][D] = (base, sum(abs(f(s, w, n) - o) for s, w, n, o in t), len(t))
    for k, pd in per.items():
        g = day_block_gain(pd)
        print(f"h {b:>5} {k:<8} vs 50/50 mix: {verdict(g)[:150]}")
        if "--record" in sys.argv:
            record("h_mix_wf", f"h {b} {k} vs mean(served, weather.gov) (Mesonet)", g)
