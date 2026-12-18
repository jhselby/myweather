"""wd walk-forward source blend scored against URMA direction (independent truth), the way ws_urmab/t_urmab were built.

Inputs per pair-log row (wd has no ECMWF column): HRRR (forecast_l1), raw NBM (forecast_raw_nbm), weather.gov (forecast_nws);
with --ecmwf a 4th input, ECMWF IFS wind_direction_10m from Open-Meteo's previous-runs archive (live 1 h lag convention).
Candidate: circular weighted mean with simplex weights (step 0.1) fit on the prior WIN valid days per lead band (FIT_GAP_DAYS gap),
minimising mean circular error vs URMA 10 m direction (hours with URMA wind >= WD_OPEN_MPH), scored on the next day.
Baseline: the shipped recipe, circular mean(weather.gov, raw NBM) (v0.7.192), on identical rows. Also reported vs weather.gov alone.
Results go through ship_rule (day-block bootstrap, holdout days) and the ledger with --record.

    PYTHONPATH=. .venv/bin/python -m analysis.wd_blend_wf [--ecmwf] [--record]
"""
import collections
import itertools
import json
import re
import sys

import numpy as np

from analysis.ship_rule import FIT_GAP_DAYS, day_block_gain, record, verdict
from analysis.truth_compare import WD_OPEN_MPH, _urma, _urma_dir, _utc_hour
from analysis.urma_blend_wf import LOG

BANDS = [("0-5", 0, 6), ("6-11", 6, 12), ("12-23", 12, 24), ("24-47", 24, 48)]
WIN, MIN_N = 14, 300
def grid(k):
    return np.array([[x / 10 for x in c] + [(10 - sum(c)) / 10] for c in itertools.product(range(11), repeat=k - 1) if sum(c) <= 10])


GRID = {3: grid(3), 4: grid(4)}
SRC = ("forecast_l1", "forecast_raw_nbm", "forecast_nws")


def ecmwf_dir():
    import urllib.parse
    import urllib.request
    from datetime import datetime, timedelta
    from weather_collector.config import LAT, LON
    from analysis.terminal_blend_field_fit import PREV_RUNS_URL, _ecmwf_key
    q = urllib.parse.urlencode({"latitude": LAT, "longitude": LON, "models": "ecmwf_ifs025", "timezone": "America/New_York",
                                "hourly": ",".join(f"wind_direction_10m_previous_day{n}" for n in (1, 2, 3)),
                                "start_date": "2026-08-20", "end_date": datetime.now().strftime("%Y-%m-%d")})
    with urllib.request.urlopen(f"{PREV_RUNS_URL}?{q}", timeout=90) as resp:
        h = json.load(resp)["hourly"]
    return {t[:13]: [None] + [h[f"wind_direction_10m_previous_day{n}"][i] for n in (1, 2, 3)] for i, t in enumerate(h["time"])}, _ecmwf_key


def load(use_e=False):
    ud, uw = _urma_dir(), _urma("WIND", "urma_truth_wind.json")
    rx = re.compile(r'"field": ?"wd"')
    eh, ekey = ecmwf_dir() if use_e else ({}, None)
    rows = collections.defaultdict(lambda: collections.defaultdict(list))   # band -> day -> [(truth, h, n, w)]
    with open(LOG) as fh:
        for line in fh:
            if not rx.search(line):
                continue
            r = json.loads(line)
            vt, lead = r.get("valid_time") or "", r.get("lead_h")
            b = next((n for n, lo, hi in BANDS if lead is not None and lo <= lead < hi), None)
            hr = _utc_hour(vt)
            v = [r.get(k) for k in SRC]
            if b is None or hr is None or None in v or ud.get(hr) is None or (uw.get(hr) or 0) < WD_OPEN_MPH:
                continue
            if use_e:
                e = eh.get(ekey(vt))
                e = e[1 if lead <= 17 else 2 if lead <= 41 else 3] if e else None
                if e is None:
                    continue
                v.append(e)
            rows[b][vt[:10]].append((ud[hr], *v))
    return rows


def wmean(w, *src):
    """Circular weighted mean of the source arrays under weights w; returns degrees."""
    s = sum(wi * np.sin(np.radians(x)) for wi, x in zip(w, src))
    c = sum(wi * np.cos(np.radians(x)) for wi, x in zip(w, src))
    return np.degrees(np.arctan2(s, c)) % 360


def cerr(p, y):
    return np.abs((p - y + 180) % 360 - 180)


def main(argv):
    rec = "--record" in argv
    use_e = "--ecmwf" in argv
    rows = load(use_e)
    K = 4 if use_e else 3
    for band, _, _ in BANDS:
        per = rows[band]
        days = sorted(per)
        arr = {d: np.array(per[d], dtype=float) for d in days}
        vs_base, vs_nws, wsum = {}, {}, np.zeros(K); nw = 0
        for i, d in enumerate(days):
            fit_days = [x for x in days[:max(0, i - FIT_GAP_DAYS)] if x >= days[max(0, i - FIT_GAP_DAYS - WIN)]][-WIN:]
            tr = np.vstack([arr[x] for x in fit_days]) if fit_days else np.empty((0, K + 1))
            if len(tr) < MIN_N:
                continue
            y, *src = tr.T
            loss = [cerr(wmean(w, *src), y).mean() for w in GRID[K]]
            w = GRID[K][int(np.argmin(loss))]
            wsum += w; nw += 1
            y, *src = arr[d].T
            h, n, k = src[:3]
            cand = cerr(wmean(w, *src), y).sum()
            base = cerr(wmean(np.array([0, .5, .5]), h, n, k), y).sum()
            nws = cerr(k, y).sum()
            vs_base[d] = (base, cand, len(y)); vs_nws[d] = (nws, cand, len(y))
        if not vs_base:
            print(band, "no scored days"); continue
        gb, gn = day_block_gain(vs_base), day_block_gain(vs_nws)
        print(f"{band:6} mean w [hrrr,nbm,nws{',ecmwf' if use_e else ''}]={np.round(wsum / nw, 2)}  vs mean(nws,nbm) {gb['gain']:+.1f}% [{gb['lo']:+.1f},{gb['hi']:+.1f}] "
              f"{gb['wins']}/{gb['days']} d {verdict(gb) if callable(verdict) else ''} | vs weather.gov {gn['gain']:+.1f}% [{gn['lo']:+.1f},{gn['hi']:+.1f}]")
        if rec:
            record("wd_blend_wf_ecmwf" if use_e else "wd_blend_wf", f"wd {band} WF {K}-way circular blend vs mean(nws,nbm), URMA dir", gb, False,
                   f"mean weights {np.round(wsum / nw, 2).tolist()}; vs weather.gov {gn['gain']:+.1f}% [{gn['lo']:+.1f},{gn['hi']:+.1f}]")


if __name__ == "__main__":
    main(sys.argv[1:])
