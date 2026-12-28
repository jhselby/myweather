"""t residual model (v0.7.222): served t (t_urmab) + 0.5 * a small gradient-boosted model's predicted error, 6-47 h;
since v0.7.242 also 2-5 h on t_l2amp (serve_t_gbm_short); since v0.7.246 1 h on the tblend with a model fit on 0-5 h
(serve_t_gbm_1h; analysis/resid_gbm_short: URMA +14.1% [+11.7,+16.8] 53/55 d, stations +8.7% [+5.7,+11.5] 41/55 d).
The current hour (0 h) is anchored to the stations and left alone.

Fit daily by the cloud refitter (refitter/t_resid_gbm_fit.py, v0.7.225; runtime_tables/t_resid_gbm.json) on URMA truth (walk-forward vs served, days after the last serve change: 6-11 +10.1% [+4.1,+15.6],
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

TABLE = "t_resid_gbm.json"
TABLE_PATH = Path(__file__).resolve().parent.parent / "data" / TABLE
LEADS = (6, 47)
NEAR_LEAD = 1            # on the field tblend; own table (fit on 0-5 h) and switch serve_t_gbm_1h (v0.7.246)
NEAR_TABLE = "t_near_resid_gbm.json"
SHORT_LEADS = (2, 5)   # on t_l2amp; own switch serve_t_gbm_short
MAX_ADJ = 6.0          # °F, safety clamp on the applied correction
MAX_AGE_DAYS = 4       # fit_through older than this stops serving (refit daily in the cloud since v0.7.225; was 45 d by hand)
SNAP = {"pt": None}    # pressure trend (hPa/3h) of the current snapshot, set by forecast_snapshot before the hour loop
_warned = {}
NAN = float("nan")


def validate_table(doc):
    """None when the table is usable; else the reason (runtime_tables rejects a GCS copy that fails this)."""
    if not isinstance(doc, dict):
        return "not a dict"
    if not (isinstance(doc.get("features"), list) and len(doc["features"]) == 18):
        return "features must list 18 names"
    if not (isinstance(doc.get("trees"), list) and doc["trees"] and all(isinstance(t, list) and t for t in doc["trees"])):
        return "trees missing or empty"
    if not all(isinstance(n, list) and len(n) == 6 for t in doc["trees"] for n in t):
        return "tree nodes must be 6-element lists"
    if not isinstance(doc.get("base"), (int, float)) or doc.get("shrink") != 0.5:
        return "base must be a number and shrink 0.5"
    if not (isinstance(doc.get("flow"), dict) and isinstance(doc.get("syn"), dict)):
        return "flow/syn code maps missing"
    try:
        date.fromisoformat(str(doc.get("fit_through"))[:10])
    except ValueError:
        return "fit_through is not a date"
    return None


def _table(name=TABLE):
    try:
        from .. import runtime_tables
        return runtime_tables.get(name, TABLE_PATH.with_name(name), validate_table)
    except Exception as e:  # noqa: BLE001
        logging.warning(f"  ⚠  t_resid_gbm: table unreadable ({e})")
        return None


def _stale(doc, today=None):
    """True when the table's fit_through is missing, unparseable or more than MAX_AGE_DAYS old (fails closed)."""
    try:
        ft = date.fromisoformat(str(doc.get("fit_through"))[:10])
    except ValueError:
        return True
    today = today or datetime.now(timezone.utc).date()
    return (today - ft).days > MAX_AGE_DAYS


def _switch(key="serve_t_gbm"):
    try:
        from .. import runtime_tables
        doc = runtime_tables.get(u.SERVE_TABLE, u.SERVE_PATH, u._valid_serve)
    except Exception as e:  # noqa: BLE001
        logging.warning(f"  ⚠  t_resid_gbm: serve switch unreadable ({e}); not serving")
        return False
    return bool(doc and doc.get("serve") and doc.get(key) is True)


def _f(x):
    return NAN if x is None else float(x)


def features(entry, lead_h, doc, field="t"):
    sv = float(entry[field])
    nb, h1, nw = entry.get(f"{field}_raw_nbm"), entry.get(f"{field}_l1"), entry.get(f"{field}_nws")
    wd, ws, pr, cc, pt = entry.get("wd"), entry.get("ws"), entry.get("pr"), entry.get("cc"), SNAP["pt"]
    hr = int(entry["v"][11:13])
    flow = classify_flow_regime(wd, ws)
    syn = classify_synoptic_regime(wd, ws, pr, pt, hr, entry.get("t"), cloud_cover=cc)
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
    """Serve base + shrink * residual: t_urmab at 6-47 h, t_l2amp at 2-5 h. Keeps the base as t_pre_tgbm. True when it fired."""
    table = TABLE
    if lead_h == NEAR_LEAD:
        base, key, table = "tblend", "serve_t_gbm_1h", NEAR_TABLE
    elif SHORT_LEADS[0] <= lead_h <= SHORT_LEADS[1]:
        base, key = "l2amp", "serve_t_gbm_short"
    elif LEADS[0] <= lead_h <= LEADS[1]:
        base, key = "urmab", "serve_t_gbm"
    else:
        return False
    if entry.get("t") is None or entry.get("t_applied") != base or not entry.get("v"):
        return False
    if not _switch(key):
        return False
    doc = _table(table)
    if not doc:
        return False
    if _stale(doc):
        if not _warned.get(doc.get("fit_through")):
            logging.warning(f"  ⚠  t_resid_gbm: table fit_through {doc.get('fit_through')} older than {MAX_AGE_DAYS} d; not serving (cloud refit failing? runtime_tables/_status.json)")
            _warned[doc.get("fit_through")] = True
        return False
    adj = doc["shrink"] * predict(doc, features(entry, lead_h, doc))
    adj = max(-MAX_ADJ, min(MAX_ADJ, adj))
    entry["t_pre_tgbm"] = entry["t"]
    entry["t_tgbm"] = entry["t"] = round(entry["t"] + adj, 1)
    entry["t_applied"] = "tgbm"
    if base != "tblend":   # l2amp also reports urmab; tblend keeps its own source
        entry["t_selector_source"] = "urmab"
    return True
