"""h (relative humidity): served vs blends with weather.gov h (forecast_nws), truth = observed_stations (Mesonet), leads 2-47h.
Candidates: weather.gov alone, mean(served, weather.gov) (served since v0.7.197 at 6-47h), and a walk-forward weight
w*served + (1-w)*weather.gov fit on the prior 14 d (+ gap). Holdout = ship_rule.holdout_start. Exploratory; nothing is ledgered.

    PYTHONPATH=. .venv/bin/python analysis/h_nws_mix.py [--vs-mean]

--vs-mean (12-13): baseline = the served mean itself, scored on all holdout days with the pre-mix served value
recovered on hmix rows (2*mix - weather.gov); asks whether weather.gov alone or the walk-forward weight beats the 50/50 mean.
"""
import sys
import collections
import json
import re
from datetime import datetime, timedelta

from analysis.ship_rule import holdout_start, FIT_GAP_DAYS, day_block_gain, verdict
from analysis.urma_blend_wf import LOG

BANDS = [("2-5", 2, 6), ("6-11", 6, 12), ("12-23", 12, 24), ("24-47", 24, 48)]
rx = re.compile(r'"field": ?"h"')
rows = collections.defaultdict(list)
with open(LOG) as fh:
    for line in fh:
        if not rx.search(line):
            continue
        r = json.loads(line)
        ap = r.get("applied_layer")
        sv = r.get("forecast_" + ap) if ap else None
        if sv is None:
            sv = r.get("forecast")
        if ap == "hmix" and sv is not None and r.get("forecast_nws") is not None:
            sv = 2 * sv - r["forecast_nws"]   # the pre-mix served value
        nws, ob, lead, vt = r.get("forecast_nws"), r.get("observed_stations"), r.get("lead_h"), r.get("valid_time") or ""
        if None in (sv, nws, ob, lead) or len(vt) < 10:
            continue
        b = next((n for n, lo, hi in BANDS if lo <= int(lead) < hi), None)
        if b:
            rows[b].append((vt[:10], float(sv), float(nws), float(ob)))
VS_MEAN = "--vs-mean" in sys.argv
W = [i / 10 for i in range(11)]
for b, _, _ in BANDS:
    R = rows[b]
    days = sorted({r[0] for r in R})
    byday = collections.defaultdict(list)
    for r in R:
        byday[r[0]].append(r)
    per = {"nws": {}, "mean": {}, "wf w": {}}
    ws = []
    for D in days:
        t = byday[D]
        base = sum(abs((s + n) / 2 - o if VS_MEAN else s - o) for _, s, n, o in t)
        per["nws"][D] = (base, sum(abs(n - o) for _, s, n, o in t), len(t))
        per["mean"][D] = (base, sum(abs((s + n) / 2 - o) for _, s, n, o in t), len(t))
        d0 = datetime.strptime(D, "%Y-%m-%d")
        fit = [r for d in days if d0 - timedelta(days=14 + FIT_GAP_DAYS) <= datetime.strptime(d, "%Y-%m-%d") < d0 - timedelta(days=FIT_GAP_DAYS) for r in byday[d]]
        if len({r[0] for r in fit}) < 10:
            continue
        w = min(W, key=lambda w: sum(abs(w * s + (1 - w) * n - o) for _, s, n, o in fit))
        ws.append(w)
        per["wf w"][D] = (base, sum(abs(w * s + (1 - w) * n - o) for _, s, n, o in t), len(t))
    hs = holdout_start("h", b if b != "2-5" else "0-5", vs_served=not VS_MEAN)
    mae = sum(abs(s - o) for _, s, n, o in R) / len(R), sum(abs(n - o) for _, s, n, o in R) / len(R)
    print(f"\n== h {b}h ({days[0]}..{days[-1]}, n={len(R):,}) MAE served {mae[0]:.2f} nws {mae[1]:.2f}; wf served-weight {ws[-1] if ws else '-'} ==")
    for k, pd in per.items():
        print(f"  {k:<5} {verdict(day_block_gain({d: v for d, v in pd.items() if d >= hs}))[:170]}")
