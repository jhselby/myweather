"""Fit the t residual GBM and export it as plain JSON for the collector (v0.7.222; in the cloud refitter since v0.7.225).

Same rows, features and hyper-parameters as analysis/resid_gbm_wf.py (walk-forward test). Trees are written as flat node lists so the
collector evaluates them in pure Python (no sklearn at runtime); every fit checks the evaluator equals sklearn predict on 2,000 rows.

  node = [feature, threshold, missing_go_to_left, left, right, value]; feature -1 = leaf (value).

Lives in refitter/, not analysis/, so the morning digest never runs it (12-21: as analysis/t_resid_gbm_fit.py it refit the table every
morning and a deploy shipped that). The refitter calls fit() daily against the backstamped pair log in GCS (~2 GB); by hand:
    PYTHONPATH=. .venv/bin/python -m refitter.t_resid_gbm_fit
Rows whose applied layer is the GBM itself (tgbm) use forecast_urmab as the base (what served before the residual), so a refit never
learns on top of its own correction.
"""
import json
import os
import sys
from datetime import datetime
from pathlib import Path

import numpy as np
from sklearn.ensemble import HistGradientBoostingRegressor

from analysis import resid_gbm_wf as w

OUT = Path(__file__).resolve().parent.parent / "weather_collector" / "data" / "t_resid_gbm.json"
SHRINK = 0.5
NAMES = ["served", "nbm", "hrrr", "nws", "d_nbm", "d_hrrr", "d_nws", "lead", "hour", "ws", "wd_sin", "wd_cos", "cc", "solar", "ptrend", "precip", "flow", "syn"]


def export(model, through, n_rows, note="residual = URMA t - served t; served t + shrink * predict(features). refitter/t_resid_gbm_fit.py"):
    trees = []
    for it in model._predictors:
        nd = it[0].nodes
        trees.append([[-1 if n["is_leaf"] else int(n["feature_idx"]), float(n["num_threshold"]), bool(n["missing_go_to_left"]),
                       int(n["left"]), int(n["right"]), float(n["value"])] for n in nd])
    return {"features": NAMES, "base": float(model._baseline_prediction.ravel()[0]), "trees": trees, "shrink": SHRINK,
            "flow": w.FLOW, "syn": w.SYN, "fit_through": through, "bands": "6-47", "n_rows_kept": n_rows,
            "fitted_at": datetime.now().strftime("%Y-%m-%dT%H:%M"),
            "note": note}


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


def _log():
    if os.environ.get("MYWEATHER_CACHE_MODE") == "gcs":   # the refitter: the backstamped log, the rows the walk-forward tested on
        from analysis._cache import PAIR_LOG_BACKSTAMP_URL, cached_path   # (12-21: the rolling live log has ~1/4 of the rows)
        return cached_path(PAIR_LOG_BACKSTAMP_URL)
    return None   # on the Mac: resid_gbm_wf.LOG (backstamped)


def fit():
    from analysis.urma_blend_table_fit import GCS_STORE_T_LONG   # cloud: long t truth (the 25-day store would cut rows ~5x)
    return _fit(w.load("t", _log(), GCS_STORE_T_LONG if os.environ.get("MYWEATHER_CACHE_MODE") == "gcs" else None), OUT)


def fit_h():
    """Humidity residual (v0.7.238): truth is the pair log's own Mesonet humidity (observed_stations)."""
    return _fit(w.load("h", _log()), OUT.with_name("h_resid_gbm.json"),
                note="residual = Mesonet h - served h; served h + shrink * predict(features). refitter/t_resid_gbm_fit.fit_h")


def fit_sr():
    """Solar residual (v0.7.240): daylight rows only (sr_resid_gbm.daylight, applied in resid_gbm_wf.load), truth is the logged station solar."""
    return _fit(w.load("sr", _log()), OUT.with_name("sr_resid_gbm.json"),
                note="residual = observed sr - served sr, daylight; served sr + shrink * predict(features). refitter/t_resid_gbm_fit.fit_sr")


def fit_wg():
    """Gust residual (v0.7.243): URMA gust truth, open wind directions only (resid_gbm_wf.load)."""
    from analysis.urma_blend_table_fit import GCS_STORE_GUST_LONG   # cloud: long gust truth, as for t
    return _fit(w.load("wg", _log(), GCS_STORE_GUST_LONG if os.environ.get("MYWEATHER_CACHE_MODE") == "gcs" else None),
                OUT.with_name("wg_resid_gbm.json"), note="residual = URMA gust - served wg; served wg + shrink * predict(features). refitter/t_resid_gbm_fit.fit_wg")


def _fit(rows, out, **kw):
    today = datetime.now().strftime("%Y-%m-%d")
    rows = [r for r in rows if r[0] < today]
    X = np.array([r[4] for r in rows], dtype=float)
    X[:, np.isnan(X).all(axis=0)] = 0.0   # a source the field never carries (sr has no weather.gov) would crash the binning
    Y = np.array([r[2] for r in rows]); S = np.array([r[3] for r in rows])
    m = HistGradientBoostingRegressor(max_depth=3, max_iter=150, learning_rate=0.05, min_samples_leaf=300,
                                      l2_regularization=5.0, random_state=0).fit(X, Y - S)
    doc = export(m, max(r[0] for r in rows), len(rows), **kw)
    idx = np.random.RandomState(0).choice(len(X), min(2000, len(X)), replace=False)
    err = max(abs(predict(doc, X[i].tolist()) - m.predict(X[i:i + 1])[0]) for i in idx)
    if err > 1e-6:
        raise RuntimeError(f"pure-python evaluator differs from sklearn by {err:.2e}")
    out.write_text(json.dumps(doc, separators=(",", ":")))
    print(f"wrote {out} ({out.stat().st_size // 1024} kB), {len(rows)} rows through {doc['fit_through']}, evaluator max diff {err:.1e}",
          flush=True)
    return doc


if __name__ == "__main__":
    fit()
    fit_h()
    fit_sr()
    fit_wg()
