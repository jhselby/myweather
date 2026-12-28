"""Humidity residual model (v0.7.238): served h (hmix) + 0.5 * a small gradient-boosted model's predicted error, 6-47 h.

Same model, features and tree format as t_resid_gbm, with h in place of t. Fit daily by the cloud refitter
(refitter/t_resid_gbm_fit.fit_h; runtime_tables/h_resid_gbm.json) on Mesonet humidity (observed_stations).
Walk-forward vs served (ledger resid_gbm_wf, 12-26), days after the last serve change, shrink 0.5: 6-11 +8.2% [+0.5,+15.8],
12-23 +8.6% [-0.6,+18.6], 24-47 +6.6% [-4.3,+19.7]; vs logged observed +7.5 / +8.2 / +5.5%. All 31 days: +14..+16%, every CI above 0.
2-5 h (v0.7.246, analysis/resid_gbm_short): Mesonet +12.3% [+8.5,+16.1] 35/40 d, logged observed +12.8% [+8.9,+16.6].
Runs after every field the features read is final. Kill switch: {"serve_h_gbm": false} in urma_blend_serve.json.
Fails closed: any missing input, unreadable or stale table leaves hmix serving.
"""
import logging
from pathlib import Path

from . import t_resid_gbm as g

TABLE = "h_resid_gbm.json"
TABLE_PATH = Path(__file__).resolve().parent.parent / "data" / TABLE
LEADS = (6, 47)
SHORT_LEADS = (2, 5)   # v0.7.246: on the field tblend, own table (fit on 0-5 h), switch serve_h_gbm_short
SHORT_TABLE = "h_near_resid_gbm.json"
MAX_ADJ = 15.0   # RH points, safety clamp on the applied correction


def _table(name=TABLE):
    try:
        from .. import runtime_tables
        return runtime_tables.get(name, TABLE_PATH.with_name(name), g.validate_table)
    except Exception as e:  # noqa: BLE001
        logging.warning(f"  ⚠  h_resid_gbm: table unreadable ({e})")
        return None


def apply(entry, lead_h):
    """Serve base + shrink * residual: hmix at 6-47 h, the field tblend at 2-5 h. Keeps the base as h_pre_hgbm. True when it fired."""
    if SHORT_LEADS[0] <= lead_h <= SHORT_LEADS[1]:
        base, key, table = "tblend", "serve_h_gbm_short", SHORT_TABLE
    elif LEADS[0] <= lead_h <= LEADS[1]:
        base, key, table = "hmix", "serve_h_gbm", TABLE
    else:
        return False
    if entry.get("h") is None or entry.get("h_applied") != base or not entry.get("v") or not g._switch(key):
        return False
    doc = _table(table)
    if not doc or g._stale(doc):
        return False
    adj = doc["shrink"] * g.predict(doc, g.features(entry, lead_h, doc, "h"))
    adj = max(-MAX_ADJ, min(MAX_ADJ, adj))
    entry["h_pre_hgbm"] = entry["h"]
    entry["h_hgbm"] = entry["h"] = int(round(min(100.0, max(0.0, entry["h"] + adj))))
    entry["h_applied"] = "hgbm"
    return True
