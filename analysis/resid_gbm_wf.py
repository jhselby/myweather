"""Nonlinear residual model, walk-forward vs URMA (12-20). Target = URMA truth - served (forecast_{applied_layer}); a small
HistGradientBoosting model on the sources and weather state predicts the residual, served + pred is the candidate.
Features: served, raw NBM, HRRR (l1), weather.gov, their differences vs served, lead, local hour, wind speed/dir (sin,cos), cloud, solar,
pressure trend, precip, regime codes. Train on all valid days <= d - FIT_GAP_DAYS (expanding, min MIN_DAYS), refit every REFIT days, score
the next day. Scored on rows 2-47 h by lead band, same rows as served. Day-block bootstrap through ship_rule.

    PYTHONPATH=. .venv/bin/python -m analysis.resid_gbm_wf t|dp|ws|wg|h|sr [--record] [--all-days]
"""
import json
import re
import sys
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import numpy as np
from sklearn.ensemble import HistGradientBoostingRegressor
from sklearn.linear_model import Ridge

from analysis.ship_rule import FIT_GAP_DAYS, day_block_gain, holdout_start, record
from analysis._truth import wind_open
from analysis.truth_compare import _urma, _utc_hour
from analysis.urma_blend_wf import LOG
from weather_collector.processors.sr_resid_gbm import daylight

BANDS = [("2-5", 2, 6), ("6-11", 6, 12), ("12-23", 12, 24), ("24-47", 24, 48)]
MIN_DAYS, REFIT, SHRINK = 21, 5, (1.0, 0.5)
TRUTH = {"t": ("TMP", "urma_truth_t.json"), "dp": ("DPT", "urma_truth_dpt.json"), "ws": ("WIND", "urma_truth_wind.json"),
         "wg": ("GUST", "urma_truth_gust.json"), "cc": ("TCDC", "urma_truth_tcdc.json"), "h": (None, "observed_stations"), "sr": (None, "observed")}   # var None = truth is that pair-log column
ET = ZoneInfo("America/New_York")
FLOW, SYN = {}, {}


def code(d, k):
    return d.setdefault(k, len(d)) if k else np.nan


def feats(r, sv, nb, h1, nw, lead, vt):
    s = r.get("state_fc") or {}
    wd = s.get("wind_dir")
    g = lambda k: np.nan if s.get(k) is None else float(s[k])
    hr = datetime.strptime(vt[:13], "%Y-%m-%dT%H").hour
    f = lambda x: np.nan if x is None else x
    return [sv, f(nb), f(h1), f(nw), f(nb) - sv if nb is not None else np.nan, f(h1) - sv if h1 is not None else np.nan,
            f(nw) - sv if nw is not None else np.nan, lead, hr, g("wind_speed"),
            np.sin(np.radians(wd)) if wd is not None else np.nan, np.cos(np.radians(wd)) if wd is not None else np.nan,
            g("cloud_cover"), g("solar_wm2"), g("pressure_trend_hpa_3h"), g("precip_in"),
            code(FLOW, s.get("regime_flow")), code(SYN, s.get("regime_synoptic"))]


def load(field, log=None, store=None):
    var, store = TRUTH[field][0], store or TRUTH[field][1]
    tr = _urma(var, store) if var else {}
    rows = []   # (day, band, y, served, X)
    rx = re.compile(r'"field": ?"%s"' % field)
    with open(log or LOG) as fh:
        for line in fh:
            if not rx.search(line):
                continue
            r = json.loads(line)
            vt, lead, ap = r.get("valid_time") or "", r.get("lead_h"), r.get("applied_layer")
            b = next((n for n, lo, hi in BANDS if lead is not None and lo <= lead < hi), None)
            hr = _utc_hour(vt)
            under = {"tnud": "l2amp", "tgbm": "l2amp" if lead is not None and lead < 6 else "urmab", "hgbm": "tblend" if lead is not None and lead < 6 else "hmix", "sgbm": "tblend", "ggbm": "wgnbm"}
            sv = r.get("forecast_" + under.get(ap, ap)) if ap else None   # residual-served rows: base = what served before it
            if sv is None:
                sv = r.get("forecast")
            if field == "sr" and not daylight(vt, sv):
                continue   # night: never fit or served (sr_resid_gbm)
            y = tr.get(hr) if var else r.get(store)
            if b is None or hr is None or sv is None or y is None or (field in ("ws", "wg") and not wind_open(r)):
                continue
            rows.append((vt[:10], b, y, sv, feats(r, sv, r.get("forecast_raw_nbm"), r.get("forecast_l1"), r.get("forecast_nws"), lead, vt), r.get("observed")))
    return rows


