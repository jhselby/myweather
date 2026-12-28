"""Temperature 2-5 h: move the served value 30% of the way toward mean(GEM, ECMWF), each with its trailing 14-day bias removed (v0.7.244).

The 2-5 h value (t_l2amp + residual model) is built on HRRR and NBM only. Walk-forward vs that value (ledger t_nudge_12_28, valid days
12-17..12-27): URMA +17.5% [+12.4,+22.5] 10/11 d, stations +16.8% [+11.6,+21.8] 11/11 d. Each source alone also wins; the same recipe
with weather.gov does not (+2%). 6-47 h fails (GEM +3..+8%, CIs span 0).
Biases: runtime_tables/t_nudge.json, fit nightly by the cloud refitter (refitter/t_resid_gbm_fit.fit_nudge) on URMA.
One source missing: the other is used alone. Both missing, stale table or switch off: nothing changes. Never pushes t below dp.
Runs last in serve.RECIPES, so the residual models see the same t they were fit on. Kill switch: {"serve_t_nudge": false} in
urma_blend_serve.json. Pair log layer "tnud"; the replaced value is t_pre_tnud.
"""
import logging
from datetime import date
from pathlib import Path

from . import t_resid_gbm as g

TABLE = "t_nudge.json"
TABLE_PATH = Path(__file__).resolve().parent.parent / "data" / TABLE
LEADS = (2, 5)
WEIGHT = 0.3
SOURCES = ("gem", "ecmwf")
MAX_BIAS = 10.0   # F; a larger fitted bias means bad data
MAX_ADJ = 4.0     # F, safety clamp


def validate_table(doc):
    """None when usable, else the reason."""
    if not isinstance(doc, dict) or not isinstance(doc.get("bias"), dict):
        return "bias map missing"
    for k in SOURCES:
        b = doc["bias"].get(k)
        if b is not None and not (isinstance(b, (int, float)) and abs(b) <= MAX_BIAS):
            return f"bias {k} not a number within {MAX_BIAS} F"
    if all(doc["bias"].get(k) is None for k in SOURCES):
        return "no source has a bias"
    try:
        date.fromisoformat(str(doc.get("fit_through"))[:10])
    except ValueError:
        return "fit_through is not a date"
    return None


def _table():
    try:
        from .. import runtime_tables
        return runtime_tables.get(TABLE, TABLE_PATH, validate_table)
    except Exception as e:  # noqa: BLE001
        logging.warning(f"  ⚠  t_nudge: table unreadable ({e})")
        return None


def apply(entry, lead_h):
    if not (LEADS[0] <= lead_h <= LEADS[1]) or entry.get("t") is None or entry.get("t_applied") != "tgbm":
        return False
    if not g._switch("serve_t_nudge"):
        return False
    doc = _table()
    if not doc or validate_table(doc) or g._stale(doc):
        return False
    vals = [float(entry[f"t_{k}"]) - doc["bias"][k] for k in SOURCES if entry.get(f"t_{k}") is not None and doc["bias"].get(k) is not None]
    if not vals:
        return False
    old = float(entry["t"])
    v = old + max(-MAX_ADJ, min(MAX_ADJ, WEIGHT * (sum(vals) / len(vals) - old)))
    if entry.get("dp") is not None:
        v = max(v, min(old, float(entry["dp"])))
    entry["t_pre_tnud"] = entry["t"]
    entry["t_tnud"] = entry["t"] = round(v, 1)
    entry["t_applied"] = "tnud"
    return True
