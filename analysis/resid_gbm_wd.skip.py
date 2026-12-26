"""Wind direction residual model, walk-forward (12-26). Same recipe as resid_gbm_wf, but the target is the signed circular
difference URMA - served (deg, -180..180). Scored on URMA wind >= WD_OPEN_MPH against served (and, second truth, logged observed).

    PYTHONPATH=. .venv/bin/python analysis/resid_gbm_wd.skip.py
"""
import json
from datetime import datetime

import numpy as np
from sklearn.ensemble import HistGradientBoostingRegressor

from analysis.ship_rule import FIT_GAP_DAYS, day_block_gain, holdout_start
from analysis.truth_compare import WD_OPEN_MPH, _urma, _urma_dir, _utc_hour
from analysis.urma_blend_wf import LOG

BANDS = [("0-1", 0, 2), ("2-5", 2, 6), ("6-11", 6, 12), ("12-23", 12, 24), ("24-47", 24, 48)]


def diff(a, b):
    return (a - b + 180) % 360 - 180


D, W = _urma_dir(), _urma("WIND", "urma_truth_wind.json")
rows = []
for line in open(LOG):
    if '"wd"' not in line:
        continue
    r = json.loads(line)
    if r.get("field") != "wd":
        continue
    L, vt, ap = r.get("lead_h"), r.get("valid_time") or "", r.get("applied_layer")
    b = next((n for n, lo, hi in BANDS if L is not None and lo <= L < hi), None)
    hr = _utc_hour(vt)
    sv = r.get(f"forecast_{ap}") if ap else None
    sv = r.get("forecast") if sv is None else sv
    if b is None or sv is None or D.get(hr) is None or (W.get(hr) or 0) < WD_OPEN_MPH or vt[:10] >= datetime.now().strftime("%Y-%m-%d"):
        continue
    s = r.get("state_fc") or {}
    n = lambda k: np.nan if s.get(k) is None else float(s[k])
    d = lambda k: np.nan if r.get(k) is None else diff(r[k], sv)
    x = [np.sin(np.radians(sv)), np.cos(np.radians(sv)), d("forecast_raw_nbm"), d("forecast_l1"), d("forecast_nws"), d("forecast_ecmwf"),
         L, int(vt[11:13]), n("wind_speed"), n("cloud_cover"), n("solar_wm2"), n("pressure_trend_hpa_3h")]
    rows.append((vt[:10], b, D[hr], sv, x, r.get("observed")))
days = sorted({r[0] for r in rows})
X = np.array([r[4] for r in rows], dtype=float)
T = np.array([diff(r[2], r[3]) for r in rows])
idx = {d: [i for i, r in enumerate(rows) if r[0] == d] for d in days}
res, model, at = {}, None, None
for i, d in enumerate(days):
    past = days[:max(0, i - FIT_GAP_DAYS)]
    if len(past) < 21:
        continue
    if model is None or i - at >= 5:
        ti = [j for x in past for j in idx[x]]
        Z = X.copy()
        Z[np.ix_(ti, np.where(np.isnan(X[ti]).all(axis=0))[0])] = 0.0
        model = HistGradientBoostingRegressor(loss="absolute_error", max_depth=3, max_iter=150, learning_rate=0.05,
                                              min_samples_leaf=300, l2_regularization=5.0, random_state=0).fit(Z[ti], T[ti])
        at = i
    for j, p in zip(idx[d], model.predict(X[idx[d]])):
        _, b, y, sv, _, obs = rows[j]
        for tn, truth in (("URMA", y), ("observed", obs)):
            if truth is None:
                continue
            for k in (1.0, 0.5):
                for scope in (["all"] + (["since"] if d >= holdout_start("wd", "0-5" if b in ("0-1", "2-5") else b) else [])):
                    a = res.setdefault((scope, b, tn, k), {}).setdefault(d, [0.0, 0.0, 0])
                    a[0] += abs(diff(sv, truth)); a[1] += abs(diff(sv + k * p, truth)); a[2] += 1
for key in sorted(res):
    if key[3] != 0.5:
        continue
    g = day_block_gain({d: tuple(v) for d, v in res[key].items()})
    print(f"wd {key[0]:<5} {key[1]:>5} vs {key[2]:<8} shrink 0.5: {g['gain']:+.1f}% [{g['lo']:+.1f},{g['hi']:+.1f}] {g['wins']}/{g['days']} d")
