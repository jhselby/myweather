"""cc + ECMWF IFS total cloud cover (previous-runs archive, live 1 h lag convention), vs URMA TCDC, 12-20.
Baseline = raw NBM (served at 6-23h). Candidates: e2 = mean(NBM, ECMWF); e3 = mean(NBM, weather.gov, ECMWF); n2 = mean(NBM, weather.gov) (control).
Fixed equal-weight means (no fit), scored with ship_rule day-block bootstrap on the same rows.

    PYTHONPATH=. .venv/bin/python -m analysis.cc_ecmwf_wf [--record]
"""
import collections
import json
import re
import sys
import urllib.parse
import urllib.request
from datetime import datetime

import numpy as np

from analysis.ship_rule import day_block_gain, record
from analysis.truth_compare import _urma, _utc_hour
from analysis.urma_blend_wf import LOG

BANDS = [("0-5", 0, 6), ("6-11", 6, 12), ("12-23", 12, 24), ("24-47", 24, 48)]


def ecmwf_cc():
    from weather_collector.config import LAT, LON
    from analysis.terminal_blend_field_fit import PREV_RUNS_URL, _ecmwf_key
    q = urllib.parse.urlencode({"latitude": LAT, "longitude": LON, "models": "ecmwf_ifs025", "timezone": "America/New_York",
                                "hourly": ",".join(f"cloud_cover_previous_day{n}" for n in (1, 2, 3)),
                                "start_date": "2026-10-20", "end_date": datetime.now().strftime("%Y-%m-%d")})
    with urllib.request.urlopen(f"{PREV_RUNS_URL}?{q}", timeout=90) as resp:
        h = json.load(resp)["hourly"]
    return {t[:13]: [None] + [h[f"cloud_cover_previous_day{n}"][i] for n in (1, 2, 3)] for i, t in enumerate(h["time"])}, _ecmwf_key


def load():
    ut = _urma("TCDC", "urma_truth_tcdc.json")
    eh, ekey = ecmwf_cc()
    rows = collections.defaultdict(lambda: collections.defaultdict(list))
    rx = re.compile(r'"field": ?"cc"')
    with open(LOG) as fh:
        for line in fh:
            if not rx.search(line):
                continue
            r = json.loads(line)
            vt, lead, nbm, nws = r.get("valid_time") or "", r.get("lead_h"), r.get("forecast_raw_nbm"), r.get("forecast_nws")
            b = next((n for n, lo, hi in BANDS if lead is not None and lo <= lead < hi), None)
            hr = _utc_hour(vt)
            if b is None or hr is None or None in (nbm, nws) or ut.get(hr) is None:
                continue
            e = eh.get(ekey(vt))
            e = e[1 if lead <= 17 else 2 if lead <= 41 else 3] if e else None
            if e is None:
                continue
            rows[b][vt[:10]].append((ut[hr], nbm, nws, e))
    return rows


def main(argv):
    rec = "--record" in argv
    rows = load()
    for band, _, _ in BANDS:
        arr = {d: np.array(v, dtype=float) for d, v in rows[band].items()}
        out = {k: {} for k in ("e2", "e3", "n2")}
        for d, a in arr.items():
            y, n, k, e = a.T
            base = np.abs(n - y).sum()
            for name, p in (("e2", (n + e) / 2), ("e3", (n + k + e) / 3), ("n2", (n + k) / 2)):
                out[name][d] = (base, np.abs(p - y).sum(), len(y))
        g = {k: day_block_gain(v) for k, v in out.items()}
        print(f"{band:6} {len(arr)} d  " + " | ".join(f"{k} {x['gain']:+.1f}% [{x['lo']:+.1f},{x['hi']:+.1f}] {x['wins']}/{x['days']}d" for k, x in g.items()))
        if rec:
            for k, x in g.items():
                record("cc_ecmwf_wf", f"cc {band} {k} vs raw NBM, URMA TCDC", x, False, "fixed equal-weight means")


if __name__ == "__main__":
    main(sys.argv[1:])
