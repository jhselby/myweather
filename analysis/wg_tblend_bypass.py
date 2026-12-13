"""wg: served (terminal blend, ~20% HRRR) vs raw NBM vs mean(raw NBM, weather.gov), truth = URMA gust, open directions only.
v0.7.141 meant to serve raw NBM gusts, but the terminal blend still mixes in HRRR. Holdout = valid days after the 11-23 serve
change per band (ship_rule.holdout_start). Writes ledger rows with --record.

    PYTHONPATH=. .venv/bin/python -m analysis.wg_tblend_bypass [--record]
"""
import collections
import json
import re
import sys

from analysis._truth import wind_open
from analysis.ship_rule import day_block_gain, holdout_start, record, verdict
from analysis.truth_compare import _urma, _utc_hour
from analysis.urma_blend_wf import LOG

BANDS = [("0-5", 0, 6), ("6-11", 6, 12), ("12-23", 12, 24), ("24-47", 24, 48)]
U = _urma("GUST", "urma_truth_gust.json")
rx = re.compile(r'"field": ?"wg"')
per = {c: collections.defaultdict(lambda: collections.defaultdict(lambda: [0.0, 0.0, 0])) for c in ("raw_nbm", "nbm_nws")}
with open(LOG) as fh:
    for line in fh:
        if not rx.search(line):
            continue
        r = json.loads(line)
        vt, lead = r.get("valid_time") or "", r.get("lead_h")
        b = next((n for n, lo, hi in BANDS if lead is not None and lo <= lead < hi), None)
        if b is None or vt[:10] < holdout_start("wg", b) or not wind_open(r):
            continue
        tr = U.get(_utc_hour(vt))
        ap = r.get("applied_layer")
        sv = r.get("forecast_" + ap) if ap else None
        if sv is None:
            sv = r.get("forecast")
        nb, nws = r.get("forecast_raw_nbm"), r.get("forecast_nws")
        if None in (tr, sv, nb):
            continue
        for c, v in (("raw_nbm", nb), ("nbm_nws", None if nws is None else (nb + nws) / 2)):
            if v is None:
                continue
            a = per[c][b][vt[:10]]
            a[0] += abs(sv - tr); a[1] += abs(v - tr); a[2] += 1
for c in per:
    for b, _, _ in BANDS:
        g = day_block_gain({d: tuple(v) for d, v in per[c][b].items()})
        print(f"wg {b:>5} {c:8} vs served: {verdict(g)}")
        if "--record" in sys.argv:
            record("wg_tblend_bypass", f"wg {b} {c} vs served (URMA open)", g)
