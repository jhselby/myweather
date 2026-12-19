"""pp (rain chance) + ECMWF IFS hourly precipitation, walk-forward on RADAR truth (12-19). Same rows, truth, fit window and scoring as
analysis/pp_blend_wf.py; adds ECMWF precipitation (Open-Meteo previous-runs archive, live 1 h lag convention) as an input.

Candidates per band (fit = prior FIT_DAYS days, FIT_GAP_DAYS gap):
  served  = Platt(HRRR) at 0-23h, mean(HRRR, weather.gov) at 24-47h
  e_lr    = logistic on (logit HRRR, ECMWF precip feature)
  e_lr_nws= mean(e_lr, weather.gov)
  served_e= mean(served, e_lr)             (weather.gov is not part of served at 0-23h)
  e3      = mean(served, e_lr, weather.gov)
  s_nws   = mean(served, weather.gov)   (control: no ECMWF)
Baselines: weather.gov and served. Scored days = >= 1 radar-wet hour, valid day >= SCORE_FROM.

    PYTHONPATH=. .venv/bin/python -m analysis.pp_ecmwf_wf [--record]
"""
import collections
import json
import math
import re
import sys
import urllib.parse
import urllib.request
from datetime import datetime, timedelta

import numpy as np

from analysis.pp_blend_wf import BANDS, FIT_DAYS, SCORE_FROM, fit_lr, lg, radar, sig
from analysis.ship_rule import FIT_GAP_DAYS, day_block_gain, record, verdict
from analysis.terminal_blend_field_fit import PREV_RUNS_URL, _ecmwf_key
from analysis.urma_blend_wf import LOG


def ecmwf_precip():
    from weather_collector.config import LAT, LON
    q = urllib.parse.urlencode({"latitude": LAT, "longitude": LON, "models": "ecmwf_ifs025", "timezone": "America/New_York",
                                "precipitation_unit": "inch",
                                "hourly": ",".join(f"precipitation_previous_day{n}" for n in (1, 2, 3)),
                                "start_date": "2026-10-20", "end_date": datetime.now().strftime("%Y-%m-%d")})
    with urllib.request.urlopen(f"{PREV_RUNS_URL}?{q}", timeout=90) as resp:
        h = json.load(resp)["hourly"]
    return {t[:13]: [None] + [h[f"precipitation_previous_day{n}"][i] for n in (1, 2, 3)] for i, t in enumerate(h["time"])}


def pf(x):
    return math.log1p(100.0 * max(x, 0.0))   # 0 -> 0, 0.01 in -> 0.69, 0.1 in -> 2.4


def load():
    eh = ecmwf_precip()
    rows = collections.defaultdict(list)   # band -> (day, hrrr, nws, ecmwf feature, y)
    rx = re.compile(r'"field": ?"pp"')
    with open(LOG) as fh:
        for line in fh:
            if not rx.search(line):
                continue
            r = json.loads(line)
            vt, lead = r.get("valid_time") or "", r.get("lead_h")
            b = next((n for n, lo, hi in BANDS if lead is not None and lo <= lead < hi), None)
            h, nw = r.get("forecast_l1"), r.get("forecast_nws")
            if b is None or h is None or nw is None or len(vt) < 16:
                continue
            y = radar(vt)
            e = eh.get(_ecmwf_key(vt))
            e = e[1 if lead <= 17 else 2 if lead <= 41 else 3] if e else None
            if y is None or e is None:
                continue
            rows[b].append((vt[:10], float(h), float(nw), pf(e), y))
    return rows


def run(do_record=False):
    rows = load()
    for b, _, _ in BANDS:
        byday = collections.defaultdict(list)
        for r in rows[b]:
            byday[r[0]].append(r)
        days = sorted(byday)
        per = collections.defaultdict(dict)
        for D in days:
            t = byday[D]
            if D < SCORE_FROM or not any(r[4] for r in t):
                continue
            d0 = datetime.strptime(D, "%Y-%m-%d")
            fit = [r for d in days if d0 - timedelta(days=FIT_DAYS + FIT_GAP_DAYS) <= datetime.strptime(d, "%Y-%m-%d")
                   < d0 - timedelta(days=FIT_GAP_DAYS) for r in byday[d]]
            if len(fit) < 200 or sum(r[4] for r in fit) < 10:
                continue
            fy = np.array([r[4] for r in fit])
            w1 = fit_lr(np.array([[lg(r[1])] for r in fit]), fy)
            w2 = fit_lr(np.array([[lg(r[1]), r[3]] for r in fit]), fy)
            y = np.array([r[4] for r in t])
            H = np.array([r[1] for r in t]) / 100; W = np.array([float(r[2]) for r in t]) / 100
            lh = np.array([lg(r[1]) for r in t]); ef = np.array([r[3] for r in t])
            served = sig(w1[0] * lh + w1[1]) if b != "24-47" else (H + W) / 2
            e_lr = sig(w2[0] * lh + w2[1] * ef + w2[2])
            c = {"nws": W, "served": served, "e_lr": e_lr, "e_lr_nws": (e_lr + W) / 2, "served_e": (served + e_lr) / 2,
                 "e3": (served + e_lr + W) / 3, "s_nws": (served + W) / 2}
            for k, v in c.items():
                per[k][D] = (float(((v - y) ** 2).sum()), len(y))
        if not per:
            print(f"pp {b}: no scored days"); continue
        nd = len(per["nws"])
        print(f"\n== pp {b}: {nd} scored wet days from {SCORE_FROM}; Brier " +
              "  ".join(f"{k} {sum(v[0] for v in per[k].values()) / sum(v[1] for v in per[k].values()):.4f}" for k in per) + " ==")
        for base in ("nws", "served"):
            for k in per:
                if k == base or (base == "served" and k == "nws"):
                    continue
                g = day_block_gain({d: (per[base][d][0], per[k][d][0], per[k][d][1]) for d in per[k]})
                print(f"  {k:<9} vs {base:<6}: {verdict(g)[:150]}")
                if do_record and base == "served":
                    record("pp_ecmwf_wf", f"pp {b} {k} vs served (radar Brier, walk-forward)", g)


if __name__ == "__main__":
    run("--record" in sys.argv)
