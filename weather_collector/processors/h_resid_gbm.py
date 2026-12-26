"""Humidity residual model (v0.7.238): served h (hmix) + 0.5 * a small gradient-boosted model's predicted error, 6-47 h.

Same model, features and tree format as t_resid_gbm, with h in place of t. Fit daily by the cloud refitter
(refitter/t_resid_gbm_fit.fit_h; runtime_tables/h_resid_gbm.json) on Mesonet humidity (observed_stations).
Walk-forward vs served (ledger resid_gbm_wf, 12-26), days after the last serve change, shrink 0.5: 6-11 +8.2% [+0.5,+15.8],
12-23 +8.6% [-0.6,+18.6], 24-47 +6.6% [-4.3,+19.7]; vs logged observed +7.5 / +8.2 / +5.5%. All 31 days: +14..+16%, every CI above 0.
Runs after every field the features read is final. Kill switch: {"serve_h_gbm": false} in urma_blend_serve.json.
Fails closed: any missing input, unreadable or stale table leaves hmix serving.
"""
import logging
from pathlib import Path

from . import t_resid_gbm as g
from . import urma_blend_shadow as u

TABLE = "h_resid_gbm.json"
TABLE_PATH = Path(__file__).resolve().parent.parent / "data" / TABLE
LEADS = (6, 47)
MAX_ADJ = 15.0   # RH points, safety clamp on the applied correction


def _table():
    try:
        from .. import runtime_tables
        return runtime_tables.get(TABLE, TABLE_PATH, g.validate_table)
    except Exception as e:  # noqa: BLE001
        logging.warning(f"  ⚠  h_resid_gbm: table unreadable ({e})")
        return None


def _switch():
    try:
        from .. import runtime_tables
        doc = runtime_tables.get(u.SERVE_TABLE, u.SERVE_PATH, u._valid_serve)
    except Exception as e:  # noqa: BLE001
        logging.warning(f"  ⚠  h_resid_gbm: serve switch unreadable ({e}); not serving")
        return False
    return bool(doc and doc.get("serve") and doc.get("serve_h_gbm") is True)


def apply(entry, lead_h):
    """Serve hmix + shrink * residual at 6-47 h. Keeps the replaced value as h_pre_hgbm. True when it fired."""
    if not (LEADS[0] <= lead_h <= LEADS[1]) or entry.get("h") is None or entry.get("h_applied") != "hmix" or not entry.get("v"):
        return False
    if not _switch():
        return False
    doc = _table()
    if not doc or g._stale(doc):
        return False
    adj = doc["shrink"] * g.predict(doc, g.features(entry, lead_h, doc, "h"))
    adj = max(-MAX_ADJ, min(MAX_ADJ, adj))
    entry["h_pre_hgbm"] = entry["h"]
    entry["h_hgbm"] = entry["h"] = int(round(min(100.0, max(0.0, entry["h"] + adj))))
    entry["h_applied"] = "hgbm"
    return True
