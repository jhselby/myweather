"""pa (hourly rain amount, inches) 12-13: served (raw HRRR) vs raw NBM vs weather.gov vs mean(NBM, weather.gov), truth = MRMS 1h
QPE at the Cove (mm -> in; analysis/output/mrms_cove_hourly.json). MAE per band, ship_rule on holdout days. Also MAE on wet hours.

    PYTHONPATH=. .venv/bin/python -m analysis.pa_source_test [--record]
"""
import collections
import json
import os
import re
import sys

from analysis.ship_rule import day_block_gain, record, verdict
from analysis.truth_compare import _utc_hour
from analysis.urma_blend_wf import LOG

BANDS = [("0-5", 1, 6), ("6-11", 6, 12), ("12-23", 12, 24), ("24-47", 24, 48)]
raw = json.load(open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "output", "mrms_cove_hourly.json")))
Y = {f"{k[:4]}-{k[4:6]}-{k[6:8]}T{k[8:10]}": v[0] / 25.4 for k, v in raw.items() if v and v[0] is not None}
rx = re.compile(r'"field": ?"pa"')
C = ("raw_nbm", "nws", "mean")
per = {c: collections.defaultdict(lambda: collections.defaultdict(lambda: [0.0, 0.0, 0])) for c in C}
wet = collections.defaultdict(lambda: collections.defaultdict(float)); wn = collections.Counter()
with open(LOG) as fh:
    for line in fh:
        if not rx.search(line):
            continue
        r = json.loads(line)
        vt, lead = r.get("valid_time") or "", r.get("lead_h")
        b = next((n for n, lo, hi in BANDS if lead is not None and lo <= lead < hi), None)
        y = Y.get(_utc_hour(vt))
        sv, nb, nw = r.get("forecast_l1"), r.get("forecast_raw_nbm"), r.get("forecast_nws")
        if b is None or None in (y, sv, nb, nw):
            continue
        cands = {"raw_nbm": nb, "nws": nw, "mean": (nb + nw) / 2}
        for c, v in cands.items():
            a = per[c][b][vt[:10]]; a[0] += abs(sv - y); a[1] += abs(v - y); a[2] += 1
        if y >= 0.01:
            wn[b] += 1; wet[b]["served"] += abs(sv - y)
            for c, v in cands.items():
                wet[b][c] += abs(v - y)
for b, _, _ in BANDS:
    print(f"pa {b}: wet hours (>=0.01 in) n={wn[b]}: " + "  ".join(f"{k} {v / max(wn[b], 1):.3f}" for k, v in wet[b].items()))
    for c in C:
        g = day_block_gain({d: tuple(v) for d, v in per[c][b].items()})
        print(f"  {c:<7} vs served: {verdict(g)}")
        if "--record" in sys.argv:
            record("pa_source_test", f"pa {b} {c} vs served raw HRRR (MRMS QPE)", g)
