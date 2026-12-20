"""wg (gust) + ECMWF IFS wind_gusts_10m, walk-forward vs URMA gust (open directions only), 12-20.
Baseline = raw NBM gust (what wg serves, parity with it in every band). Candidates per lead band:
  e_mean = mean(raw NBM, ECMWF)      e_w = w*ECMWF + (1-w)*NBM, w on a 0.1 grid fit on the prior WIN valid days (FIT_GAP_DAYS gap), MAE
ECMWF from Open-Meteo previous-runs (live 1 h lag convention), mph. Scored with ship_rule day-block bootstrap.

    PYTHONPATH=. .venv/bin/python -m analysis.wg_ecmwf_wf [--record]
"""
import collections
import json
import re
import sys
import urllib.parse
import urllib.request
from datetime import datetime

import numpy as np

from analysis._truth import wind_open
from analysis.ship_rule import FIT_GAP_DAYS, day_block_gain, record, verdict
from analysis.truth_compare import _urma, _utc_hour
from analysis.urma_blend_wf import LOG

BANDS = [("0-5", 0, 6), ("6-11", 6, 12), ("12-23", 12, 24), ("24-47", 24, 48)]
WIN, MIN_N = 14, 150
MODEL = "gfs_seamless"   # ecmwf_ifs025 has no previous-runs gust (all null, 12-20)
WG = np.array([i / 10 for i in range(11)])


def ecmwf_gust():
    from weather_collector.config import LAT, LON
    from analysis.terminal_blend_field_fit import PREV_RUNS_URL, _ecmwf_key
    q = urllib.parse.urlencode({"latitude": LAT, "longitude": LON, "models": MODEL, "timezone": "America/New_York",
                                "wind_speed_unit": "mph",
                                "hourly": ",".join(f"wind_gusts_10m_previous_day{n}" for n in (1, 2, 3)),
                                "start_date": "2026-08-20", "end_date": datetime.now().strftime("%Y-%m-%d")})
    with urllib.request.urlopen(f"{PREV_RUNS_URL}?{q}", timeout=90) as resp:
        h = json.load(resp)["hourly"]
    return {t[:13]: [None] + [h[f"wind_gusts_10m_previous_day{n}"][i] for n in (1, 2, 3)] for i, t in enumerate(h["time"])}, _ecmwf_key


def load():
    ug = _urma("GUST", "urma_truth_gust.json")
    eh, ekey = ecmwf_gust()
    rows = collections.defaultdict(lambda: collections.defaultdict(list))   # band -> day -> [(truth, nbm, ecmwf)]
    rx = re.compile(r'"field": ?"wg"')
    with open(LOG) as fh:
        for line in fh:
            if not rx.search(line):
                continue
            r = json.loads(line)
            vt, lead, nbm = r.get("valid_time") or "", r.get("lead_h"), r.get("forecast_raw_nbm")
            b = next((n for n, lo, hi in BANDS if lead is not None and lo <= lead < hi), None)
            hr = _utc_hour(vt)
            if b is None or hr is None or nbm is None or ug.get(hr) is None or not wind_open(r):
                continue
            e = eh.get(ekey(vt))
            e = e[1 if lead <= 17 else 2 if lead <= 41 else 3] if e else None
            if e is None:
                continue
            rows[b][vt[:10]].append((ug[hr], nbm, e))
    return rows


def main(argv):
    rec = "--record" in argv
    rows = load()
    for band, _, _ in BANDS:
        per = rows[band]
        days = sorted(per)
        arr = {d: np.array(per[d], dtype=float) for d in days}
        vm, vw, wsum, nw = {}, {}, 0.0, 0
        for i, d in enumerate(days):
            fit = [x for x in days[:max(0, i - FIT_GAP_DAYS)] if x >= days[max(0, i - FIT_GAP_DAYS - WIN)]][-WIN:]
            tr = np.vstack([arr[x] for x in fit]) if fit else np.empty((0, 3))
            if len(tr) < MIN_N:
                continue
            y, n, e = tr.T
            w = WG[int(np.argmin([np.abs(wi * e + (1 - wi) * n - y).mean() for wi in WG]))]
            wsum += w; nw += 1
            y, n, e = arr[d].T
            base = np.abs(n - y).sum()
            vm[d] = (base, np.abs((n + e) / 2 - y).sum(), len(y))
            vw[d] = (base, np.abs(w * e + (1 - w) * n - y).sum(), len(y))
        if not vm:
            print(band, "no scored days"); continue
        gm, gw = day_block_gain(vm), day_block_gain(vw)
        print(f"{band:6} {len(vm)} d  mean(nbm,ecmwf) {gm['gain']:+.1f}% [{gm['lo']:+.1f},{gm['hi']:+.1f}] {gm['wins']}/{gm['days']} d | "
              f"fitted w(ecmwf)={wsum / nw:.2f} {gw['gain']:+.1f}% [{gw['lo']:+.1f},{gw['hi']:+.1f}] {gw['wins']}/{gw['days']} d")
        if rec:
            record("wg_model_gust_wf", f"wg {band} mean(raw NBM, {MODEL} gust) vs raw NBM, URMA gust open dirs", gm, False,
                   f"fitted w {wsum / nw:.2f} {gw['gain']:+.1f}% [{gw['lo']:+.1f},{gw['hi']:+.1f}]")


if __name__ == "__main__":
    main(sys.argv[1:])
