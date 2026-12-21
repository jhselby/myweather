"""t residual model (v0.7.222): served t (t_urmab) + 0.5 * a small gradient-boosted model's predicted error, 6-47 h.

Fit by analysis/t_resid_gbm_fit.skip.py on URMA truth (walk-forward vs served, days after the last serve change: 6-11 +10.1% [+4.1,+15.6],
12-23 +9.2% [+3.2,+14.4], 24-47 +7.1% [+1.4,+11.9]; vs logged station observations about half that, CIs span 0: ledger
resid_gbm_wf_t_12_20 and resid_gbm_wf_t_obs_check_12_20). Trees are evaluated in pure Python from data/t_resid_gbm.json.
Runs last in serve.RECIPES, after every field the features read has its final value. Kill switch: {"serve_t_gbm": false} in urma_blend_serve.json.
Fails closed: any missing input or unreadable table leaves t_urmab serving.
"""
import json
import logging
import math
from datetime import date, datetime, timezone
from pathlib import Path

from .regime_classifier import classify_flow_regime, classify_synoptic_regime
from . import urma_blend_shadow as u

TABLE_PATH = Path(__file__).resolve().parent.parent / "data" / "t_resid_gbm.json"
LEADS = (6, 47)
MAX_ADJ = 6.0          # °F, safety clamp on the applied correction
MAX_AGE_DAYS = 45      # table older than this stops serving (refit by hand; tier 2)
SNAP = {"pt": None}    # pressure trend (hPa/3h) of the current snapshot, set by forecast_snapshot before the hour loop
_doc = {}
NAN = float("nan")


def _table():
    if "t" not in _doc:
        try:
            _doc["t"] = json.loads(TABLE_PATH.read_text())
        except (OSError, ValueError) as e:
            logging.warning(f"  ⚠  t_resid_gbm: table unreadable ({e})")
            _doc["t"] = None
    return _doc["t"]


def _stale(doc, today=None):
    """True when the table's fit_through is missing, unparseable or more than MAX_AGE_DAYS old (fails closed)."""
    try:
        ft = date.fromisoformat(str(doc.get("fit_through"))[:10])
    except ValueError:
        return True
    today = today or datetime.now(timezone.utc).date()
    return (today - ft).days > MAX_AGE_DAYS


def _switch():
    try:
        from .. import runtime_tables
        doc = runtime_tables.get(u.SERVE_TABLE, u.SERVE_PATH, u._valid_serve)
    except Exception as e:  # noqa: BLE001
        logging.warning(f"  ⚠  t_resid_gbm: serve switch unreadable ({e}); not serving")
        return False
    return bool(doc and doc.get("serve") and doc.get("serve_t_gbm") is True)


def _f(x):
    return NAN if x is None else float(x)


def features(entry, lead_h, doc):
    sv = float(entry["t"])
    nb, h1, nw = entry.get("t_raw_nbm"), entry.get("t_l1"), entry.get("t_nws")
    wd, ws, pr, cc, pt = entry.get("wd"), entry.get("ws"), entry.get("pr"), entry.get("cc"), SNAP["pt"]
    hr = int(entry["v"][11:13])
    flow = classify_flow_regime(wd, ws)
    syn = classify_synoptic_regime(wd, ws, pr, pt, hr, sv, cloud_cover=cc)
    rad = None if wd is None else math.radians(wd)
    return [sv, _f(nb), _f(h1), _f(nw), _f(nb) - sv, _f(h1) - sv, _f(nw) - sv, lead_h, hr, _f(ws),
            NAN if rad is None else math.sin(rad), NAN if rad is None else math.cos(rad), _f(cc), _f(entry.get("sr")),
            _f(pt), _f(entry.get("pa")), doc["flow"].get(flow, NAN) if flow else NAN, doc["syn"].get(syn, NAN) if syn else NAN]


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


def apply(entry, lead_h):
    """Serve t_urmab + shrink * residual at 6-47 h. Keeps the replaced value as t_pre_tgbm. True when it fired."""
    if not (LEADS[0] <= lead_h <= LEADS[1]) or entry.get("t") is None or entry.get("t_applied") != "urmab" or not entry.get("v"):
        return False
    if not _switch():
        return False
    doc = _table()
    if not doc:
        return False
    if _stale(doc):
        if not _doc.get("stale_warned"):
            logging.warning(f"  ⚠  t_resid_gbm: table fit_through {doc.get('fit_through')} older than {MAX_AGE_DAYS} d; not serving (refit analysis/t_resid_gbm_fit.skip.py)")
            _doc["stale_warned"] = True
        return False
    adj = doc["shrink"] * predict(doc, features(entry, lead_h, doc))
    adj = max(-MAX_ADJ, min(MAX_ADJ, adj))
    entry["t_pre_tgbm"] = entry["t"]
    entry["t_tgbm"] = entry["t"] = round(entry["t"] + adj, 1)
    entry["t_applied"] = "tgbm"
    entry["t_selector_source"] = "urmab"
    return True
