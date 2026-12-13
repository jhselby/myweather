"""wd (12-13): weather.gov alone vs the served circular mean(weather.gov, raw NBM) (v0.7.192) vs raw NBM, on URMA direction
(URMA wind >= 8 mph), all holdout days, per band. Recomputes the mean from the logged sources so every day is on the same rule.

    PYTHONPATH=. .venv/bin/python -m analysis.wd_source_test [--record]
"""
import collections
import json
import math
import re
import sys

from analysis.ship_rule import day_block_gain, record, verdict
from analysis.truth_compare import WD_OPEN_MPH, _cdiff, _urma, _urma_dir, _utc_hour
from analysis.urma_blend_wf import LOG

BANDS = [("0-5", 2, 6), ("6-11", 6, 12), ("12-23", 12, 24), ("24-47", 24, 48)]


def cmean(a, b):
    return math.degrees(math.atan2(math.sin(math.radians(a)) + math.sin(math.radians(b)),
                                   math.cos(math.radians(a)) + math.cos(math.radians(b)))) % 360


D, W = _urma_dir(), _urma("WIND", "urma_truth_wind.json")
rx = re.compile(r'"field": ?"wd"')
per = collections.defaultdict(lambda: collections.defaultdict(lambda: [0.0, 0.0, 0.0, 0]))
with open(LOG) as fh:
    for line in fh:
        if not rx.search(line):
            continue
        r = json.loads(line)
        vt, lead = r.get("valid_time") or "", r.get("lead_h")
        b = next((n for n, lo, hi in BANDS if lead is not None and lo <= lead < hi), None)
        hr = _utc_hour(vt)
        nw, nb, y, w = r.get("forecast_nws"), r.get("forecast_raw_nbm"), D.get(hr), W.get(hr)
        if b is None or None in (nw, nb, y, w) or w < WD_OPEN_MPH:
            continue
        a = per[b][vt[:10]]
        a[0] += _cdiff(cmean(nw, nb), y); a[1] += _cdiff(nw, y); a[2] += _cdiff(nb, y); a[3] += 1
for b, _, _ in BANDS:
    p = per[b]
    n = sum(v[3] for v in p.values())
    print(f"wd {b}: MAE mean {sum(v[0] for v in p.values())/n:.1f}  weather.gov {sum(v[1] for v in p.values())/n:.1f}  raw NBM {sum(v[2] for v in p.values())/n:.1f} deg (n={n:,})")
    g = day_block_gain({d: (v[0], v[1], v[3]) for d, v in p.items()})
    print(f"  weather.gov alone vs mean: {verdict(g)}")
    if "--record" in sys.argv:
        record("wd_source_test", f"wd {b} weather.gov alone vs mean(nws, raw NBM) (URMA dir >= 8 mph)", g)
