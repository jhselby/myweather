"""Solar residual model (v0.7.240): served sr (field tblend) + 0.5 * a small gradient-boosted model's predicted error, 2-47 h (24-47 h v0.7.240; 2-23 h v0.7.251).

Same model, features and tree format as t_resid_gbm, with sr in place of t. Fit daily by the cloud refitter
(refitter/t_resid_gbm_fit.fit_sr; runtime_tables/sr_resid_gbm.json) on daylight hours only, truth = logged station solar (total sunlight).
Walk-forward vs served (ledger sr_resid_rule_12_27, 54 days): 24-47 +10.6% [+7.4,+13.6], 42/54 days. Same rule at 2-5 / 6-11 / 12-23 h:
+6.8 / +7.2 / +7.0%, every CI above 0; served there since v0.7.251 (rerun 12-29, 56 days: +6.7 / +7.3 / +7.2%).
Serves only on daylight hours (daylight(): sun above the horizon, or a served value above 0), so night never gets sunlight. v0.7.241: was
served > 0 only, which left overcast daylight hours at 0; those hours +42% [+31,+53] vs v0.7.240, all 24-47 +1.6% [+0.3,+3.1] (ledger sr_sun_rule_12_27). Runs last: the t and h residual models read the
unadjusted sr, and forecast_error_log logs state_fc.solar_wm2 from sr_pre_sgbm so their refits keep seeing what they are served.
Kill switches: {"serve_sr_gbm": false} (24-47 h), {"serve_sr_gbm_short": false} (2-23 h) in urma_blend_serve.json. Fails closed: any missing input, unreadable or stale table leaves tblend serving.
"""
import logging
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from zoneinfo import ZoneInfo

from ..config import LAT, LON
from . import t_resid_gbm as g
from . import urma_blend_shadow as u
from .current_derived import _solar_elevation_deg

TABLE = "sr_resid_gbm.json"
TABLE_PATH = Path(__file__).resolve().parent.parent / "data" / TABLE
LEADS = (24, 47)
SHORT_LEADS = (2, 23)   # v0.7.251, own switch serve_sr_gbm_short
MAX_ADJ = 150.0   # W/m2, safety clamp on the applied correction


@lru_cache(maxsize=20000)
def _sun_up(hour):
    """Sun above the horizon at the Cove at local hour 'YYYY-MM-DDTHH'."""
    t = datetime.strptime(hour, "%Y-%m-%dT%H").replace(tzinfo=ZoneInfo("America/New_York"))
    return _solar_elevation_deg(LAT, LON, t.astimezone(timezone.utc)) > 0


def daylight(v, sr):
    """The hours the residual is fit and served on (shared with analysis/resid_gbm_wf.load and serve.fallbacks)."""
    return bool(sr) or bool(v) and _sun_up(v[:13])


def _table():
    try:
        from .. import runtime_tables
        return runtime_tables.get(TABLE, TABLE_PATH, g.validate_table)
    except Exception as e:  # noqa: BLE001
        logging.warning(f"  ⚠  sr_resid_gbm: table unreadable ({e})")
        return None


def _switch(key):
    try:
        from .. import runtime_tables
        doc = runtime_tables.get(u.SERVE_TABLE, u.SERVE_PATH, u._valid_serve)
    except Exception as e:  # noqa: BLE001
        logging.warning(f"  ⚠  sr_resid_gbm: serve switch unreadable ({e}); not serving")
        return False
    return bool(doc and doc.get("serve") and doc.get(key) is True)


def apply(entry, lead_h):
    """Serve tblend + shrink * residual on daylight hours at 2-47 h. Keeps the replaced value as sr_pre_sgbm. True when it fired."""
    if LEADS[0] <= lead_h <= LEADS[1]:
        key = "serve_sr_gbm"
    elif SHORT_LEADS[0] <= lead_h <= SHORT_LEADS[1]:
        key = "serve_sr_gbm_short"
    else:
        return False
    if entry.get("sr") is None or entry.get("sr_applied") != "tblend" or not entry.get("v"):
        return False
    if not daylight(entry["v"], entry["sr"]):
        return False
    if not _switch(key):
        return False
    doc = _table()
    if not doc or g._stale(doc):
        return False
    adj = doc["shrink"] * g.predict(doc, g.features(entry, lead_h, doc, "sr"))
    adj = max(-MAX_ADJ, min(MAX_ADJ, adj))
    entry["sr_pre_sgbm"] = entry["sr"]
    entry["sr_sgbm"] = entry["sr"] = int(round(max(0.0, entry["sr"] + adj)))
    entry["sr_applied"] = "sgbm"
    return True
