"""Score cloud-cover forecasts on SUNLIGHT at the Cove (12-13): outcome = sun out (Mesonet clear-sky index k >= K_SUNNY) or
not, forecast P(sun) = 1 - cc/100, Brier per lead band. Daylight hours only (analysis/sun_cloud_truth.py). Sources: served,
raw NBM (the normal source for cc), raw HRRR (l1), weather.gov (cc_nws), and mean(NBM, weather.gov). Day-block gain vs served.

    PYTHONPATH=. .venv/bin/python -m analysis.cc_sun_score [--record]
"""
import collections
import json
import re
import sys

from analysis.ship_rule import day_block_gain, record, verdict
from analysis.truth_compare import _utc_hour
from analysis.urma_blend_wf import LOG

K_SUNNY = 0.7
BANDS = [("0-5", 1, 6), ("6-11", 6, 12), ("12-23", 12, 24), ("24-47", 24, 48)]
S = json.load(open("analysis/output/sun_cloud_truth.json"))
rx = re.compile(r'"field": ?"cc"')
per = collections.defaultdict(lambda: collections.defaultdict(lambda: collections.defaultdict(lambda: [0.0, 0])))
with open(LOG) as fh:
    for line in fh:
        if not rx.search(line):
            continue
        r = json.loads(line)
        vt, lead = r.get("valid_time") or "", r.get("lead_h")
        b = next((n for n, lo, hi in BANDS if lead is not None and lo <= lead < hi), None)
        s = S.get(_utc_hour(vt)) if b else None
        if s is None:
            continue
        ap = r.get("applied_layer")
        sv = r.get(f"forecast_{ap}") if ap else None
        if sv is None:
            sv = r.get("forecast")
        nb, h, nw = r.get("forecast_raw_nbm"), r.get("forecast_l1"), r.get("forecast_nws")
        if None in (sv, nb, h, nw):
            continue
        y = 1.0 if s["k"] >= K_SUNNY else 0.0
        for k, v in (("served", sv), ("nbm", nb), ("hrrr", h), ("nws", nw), ("nbm_nws", (nb + nw) / 2)):
            a = per[b][k][vt[:10]]
            a[0] += (1 - v / 100 - y) ** 2; a[1] += 1
for b, _, _ in BANDS:
    P = per[b]
    n = sum(v[1] for v in P["served"].values())
    sunny = None
    print(f"\n== cc {b} on sunlight (n={n} daylight hours, {len(P['served'])} days): Brier " +
          "  ".join(f"{k} {sum(v[0] for v in d.values()) / n:.3f}" for k, d in P.items()) + " ==")
    for k in ("nbm", "hrrr", "nws", "nbm_nws"):
        g = day_block_gain({d: (P["served"][d][0], P[k][d][0], P[k][d][1]) for d in P[k]}, holdout_only=False)
        print(f"  {k:<8} vs served: {verdict(g)[:160]}")
        if "--record" in sys.argv:
            record("cc_sun_score", f"cc {b} {k} vs served (sunlight Brier, all days)", g)
