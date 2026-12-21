"""Fit the t residual GBM on all valid days through yesterday and export it as plain JSON for the collector (12-20, v0.7.221+).
Same rows, features and hyper-parameters as analysis/resid_gbm_wf.py (walk-forward test). Trees are written as flat node lists so the
collector evaluates them in pure Python (no sklearn at runtime); --check proves the evaluator equals sklearn predict.

  node = [feature, threshold, missing_go_to_left, left, right, value]; feature -1 = leaf (value).

    PYTHONPATH=. .venv/bin/python analysis/t_resid_gbm_fit.skip.py [--check]   (manual refit; .skip so the digest never refits it)
Rows whose applied layer is the GBM itself (tgbm) use forecast_urmab as the base (what served before the residual), so a refit never learns
on top of its own correction.
"""
import json
import sys
from datetime import datetime
from pathlib import Path

import numpy as np
from sklearn.ensemble import HistGradientBoostingRegressor

from analysis import resid_gbm_wf as w

OUT = Path(__file__).resolve().parent.parent / "weather_collector" / "data" / "t_resid_gbm.json"
SHRINK = 0.5
NAMES = ["served", "nbm", "hrrr", "nws", "d_nbm", "d_hrrr", "d_nws", "lead", "hour", "ws", "wd_sin", "wd_cos", "cc", "solar", "ptrend", "precip", "flow", "syn"]


def export(model, through):
    trees = []
    for it in model._predictors:
        nd = it[0].nodes
        trees.append([[-1 if n["is_leaf"] else int(n["feature_idx"]), float(n["num_threshold"]), bool(n["missing_go_to_left"]),
                       int(n["left"]), int(n["right"]), float(n["value"])] for n in nd])
    return {"features": NAMES, "base": float(model._baseline_prediction.ravel()[0]), "trees": trees, "shrink": SHRINK,
            "flow": w.FLOW, "syn": w.SYN, "fit_through": through, "bands": "6-47",
            "note": "residual = URMA t - served t; served t + shrink * predict(features). analysis/t_resid_gbm_fit.py"}


def predict(doc, x):
    tot = doc["base"]
    for tr in doc["trees"]:
        i = 0
        while True:
            f, thr, ml, l, r, v = tr[i]
            if f < 0:
                tot += v
                break
            xv = x[f]
            i = l if (xv != xv and ml) or (xv == xv and xv <= thr) else r
    return tot


def main(argv):
    rows = w.load("t")
    today = datetime.now().strftime("%Y-%m-%d")
    rows = [r for r in rows if r[0] < today]
    X = np.array([r[4] for r in rows], dtype=float)
    Y = np.array([r[2] for r in rows]); S = np.array([r[3] for r in rows])
    m = HistGradientBoostingRegressor(max_depth=3, max_iter=150, learning_rate=0.05, min_samples_leaf=300,
                                      l2_regularization=5.0, random_state=0).fit(X, Y - S)
    doc = export(m, max(r[0] for r in rows))
    if "--check" in argv:
        idx = np.random.RandomState(0).choice(len(X), 2000, replace=False)
        err = max(abs(predict(doc, X[i].tolist()) - m.predict(X[i:i + 1])[0]) for i in idx)
        print(f"max |pure-python - sklearn| over 2000 rows: {err:.2e}")
        assert err < 1e-6
    OUT.write_text(json.dumps(doc, separators=(",", ":")))
    print(f"wrote {OUT} ({OUT.stat().st_size // 1024} kB), {len(rows)} rows through {doc['fit_through']}, flow={w.FLOW} syn={len(w.SYN)} codes")


if __name__ == "__main__":
    main(sys.argv[1:])