def main(argv):
    if not argv:
        print("usage: python -m analysis.resid_gbm_wf <t|dp|ws|wg|h|sr> [--ridge] [--obs] [--record] [--all-days]  (manual test; no-arg digest run is a no-op)")
        return
    field = argv[0]
    rec = "--record" in argv
    ridge = "--ridge" in argv
    obs = "--obs" in argv
    all_days = "--all-days" in argv   # exploratory: also score days before the last serve change (never recorded)
    rec = rec and not all_days
    rows = load(field)
    days = sorted({r[0] for r in rows})
    today = datetime.now().strftime("%Y-%m-%d")
    days = [d for d in days if d < today]
    idx = {d: np.array([i for i, r in enumerate(rows) if r[0] == d]) for d in days}
    Y = np.array([r[2] for r in rows]); S = np.array([r[3] for r in rows]); X = np.array([r[4] for r in rows], dtype=float)
    B = np.array([r[1] for r in rows])
    X[:, np.isnan(X).all(axis=0)] = 0.0   # a source the field never carries (wg/sr have no weather.gov) would crash the binning
    YO = np.array([np.nan if r[5] is None else r[5] for r in rows], dtype=float)   # logged station observation (second truth)
    res = {(b, k): {} for b, _, _ in BANDS for k in SHRINK}
    model, fit_at = None, None
    for i, d in enumerate(days):
        tr_days = days[:max(0, i - FIT_GAP_DAYS)]
        if len(tr_days) < MIN_DAYS:
            continue
        if model is None or i - fit_at >= REFIT:
            ti = np.concatenate([idx[x] for x in tr_days])
            dead = np.isnan(X[ti]).all(axis=0)
            X[np.ix_(ti, np.where(dead)[0])] = 0.0   # column empty in this training window (late-arriving source) would crash the binning
            if ridge:
                med = np.nanmedian(X[ti], axis=0)
                Xf = np.where(np.isnan(X), med, X)
                mu, sd = Xf[ti].mean(0), Xf[ti].std(0) + 1e-9
                model = (Ridge(alpha=50.0).fit((Xf[ti] - mu) / sd, (Y - S)[ti]), med, mu, sd)
            else:
                model = HistGradientBoostingRegressor(max_depth=3, max_iter=150, learning_rate=0.05, min_samples_leaf=300,
                                                      l2_regularization=5.0, random_state=0).fit(X[ti], (Y - S)[ti])
            fit_at = i
        ii = idx[d]
        if ridge:
            mdl, med, mu, sd = model
            pr = mdl.predict((np.where(np.isnan(X[ii]), med, X[ii]) - mu) / sd)
        else:
            pr = model.predict(X[ii])
        for b, _, _ in BANDS:
            m = B[ii] == b
            if not m.any() or not all_days and d < holdout_start(field, "0-5" if b == "2-5" else b):   # score only forecasts issued under today's serve for this band
                continue
            Yt = YO[ii][m] if obs else Y[ii][m]   # fit always on URMA; --obs scores against the logged station observation
            ok = ~np.isnan(Yt)
            if not ok.any():
                continue
            base = np.abs(S[ii][m][ok] - Yt[ok]).sum()
            for k in SHRINK:
                res[(b, k)][d] = (base, np.abs(S[ii][m][ok] + k * pr[m][ok] - Yt[ok]).sum(), int(ok.sum()))
    for b, _, _ in BANDS:
        for k in SHRINK:
            g = day_block_gain(res[(b, k)])
            print(f"{field} {b:5} shrink {k}: {g['gain']:+.1f}% [{g['lo']:+.1f},{g['hi']:+.1f}] {g['wins']}/{g['days']} d halves {g['halves']}")
            if rec:
                record("resid_gbm_wf", f"{field} {b} served+GBM residual (shrink {k}) vs served, {TRUTH[field][1] if TRUTH[field][0] is None else 'URMA'}", g, False, "walk-forward expanding, depth 3")


if __name__ == "__main__":
    main(sys.argv[1:])
