"""pp (rain chance) walk-forward on RADAR truth (12-13). Rain since the 12-08 recalibration has been too sparse to grade the live
serve, so this rebuilds candidates on every past day with rules fitted only on earlier days and scores Brier vs MRMS
(1 h QPE >= 0.25 mm at the Cove).

Candidates per band (fit = prior FIT_DAYS days, FIT_GAP_DAYS gap, logistic on logits):
  served  = what is served now: Platt(HRRR) at 0-23h, mean(HRRR, weather.gov) at 24-47h
  nbm     = raw NBM
  hn_lr   = logistic on (logit HRRR, logit NBM)
  mean3   = mean(HRRR, NBM, weather.gov), unfitted
  hn_nws  = mean(hn_lr, weather.gov)
Baselines: weather.gov (the normal source) and served. Scored days = valid days >= SCORE_FROM (weather.gov pp stamped on every
hour since v0.7.127, 11-20) with >= 1 radar-wet hour; dry days are ties for any sane forecast.

    PYTHONPATH=. .venv/bin/python -m analysis.pp_blend_wf [--record]
"""
import collections
import json
import math
import re
import sys
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import numpy as np

from analysis.ship_rule import FIT_GAP_DAYS, day_block_gain, record, verdict
from analysis.urma_blend_wf import LOG

ET = ZoneInfo("America/New_York")
R = json.load(open("analysis/output/mrms_cove_hourly.json"))
BANDS = [("0-5", 1, 6), ("6-11", 6, 12), ("12-23", 12, 24), ("24-47", 24, 48)]
FIT_DAYS, SCORE_FROM = 30, "2026-11-22"


def lg(p):
    p = min(max(p / 100.0, 1e-3), 1 - 1e-3)
    return math.log(p / (1 - p))


def sig(z):
    return 1.0 / (1.0 + np.exp(-np.clip(z, -30, 30)))


def fit_lr(X, y, l2=1e-3, it=25):
    X = np.column_stack([X, np.ones(len(X))])
    w = np.zeros(X.shape[1])
    for _ in range(it):
        p = sig(X @ w)
        g = X.T @ (p - y) + l2 * w
        H = (X * (p * (1 - p))[:, None]).T @ X + l2 * np.eye(len(w))
        w -= np.linalg.solve(H, g)
    return w


def radar(vt):
    t = datetime.strptime(vt[:16], "%Y-%m-%dT%H:%M").replace(tzinfo=ET).astimezone(timezone.utc)
    v = R.get(t.strftime("%Y%m%d%H"))
    return None if v is None or v[0] is None else float(v[0] >= 0.25)


def load():
    rows = collections.defaultdict(list)   # band -> (day, hrrr, nbm, nws|None, y)
    rx = re.compile(r'"field": ?"pp"')
    with open(LOG) as fh:
        for line in fh:
            if not rx.search(line):
                continue
            r = json.loads(line)
            vt, lead = r.get("valid_time") or "", r.get("lead_h")
            b = next((n for n, lo, hi in BANDS if lead is not None and lo <= lead < hi), None)
            h, nb = r.get("forecast_l1"), r.get("forecast_raw_nbm")
            if b is None or h is None or nb is None or len(vt) < 16:
                continue
            y = radar(vt)
            if y is None:
                continue
            rows[b].append((vt[:10], float(h), float(nb), r.get("forecast_nws"), y))
    return rows


def run(do_record=False):
    rows = load()
    for b, _, _ in BANDS:
        R_ = rows[b]
        byday = collections.defaultdict(list)
        for r in R_:
            byday[r[0]].append(r)
        days = sorted(byday)
        per = collections.defaultdict(dict)   # cand -> day -> (brier sum, n)
        for D in days:
            t = [r for r in byday[D] if r[3] is not None]
            if D < SCORE_FROM or not t or not any(r[4] for r in t):
                continue
            d0 = datetime.strptime(D, "%Y-%m-%d")
            fit = [r for d in days if d0 - timedelta(days=FIT_DAYS + FIT_GAP_DAYS) <= datetime.strptime(d, "%Y-%m-%d")
                   < d0 - timedelta(days=FIT_GAP_DAYS) for r in byday[d]]
            if len(fit) < 200 or sum(r[4] for r in fit) < 10:
                continue
            fy = np.array([r[4] for r in fit])
            w1 = fit_lr(np.array([[lg(r[1])] for r in fit]), fy)
            w2 = fit_lr(np.array([[lg(r[1]), lg(r[2])] for r in fit]), fy)
            y = np.array([r[4] for r in t])
            H = np.array([r[1] for r in t]) / 100; N = np.array([r[2] for r in t]) / 100; W = np.array([float(r[3]) for r in t]) / 100
            lh = np.array([lg(r[1]) for r in t]); ln = np.array([lg(r[2]) for r in t])
            platt = sig(w1[0] * lh + w1[1])
            served = platt if b != "24-47" else (H + W) / 2
            hn = sig(w2[0] * lh + w2[1] * ln + w2[2])
            c = {"nws": W, "served": served, "nbm": N, "hn_lr": hn, "mean3": (H + N + W) / 3, "hn_nws": (hn + W) / 2}
            for k, v in c.items():
                per[k][D] = (float(((v - y) ** 2).sum()), len(y))
        if not per:
            print(f"pp {b}: no scored days"); continue
        nd = len(per["nws"]); wet = sum(1 for r in R_ if r[0] in per["nws"] and r[4] and r[3] is not None)
        print(f"\n== pp {b}: {nd} scored wet days from {SCORE_FROM}, {wet} radar-wet rows; Brier " +
              "  ".join(f"{k} {sum(v[0] for v in per[k].values()) / sum(v[1] for v in per[k].values()):.4f}" for k in per) + " ==")
        for base in ("nws", "served"):
            for k in per:
                if k == base or (base == "served" and k == "nws"):
                    continue
                g = day_block_gain({d: (per[base][d][0], per[k][d][0], per[k][d][1]) for d in per[k]})
                print(f"  {k:<7} vs {base:<6}: {verdict(g)[:150]}")
                if do_record and base == "served":
                    record("pp_blend_wf", f"pp {b} {k} vs served (radar Brier, walk-forward)", g)


if __name__ == "__main__":
    run("--record" in sys.argv)
