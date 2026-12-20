"""pa (rain amount, inches/h) + ECMWF IFS hourly precipitation, vs MRMS 1 h QPE at the Cove (the losing list's pa truth, MAE), 12-20.
Baseline = raw NBM. Candidates (fixed, no fit): e = ECMWF alone, m2 = mean(NBM, ECMWF), m3 = mean(NBM, weather.gov, ECMWF) when weather.gov is logged,
n2 = mean(NBM, weather.gov) (control, the served 12-23 recipe). Day-block bootstrap on the same rows.

    PYTHONPATH=. .venv/bin/python -m analysis.pa_ecmwf_wf [--record]
"""
import collections
import json
import re
import sys

import numpy as np

from analysis.losing_list import _mrms_in
from analysis.pp_ecmwf_wf import ecmwf_precip
from analysis.ship_rule import day_block_gain, record
from analysis.terminal_blend_field_fit import _ecmwf_key
from analysis.truth_compare import _utc_hour
from analysis.urma_blend_wf import LOG

BANDS = [("0-5", 0, 6), ("6-11", 6, 12), ("12-23", 12, 24), ("24-47", 24, 48)]


def load():
    tr, eh = _mrms_in(), ecmwf_precip()
    rows = collections.defaultdict(lambda: collections.defaultdict(list))
    rx = re.compile(r'"field": ?"pa"')
    with open(LOG) as fh:
        for line in fh:
            if not rx.search(line):
                continue
            r = json.loads(line)
            vt, lead, nbm, nws = r.get("valid_time") or "", r.get("lead_h"), r.get("forecast_raw_nbm"), r.get("forecast_nws")
            b = next((n for n, lo, hi in BANDS if lead is not None and lo <= lead < hi), None)
            hr = _utc_hour(vt)
            y = tr.get(hr) if hr else None
            if b is None or nbm is None or y is None or vt[:10] >= "2026-12-20":
                continue
            e = eh.get(_ecmwf_key(vt))
            e = e[1 if lead <= 17 else 2 if lead <= 41 else 3] if e else None
            if e is None:
                continue
            rows[b][vt[:10]].append((y, nbm, nws if nws is not None else np.nan, e))
    return rows


def main(argv):
    rec = "--record" in argv
    rows = load()
    for band, _, _ in BANDS:
        arr = {d: np.array(v, dtype=float) for d, v in rows[band].items()}
        names = ("e", "m2", "m3", "n2")
        out = {k: {} for k in names}
        for d, a in arr.items():
            y, n, k, e = a.T
            k = np.where(np.isnan(k), n, k)   # weather.gov missing: falls back to NBM (control only)
            base = np.abs(n - y).sum()
            for name, p in (("e", e), ("m2", (n + e) / 2), ("m3", (n + k + e) / 3), ("n2", (n + k) / 2)):
                out[name][d] = (base, np.abs(p - y).sum(), len(y))
        g = {k: day_block_gain(v) for k, v in out.items()}
        print(f"{band:6} {len(arr)} d  " + " | ".join(f"{k} {x['gain']:+.1f}% [{x['lo']:+.1f},{x['hi']:+.1f}] {x['wins']}/{x['days']}d" for k, x in g.items()))
        if rec:
            for k, x in g.items():
                record("pa_ecmwf_wf", f"pa {band} {k} vs raw NBM, MRMS in, MAE", x, False, "fixed equal-weight means, all days")


if __name__ == "__main__":
    main(sys.argv[1:])
