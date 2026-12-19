"""Fit the pp_ecmwf table (12-19): logistic on (logit HRRR pp, ECMWF precip feature) per band, last FIT_DAYS days of radar-truth rows.
Prints {band: [a_hrrr, b_ecmwf, c]} and, with --write, stores it as "pp_ecmwf" in weather_collector/data/urma_blend_serve.json
(then `make push-serve-switches`). Static like pp_cal: refit by hand when the pp_ecmwf read says it drifted.

    PYTHONPATH=. .venv/bin/python -m analysis.pp_ecmwf_fit [--write]
"""
import collections
import json
import sys

import numpy as np

from analysis.pp_ecmwf_wf import FIT_DAYS, fit_lr, lg, load

BANDS = ("12-23", "24-47")


def main(write):
    rows = load()
    out = {}
    for b in BANDS:
        days = sorted({r[0] for r in rows[b]})[-FIT_DAYS:]
        fit = [r for r in rows[b] if r[0] in days]
        y = np.array([r[4] for r in fit])
        w = fit_lr(np.array([[lg(r[1]), r[3]] for r in fit]), y)
        out[b] = [round(float(x), 4) for x in w]
        print(b, out[b], f"n={len(fit)} wet={int(y.sum())} days {days[0]}..{days[-1]}")
    if write:
        p = "weather_collector/data/urma_blend_serve.json"
        doc = json.load(open(p))
        txt = open(p).read()
        if '"pp_ecmwf"' in txt:
            doc["pp_ecmwf"] = out
            open(p, "w").write(json.dumps(doc))
        else:
            doc["pp_ecmwf"] = out
            open(p, "w").write(json.dumps(doc))
        print("written")


if __name__ == "__main__":
    main("--write" in sys.argv)
