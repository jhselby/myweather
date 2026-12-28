"""Near-term residual models (12-28): t at 1 h and h at 2-5 h. Same features and model as resid_gbm_wf, but trained on leads 0-5 h only,
on a fixed base: t = forecast_tblend at 0-1 h (the applied layer before the tblend existed), l2amp at 2-5 h; h = forecast_tblend.
load() is what the cloud refitter trains on (refitter/t_resid_gbm_fit.fit_t_near / fit_h_near).

    PYTHONPATH=. .venv/bin/python -m analysis.resid_gbm_short run
"""
import json
import re
import sys

import numpy as np

from analysis import resid_gbm_wf as w
from analysis.ship_rule import FIT_GAP_DAYS, day_block_gain
from analysis.truth_compare import _urma, _utc_hour

START = "2026-09-20"
SHRINK, MIN_DAYS, REFIT = 0.5, 16, 5


def base_of(field, r, lead):
    if field == "t" and lead >= 2:
        return r.get("forecast_l2amp")
    b = r.get("forecast_tblend")
    return r.get(f"forecast_{r.get('applied_layer')}") if b is None and lead < 2 else b


def load(field, log=None, store=None):
    """Rows (day, lead, truth, base, features, logged observed) at 0-5 h. t truth = URMA, h truth = Mesonet (observed_stations)."""
    tr = _urma("TMP", store or "urma_truth_t.json") if field == "t" else None
    rx, rows = re.compile(r'"field": ?"%s"' % field), []
    with open(log or w.LOG) as fh:
        for line in fh:
            if not rx.search(line):
                continue
            r = json.loads(line)
            vt, lead = r.get("valid_time") or "", r.get("lead_h")
            if lead is None or not 0 <= lead < 6 or vt < START:
                continue
            sv = base_of(field, r, lead)
            y = tr.get(_utc_hour(vt)) if field == "t" else r.get("observed_stations")
            if sv is None or y is None:
                continue
            rows.append((vt[:10], lead, y, sv, w.feats(r, sv, r.get("forecast_raw_nbm"), r.get("forecast_l1"), r.get("forecast_nws"), lead, vt), r.get("observed")))
    return rows


def main(argv):
    if argv[:1] != ["run"]:
        print("usage: python -m analysis.resid_gbm_short run  (manual test; no-arg digest run is a no-op)")
        return
    from sklearn.ensemble import HistGradientBoostingRegressor
    for f, lo, hi in (("t", 1, 1), ("h", 2, 5)):
        R = load(f)
        D, L = np.array([r[0] for r in R]), np.array([r[1] for r in R])
        Y, S = np.array([r[2] for r in R], float), np.array([r[3] for r in R], float)
        O = np.array([np.nan if r[5] is None else r[5] for r in R], float)
        X = np.array([r[4] for r in R], float)
        days, P, mdl, at = sorted(set(D))[:-1], np.full(len(R), np.nan), None, 0
        for i, d in enumerate(days):
            if i < MIN_DAYS:
                continue
            if mdl is None or i - at >= REFIT:
                t = np.isin(D, days[:i - FIT_GAP_DAYS])
                Z = X.copy()
                Z[:, np.isnan(Z[t]).all(axis=0)] = 0.0
                mdl, at = HistGradientBoostingRegressor(max_depth=3, max_iter=150, learning_rate=0.05, min_samples_leaf=300,
                                                        l2_regularization=5.0, random_state=0).fit(Z[t], (Y - S)[t]), i
            k = D == d
            P[k] = S[k] + SHRINK * mdl.predict(Z[k])
        for name, T in (("URMA" if f == "t" else "Mesonet", Y), ("logged observed", O)):
            ok = (L >= lo) & (L <= hi) & ~np.isnan(P) & ~np.isnan(T)
            g = day_block_gain({d: (np.abs(S - T)[ok & (D == d)].sum(), np.abs(P - T)[ok & (D == d)].sum(), int((ok & (D == d)).sum())) for d in sorted(set(D[ok]))})
            print(f"{f} {lo}-{hi}h {name:16} {g['gain']:+.1f}% [{g['lo']:+.1f},{g['hi']:+.1f}] {g['wins']}/{g['days']} d halves {g['halves']}")


if __name__ == "__main__":
    main(sys.argv[1:])
