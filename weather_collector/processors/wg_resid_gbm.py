"""Gust residual model (v0.7.243): served wg (raw NBM) + 0.5 * a small gradient-boosted model's predicted error, 2-47 h.

Same model, features and tree format as t_resid_gbm, with wg in place of t. Fit daily by the cloud refitter
(refitter/t_resid_gbm_fit.fit_wg; runtime_tables/wg_resid_gbm.json) on URMA gust, open wind directions only.
Walk-forward vs served (ledger resid_gbm_wf, 12-28), shrink 0.5, 10-11 days: 2-5 +9.5% [+3.7,+14.2], 6-11 +9.1% [+3.6,+13.7],
12-23 +11.4% [+6.1,+16.1], 24-47 +9.9% [+4.8,+14.3]; vs logged station observations +4.8/+4.2/+4.4/+3.4% (CIs span 0 from 12 h).
Hours with the wind from a sheltered direction were never fit or scored, so they keep raw NBM. Gust stays floored at wind speed.
Kill switch: {"serve_wg_gbm": false} in urma_blend_serve.json. Fails closed: any missing input or stale table leaves raw NBM.
"""
import logging
from pathlib import Path

from . import t_resid_gbm as g
from . import urma_blend_shadow as u

SHELTERED_FROM, SHELTERED_TO = 22.5, 202.5   # same as analysis/_truth (tested)
TABLE = "wg_resid_gbm.json"
TABLE_PATH = Path(__file__).resolve().parent.parent / "data" / TABLE
LEADS = (2, 47)
MAX_ADJ = 10.0   # mph, safety clamp on the applied correction


def open_direction(wd):
    return wd is not None and not SHELTERED_FROM <= wd % 360 < SHELTERED_TO


def _table():
    try:
        from .. import runtime_tables
        return runtime_tables.get(TABLE, TABLE_PATH, g.validate_table)
    except Exception as e:  # noqa: BLE001
        logging.warning(f"  ⚠  wg_resid_gbm: table unreadable ({e})")
        return None


def apply(entry, lead_h):
    """Serve raw-NBM gust + shrink * residual at 2-47 h. Keeps the replaced value as wg_pre_ggbm. True when it fired."""
    if not (LEADS[0] <= lead_h <= LEADS[1]) or entry.get("wg") is None or entry.get("wg_applied") != "wgnbm" or not entry.get("v"):
        return False
    if not open_direction(entry.get("wd")) or not g._switch("serve_wg_gbm"):
        return False
    doc = _table()
    if not doc or g._stale(doc):
        return False
    adj = doc["shrink"] * g.predict(doc, g.features(entry, lead_h, doc, "wg"))
    adj = max(-MAX_ADJ, min(MAX_ADJ, adj))
    ws = entry.get("ws")
    v = max(0.0, entry["wg"] + adj, float(ws) if ws is not None else 0.0)
    entry["wg_pre_ggbm"] = entry["wg"]
    entry["wg_ggbm"] = entry["wg"] = round(v, 1)
    entry["wg_applied"] = "ggbm"
    return True
