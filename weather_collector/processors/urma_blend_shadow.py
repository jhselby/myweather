"""URMA-truth bias-then-blend for t (v0.8.0 rebuild branch). Stamps `t_urmab`; SERVED since v0.7.114. Also stamps the SHADOW `t_stnoff` (v0.7.153).

For t at leads 6-47h: per source (HRRR L1, NBM raw, ECMWF raw) subtract its trailing bias against
URMA (independent truth, not built from our forecast), then blend with weights fit on those
bias-corrected errors. Written by analysis/urma_blend_table_fit.py into
weather_collector/data/urma_blend_shadow_curated.json (refit daily by myweather-refitter once
registered). Walk-forward on 67 days: +11.4% (6-11h), +17.7% (12-23h), +16.6% (24-47h) vs served on
URMA truth, both halves positive; holdout (9 days) intervals still span zero, so this stamps
`t_urmab` for the pair log. (Since v0.7.114 t_urmab IS served at 6-47h; v0.7.175 dp_urmab at 6-23h.) Pair log emits forecast_urmab / error_urmab.

Ship tiers (fixed 11-12): forward shadow days only; >= 5 of 7 days beating served with a positive
median, 6-47h only, auto-revert tripwire, then analysis/ship_rule.py at >= 14 holdout days.
Reversal: ENABLED = False (stamps nothing) or serving off. Serving is gated by SERVE and by the
runtime doc urma_blend_serve.json {"serve": bool} (gs://myweather-data/runtime_tables/, bundled copy
in data/), so a revert needs no deploy: gsutil cp a {"serve": false} doc. When served, the old served
t is kept as `t_pre_urmab` (pair log error_pre_urmab) so analysis/urma_shadow_score.py keeps scoring
the blend against what users would have seen without it.
"""
import logging
import math
from datetime import datetime, timezone
from pathlib import Path

ENABLED = True
TABLE_NAME = "urma_blend_shadow_curated.json"
TABLE_PATH = Path(__file__).resolve().parent.parent / "data" / TABLE_NAME
SERVE = True
SERVE_TABLE = "urma_blend_serve.json"
SERVE_PATH = Path(__file__).resolve().parent.parent / "data" / SERVE_TABLE
STALE_DAYS = 4
BANDS = (("6-11", 6, 12), ("12-23", 12, 24), ("24-47", 24, 48))
WG_BANDS = (("0-5", 0, 6),) + BANDS   # v0.7.125 wg / v0.7.126 ws: the wind shadows also cover 0-5h


def validate_table(doc):
    """None when usable, else the reason. fields.t is required; fields.ws (v0.7.123) is optional."""
    try:
        fields = doc["fields"]
        cells = fields["t"]["bands"]
    except (KeyError, TypeError):
        return "missing fields.t.bands"
    if not cells:
        return "no bands"
    off = (fields.get("t_off") or {}).get("by_hour")
    if off is not None:
        if not isinstance(off, dict) or any(not (isinstance(v, (int, float)) and abs(v) <= 6) for v in off.values()):
            return "t_off.by_hour must map hour -> |offset| <= 6"
    for f in ("t", "ws", "wg", "dp"):
        if f not in fields:
            continue
        for b, c in (fields[f].get("bands") or {}).items():
            w, bias = c.get("w"), c.get("bias")
            if not (isinstance(w, list) and len(w) == 3 and isinstance(bias, list) and len(bias) == 3):
                return f"{f} band {b}: w/bias must be length-3 lists"
            if abs(sum(w) - 1.0) > 0.01 or min(w) < -1e-9:
                return f"{f} band {b}: weights not on the simplex"
            if any(abs(x) > 15 for x in bias):
                return f"{f} band {b}: |bias| > 15"
    return None


def _band(lead_h, bands=BANDS):
    return next((b for b, lo, hi in bands if lo <= lead_h < hi), None)


def _fresh(doc):
    try:
        t = datetime.strptime(doc["fitted_at"][:16], "%Y-%m-%dT%H:%M").replace(tzinfo=timezone.utc)
    except (KeyError, ValueError, TypeError):
        return False
    return (datetime.now(timezone.utc) - t).days <= STALE_DAYS


def stamp(entry, lead_h):
    """Stamp entry['t_urmab'] at 6-47h, and the shadows entry['ws_urmab'] (6-47h, v0.7.123) and
    entry['wg_urmab'] (0-47h, v0.7.125; HRRR/NBM only, ECMWF weight 0) and
    entry['dp_urmab'] (6-47h v0.7.135, 0-5h v0.7.174; weights only, bias 0) when the inputs and a fresh
    table exist. Served: t (apply), dp 6-23h (apply_dp); the pair log scores all of them as forecast_urmab."""
    if not ENABLED or _band(lead_h, WG_BANDS) is None:
        return
    try:
        from .. import runtime_tables
        doc = runtime_tables.get(TABLE_NAME, TABLE_PATH, validate_table)
    except Exception as e:  # noqa: BLE001
        logging.warning(f"  ⚠  urma_blend_shadow: table load failed ({e})")
        return
    if not doc or not _fresh(doc):
        return
    for f, floor, bands in (("t", None, WG_BANDS), ("ws", 0.0, WG_BANDS), ("wg", 0.0, WG_BANDS), ("dp", None, WG_BANDS)):
        band = _band(lead_h, bands)
        cell = ((doc["fields"].get(f) or {}).get("bands") or {}).get(band) if band else None
        if not cell:
            continue
        w, bias = cell["w"], cell["bias"]
        xs = (entry.get(f"{f}_l1"), entry.get(f"{f}_raw_nbm"), entry.get(f"{f}_ecmwf"))
        if any(x is None and wi > 0 for x, wi in zip(xs, w)):
            continue
        v = sum(wi * (float(x) - bi) for wi, x, bi in zip(w, xs, bias) if wi > 0)
        entry[f"{f}_urmab"] = round(v if floor is None else max(floor, v), 1)
        if f == "t":
            _stamp_stnoff(entry, doc, entry["t_urmab"])


def _stamp_stnoff(entry, doc, t_urmab):
    """v0.7.153 SHADOW t_stnoff = t_urmab + trailing (Mesonet stations - URMA) mean for the valid hour of day
    (analysis/t_night_offset_wf.py: +12..20% vs t_urmab on stations, 12 holdout days). Never served. Hours with
    no offset (fewer than 7 fit days) get nothing."""
    try:
        off = ((doc["fields"].get("t_off") or {}).get("by_hour") or {}).get(str(int(entry["v"][11:13])))
    except (KeyError, TypeError, ValueError):
        return
    if off is not None:
        entry["t_stnoff"] = round(t_urmab + float(off), 1)


def _valid_serve(doc):
    if not (isinstance(doc, dict) and isinstance(doc.get("serve"), bool)):
        return "serve must be a bool"
    for k in ("serve_dp", "serve_dp_long", "serve_dp_short", "serve_ch", "serve_ws", "serve_ws_short", "serve_ws_mid", "serve_ws_12", "serve_ws_long", "serve_pp_long", "serve_pp_cal", "serve_t_l2amp", "serve_wd", "serve_wind_cal", "serve_wind_cal_speed", "serve_h", "serve_wg", "serve_pa", "serve_pp_long_nbm", "serve_h_short", "serve_wd_short", "serve_multiday", "serve_pp_seam", "serve_card_nbm_gust", "serve_t_short", "serve_cc_long", "serve_wd_ecmwf", "serve_pp_ecmwf", "serve_t_gbm", "serve_t_gbm_short", "serve_card_nws_mean", "serve_h_gbm", "serve_sr_gbm", "serve_wg_gbm", "serve_t_nudge", "serve_card_own_weight", "serve_t_gbm_1h", "serve_h_gbm_short", "serve_card_day_high", "serve_sr_gbm_short", "serve_dp_still", "serve_card_pop_vote"):
        if k in doc and not isinstance(doc[k], bool):
            return f"{k} must be a bool"
    pe = doc.get("pp_ecmwf")
    if pe is not None and not (isinstance(pe, dict) and all(
            isinstance(v, list) and len(v) == 3 and all(isinstance(x, (int, float)) for x in v) for v in pe.values())):
        return "pp_ecmwf must map band -> [a, b, c]"
    cal = doc.get("pp_cal")
    if cal is not None and not (isinstance(cal, dict) and all(
            isinstance(v, list) and len(v) == 2 and all(isinstance(x, (int, float)) for x in v) for v in cal.values())):
        return "pp_cal must map band -> [a, b]"
    return None


def serving():
    """True when t_urmab replaces served t. Fails closed (False) if the switch doc cannot be read."""
    if not (ENABLED and SERVE):
        return False
    try:
        from .. import runtime_tables
        doc = runtime_tables.get(SERVE_TABLE, SERVE_PATH, _valid_serve)
    except Exception as e:  # noqa: BLE001
        logging.warning(f"  ⚠  urma_blend_shadow: serve switch unreadable ({e}); not serving")
        return False
    return bool(doc and doc.get("serve"))


def apply(entry, lead_h=None):
    """Serve t_urmab in place of t. Keeps the replaced value as t_pre_urmab. True when it fired.
    v0.7.208: at 0-5h only 2-5h is served (switch serve_t_short); 0-1h stays on the nowcast-anchored value
    (analysis/urma_blend_wf.py by lead: 0h -29.8%, 1h +7.0% n.s., 2-5h +23.2% [+10.1, +35.4] 7/7 d vs served, URMA)."""
    tu, told = entry.get("t_urmab"), entry.get("t")
    if tu is None or told is None or not serving():
        return False
    if lead_h is not None and lead_h < 6 and not (lead_h >= 2 and serving_dp("serve_t_short")):
        return False
    entry["t_pre_urmab"] = told
    entry["t_preempted_source_shadow"] = entry.get("t_selector_source")
    entry["t"] = tu
    entry["t_applied"] = "urmab"
    entry["t_selector_source"] = "urmab"
    return True


# v0.7.140: dew point blend (dp_urmab) served for dew point ONLY, 6-23h. Served humidity stays the humidity
# blend: building it from (t, dp) lost 10-17% to the served humidity in the walk-forward
# (analysis/urma_dp_h_coupling.py), so the entry is flagged `dp_urmab_independent` and
# decay_apply.recompute_derived_moisture_arrays leaves corrected_humidity alone for those hours.
# Switches in urma_blend_serve.json: "serve_dp" = 6-23h (on since v0.7.175), "serve_dp_long" = 24-47h (v0.7.176,
# on since v0.7.178). Absent = off. The collector reads the bundled data/ copy unless a
# runtime_tables/ copy exists in GCS; none does (11-29), so a flip is a repo edit + collector deploy.
SERVE_DP_BANDS = ("6-11", "12-23")
SERVE_DP_LONG_BANDS = ("24-47",)
# v0.7.182: "serve_dp_short" = 0-5h. Walk-forward holdout vs served +28.9% [+18.5, +37.5] 26/31 d (served dp 0-5h
# was the tblend on every day 10-25..11-29), vs weather.gov +23.6% [+13.2, +33.0]; forward 5/5 d +44.5% vs served.
SERVE_DP_SHORT_BANDS = ("0-5",)


def serving_dp(key="serve_dp"):
    """True when switch `key` (serve_dp or serve_dp_long) is on. Fails closed (False)."""
    if not ENABLED:
        return False
    try:
        from .. import runtime_tables
        doc = runtime_tables.get(SERVE_TABLE, SERVE_PATH, _valid_serve)
    except Exception as e:  # noqa: BLE001
        logging.warning(f"  ⚠  urma_blend_shadow: serve switch unreadable ({e}); not serving dp")
        return False
    return bool(doc and doc.get(key) is True)


def apply_dp(entry, lead_h):
    """Serve dp_urmab in place of dp at 6-23h (serve_dp), 24-47h (serve_dp_long) and 0-5h (serve_dp_short). Keeps the replaced value
    as dp_pre_dpurmab. True when it fired."""
    du, dold = entry.get("dp_urmab"), entry.get("dp")
    if du is None or dold is None:
        return False
    band = _band(lead_h, WG_BANDS)
    if not ((band in SERVE_DP_BANDS and serving_dp()) or (band in SERVE_DP_LONG_BANDS and serving_dp("serve_dp_long"))
            or (band in SERVE_DP_SHORT_BANDS and serving_dp("serve_dp_short"))):
        return False
    entry["dp_pre_dpurmab"] = dold
    entry.setdefault("dp_pre_urmab", dold)
    entry["dp"] = du
    entry["dp_applied"] = "urmab"
    entry["dp_selector_source"] = "urmab"
    entry["dp_urmab_independent"] = True
    return True


# v0.7.255: on light-wind hours (served ws < 5 mph) dew point is the mean of the served value and weather.gov (dp_nws) at
# 2-47h. Nothing is fitted. analysis/one_off/still_hours_dp_stations_0101.py, 18 d 12-02..12-30: +13.2% [+5.4,+22.5] vs served
# on URMA, +12.8% [+7.5,+18.5] on stations, 13/18 d. The condition was picked after trying 3 still-air definitions x 4 sources,
# so expect less going forward. Pair log layer "dpstill"; the replaced value is dp_pre_dpstill. Only on independent-dp hours,
# so the shown humidity does not move. Kill switch {"serve_dp_still": false} (absent = off).
SERVE_DP_STILL_MAX_WS = 5.0
SERVE_DP_STILL_MIN_LEAD = 2


def apply_dp_still(entry, lead_h):
    """Serve mean(dp, dp_nws) when the served wind is under 5 mph, 2-47h. Runs after every recipe that reads or sets dp or ws."""
    old, nws, ws = entry.get("dp"), entry.get("dp_nws"), entry.get("ws")
    if (old is None or nws is None or ws is None or ws >= SERVE_DP_STILL_MAX_WS
            or lead_h < SERVE_DP_STILL_MIN_LEAD or lead_h > 47
            or not entry.get("dp_urmab_independent") or not serving_dp("serve_dp_still")):
        return False
    entry["dp_pre_dpstill"] = old
    entry["dp"] = entry["dp_dpstill"] = round((float(old) + float(nws)) / 2.0, 1)
    entry["dp_applied"] = "dpstill"
    entry["dp_selector_source"] = "urmab"
    return True


# v0.7.154: high cloud served as raw HRRR (ch_l1) at 6-23h. On satellite truth (GOES-19 ACHAC cloud-top height at the Cove,
# analysis/goes_cloud_layers.py; the airport ceilometer cannot see above 12,000 ft) raw HRRR beat served ch by +37.7% [+15.4, +57.1]
# over 22 holdout days, both halves positive (7 km cutoff +34.8, 8 km +28.3). Nothing is fitted: ch_l1 was already logged.
# Served cc does not read ch (cc = NBM selector pick), so cc is unchanged. Kill switch: {"serve_ch": false} in urma_blend_serve.json
# (default false when the key is absent). The replaced value is kept as ch_pre_hrrr.
# v0.7.171: + 0-5h. GOES high-top truth, pair log 11-02..11-27, raw HRRR vs the value shown: +66.3% [+49.8, +78.0],
# 20/25 holdout days, halves +54/+80 (the shown 0-5h value leaned on the airport, which cannot see high cloud). Sunlight
# check: hours GOES calls high-cloudy get 0.44 of clear-day sun, GOES-clear hours 0.91. 24-47h +41.1% [+0.3, +65.7] but
# 11/25 days: not served.
# v0.7.184: + 24-47h. Raw HRRR vs the value shown, GOES high-top truth, pair log 33 valid days: +40.5% [+7.5, +62.1], halves
# +30/+48 (17/33 d: a few large days; raw NBM ties shown there, +0.4% [-15.5, +11.9]). The 24-47h serve never changed.
SERVE_CH_BANDS = ("0-5", "6-11", "12-23", "24-47")


def serving_ch():
    """True when raw HRRR ch replaces served ch at 6-23h. Fails closed (False)."""
    if not ENABLED:
        return False
    try:
        from .. import runtime_tables
        doc = runtime_tables.get(SERVE_TABLE, SERVE_PATH, _valid_serve)
    except Exception as e:  # noqa: BLE001
        logging.warning(f"  ⚠  urma_blend_shadow: serve switch unreadable ({e}); not serving ch")
        return False
    return bool(doc and doc.get("serve_ch") is True)


def apply_ch(entry, lead_h):
    """Serve ch_l1 (raw HRRR high cloud) in place of ch at 0-23h. Keeps the replaced value as ch_pre_hrrr. True when it fired."""
    hr, old = entry.get("ch_l1"), entry.get("ch")
    # v0.7.170: on HRRR-routed hours entry["ch"] is the legacy L2 key (== ch_l1 for ch), not what the app showed;
    # the shown value is the applied cascade layer. Was saving L2, so ch_goes_score compared raw HRRR with itself.
    if entry.get("ch_selector_source") not in ("nbm", "l1_blend", "nws", "blend", "tblend", "urmab"):
        old = entry.get(f"ch_{entry.get('ch_applied')}", old)
    if hr is None or old is None or _band(lead_h, WG_BANDS) not in SERVE_CH_BANDS or not serving_ch():
        return False
    entry["ch_pre_hrrr"] = old
    entry["ch"] = hr
    entry["ch_applied"] = "hrrr_sat"
    entry["ch_selector_source"] = "hrrr"
    return True


# v0.7.169: wind speed served as raw NBM at 6-23h. The served ws was a terminal blend (HRRR/NBM/ECMWF) fit on the
# model-blended `observed`, whose sheltered anemometers read low and pulled weight toward ECMWF (5.9 mph low in the
# 11-26 Wind Advisory). On URMA 10 m wind (analysis/urma_blend_wf_ws.py, 24 holdout days) raw NBM beat served
# +4.2% [+0.4, +9.2] at 6-11h and +5.2% [+1.0, +10.9] at 12-23h; 24-47h +4.1% [-0.6, +10.6] does not pass and
# 0-5h keeps the station nowcast. URMA is a fair open-air truth by direction (analysis/wind_shelter_by_direction.py:
# KBOS / URMA flat across sectors). Nothing is fitted. Applied tag raw_nbm, so the pair log's error_raw_nbm is
# the served error; the replaced value is kept as ws_pre_urmab (pair log error_pre_urmab).
# Kill switch: {"serve_ws": false} in urma_blend_serve.json (default false when the key is absent).
SERVE_WS_BANDS = ("6-11", "12-23")


def serving_ws():
    """True when raw NBM ws replaces served ws at 6-23h. Fails closed (False)."""
    if not ENABLED:
        return False
    try:
        from .. import runtime_tables
        doc = runtime_tables.get(SERVE_TABLE, SERVE_PATH, _valid_serve)
    except Exception as e:  # noqa: BLE001
        logging.warning(f"  ⚠  urma_blend_shadow: serve switch unreadable ({e}); not serving ws")
        return False
    return bool(doc and doc.get("serve_ws") is True)


def apply_ws(entry, lead_h):
    """Serve ws_raw_nbm in place of ws at 6-23h. Keeps the replaced value as ws_pre_urmab. True when it fired."""
    nb, old = entry.get("ws_raw_nbm"), entry.get("ws")
    if nb is None or old is None or _band(lead_h, BANDS) not in SERVE_WS_BANDS or not serving_ws():
        return False
    entry["ws_pre_urmab"] = old
    entry["ws_preempted_source_shadow"] = entry.get("ws_selector_source")
    entry["ws"] = nb
    entry["ws_applied"] = "raw_nbm"
    entry["ws_selector_source"] = "nbm"
    return True


# v0.7.177: ws_urmab (HRRR/NBM/ECMWF weights fit on URMA 10 m wind, no bias term) served at 0-5h, replacing the
# station nowcast. analysis/urma_blend_wf_ws.py, open directions, 27 holdout days: vs served +11.7% [+3.2, +19.7]
# 19/27 d, halves +6.6/+16.3; vs raw NBM +9.7% [+0.8, +17.3] 16/27 d. Forward shadow (open directions, 0-5h): vs served
# +5.9% [-10.6, +17.3] over 10 d, last 7 d +7.5..+29.6% on 6 of 7 days (the first three days were the first table fit).
# Kill switch: {"serve_ws_short": false} in urma_blend_serve.json (absent = off). The replaced value is kept as ws_pre_urmab.
SERVE_WS_SHORT_BANDS = ("0-5",)


def serving_ws_short():
    """True when ws_urmab replaces served ws at 0-5h. Fails closed (False)."""
    if not ENABLED:
        return False
    try:
        from .. import runtime_tables
        doc = runtime_tables.get(SERVE_TABLE, SERVE_PATH, _valid_serve)
    except Exception as e:  # noqa: BLE001
        logging.warning(f"  ⚠  urma_blend_shadow: serve switch unreadable ({e}); not serving ws 0-5h")
        return False
    return bool(doc and doc.get("serve_ws_short") is True)


def apply_ws_short(entry, lead_h):
    """Serve ws_urmab in place of ws at 0-5h. Keeps the replaced value as ws_pre_urmab. True when it fired."""
    wu, old = entry.get("ws_urmab"), entry.get("ws")
    if wu is None or old is None or _band(lead_h, WG_BANDS) not in SERVE_WS_SHORT_BANDS or not serving_ws_short():
        return False
    entry["ws_pre_urmab"] = old
    entry["ws_preempted_source_shadow"] = entry.get("ws_selector_source")
    entry["ws"] = wu
    entry["ws_applied"] = "urmab"
    entry["ws_selector_source"] = "urmab"
    return True


# v0.7.179: ws_urmab also served at 6-11h (replacing raw NBM), shipped on the looser one-user bar (Joe 12-03):
# analysis/urma_blend_wf_ws.py holdout after the last serve change, 6 days: vs served +14.9% [+0.2, +25.4] 4/6 d,
# halves +11.2/+18.9. 12-23h and 24-47h fail and stay raw NBM / served.
# Kill switch: {"serve_ws_mid": false} in urma_blend_serve.json (absent = off). The replaced value is kept as ws_pre_urmab.
SERVE_WS_MID_BANDS = ("6-11",)


def serving_ws_mid():
    """True when ws_urmab replaces served ws at 6-11h. Fails closed (False)."""
    if not ENABLED:
        return False
    try:
        from .. import runtime_tables
        doc = runtime_tables.get(SERVE_TABLE, SERVE_PATH, _valid_serve)
    except Exception as e:  # noqa: BLE001
        logging.warning(f"  ⚠  urma_blend_shadow: serve switch unreadable ({e}); not serving ws 6-11h")
        return False
    return bool(doc and doc.get("serve_ws_mid") is True)


def apply_ws_mid(entry, lead_h):
    """Serve ws_urmab in place of ws at 6-11h. Keeps the replaced value as ws_pre_urmab. True when it fired."""
    wu, old = entry.get("ws_urmab"), entry.get("ws")
    if wu is None or old is None or _band(lead_h, WG_BANDS) not in SERVE_WS_MID_BANDS or not serving_ws_mid():
        return False
    entry["ws_pre_urmab"] = old
    entry["ws_preempted_source_shadow"] = entry.get("ws_selector_source")
    entry["ws"] = wu
    entry["ws_applied"] = "urmab"
    entry["ws_selector_source"] = "urmab"
    return True


# v0.7.180: ws_urmab also served at 12-23h (replacing raw NBM, which is what served there). The right baseline is raw NBM:
# analysis/urma_blend_wf_ws.py holdout (29 days, open directions) vs raw NBM +6.2% [+0.4, +11.7] 18/29 d, halves +2.2/+10.1.
# Kill switch: {"serve_ws_12": false} in urma_blend_serve.json (absent = off). The replaced value is kept as ws_pre_urmab.
SERVE_WS_12_BANDS = ("12-23",)


def serving_ws_12():
    """True when ws_urmab replaces served ws at 12-23h. Fails closed (False)."""
    if not ENABLED:
        return False
    try:
        from .. import runtime_tables
        doc = runtime_tables.get(SERVE_TABLE, SERVE_PATH, _valid_serve)
    except Exception as e:  # noqa: BLE001
        logging.warning(f"  ⚠  urma_blend_shadow: serve switch unreadable ({e}); not serving ws 12-23h")
        return False
    return bool(doc and doc.get("serve_ws_12") is True)


def apply_ws_12(entry, lead_h):
    """Serve ws_urmab in place of ws at 12-23h. Keeps the replaced value as ws_pre_urmab. True when it fired."""
    wu, old = entry.get("ws_urmab"), entry.get("ws")
    if wu is None or old is None or _band(lead_h, WG_BANDS) not in SERVE_WS_12_BANDS or not serving_ws_12():
        return False
    entry["ws_pre_urmab"] = old
    entry["ws_preempted_source_shadow"] = entry.get("ws_selector_source")
    entry["ws"] = wu
    entry["ws_applied"] = "urmab"
    entry["ws_selector_source"] = "urmab"
    return True


# v0.7.181: ws_urmab also served at 24-47h (replacing the served wind), shipped on the looser one-user bar (Joe 12-03):
# analysis/urma_blend_wf_ws.py holdout 29 days, open directions: vs raw NBM +3.9% [-1.7, +9.7] 17/29 d, halves +7.5/+0.4;
# vs served +4.6% [-0.5, +9.7] 17/29 d, halves +5.0/+4.3. Misses the strict lower-bound bar; point estimate and both halves positive.
# Kill switch: {"serve_ws_long": false} in urma_blend_serve.json (absent = off). The replaced value is kept as ws_pre_urmab.
SERVE_WS_LONG_BANDS = ("24-47",)


def serving_ws_long():
    """True when ws_urmab replaces served ws at 24-47h. Fails closed (False)."""
    if not ENABLED:
        return False
    try:
        from .. import runtime_tables
        doc = runtime_tables.get(SERVE_TABLE, SERVE_PATH, _valid_serve)
    except Exception as e:  # noqa: BLE001
        logging.warning(f"  ⚠  urma_blend_shadow: serve switch unreadable ({e}); not serving ws 24-47h")
        return False
    return bool(doc and doc.get("serve_ws_long") is True)


def apply_ws_long(entry, lead_h):
    """Serve ws_urmab in place of ws at 24-47h. Keeps the replaced value as ws_pre_urmab. True when it fired."""
    wu, old = entry.get("ws_urmab"), entry.get("ws")
    if wu is None or old is None or _band(lead_h, WG_BANDS) not in SERVE_WS_LONG_BANDS or not serving_ws_long():
        return False
    entry["ws_pre_urmab"] = old
    entry["ws_preempted_source_shadow"] = entry.get("ws_selector_source")
    entry["ws"] = wu
    entry["ws_applied"] = "urmab"
    entry["ws_selector_source"] = "urmab"
    return True


# v0.7.183: rain chance at 24-47h served as the average of the served pp and weather.gov's (pp_nws). Nothing is fitted.
# analysis/pp_mix_test (scratchpad pp_test.py), 31 full-coverage days (08-31..12-03), Brier vs served: 50/50 served+nws
# +5.9% [-0.4, +14.4] 22/31 d, halves +4.5/+8.3 (misses the strict lower-bound bar; shipped on the looser one-user bar).
# Served pp is L1 (no writeback before this); the mix is written back to hourly.precipitation_probability through the
# "urmab" selector source. Pair log layer "ppmix" (forecast_ppmix / error_ppmix, applied tag "ppmix"); the replaced value
# is pp_pre_urmab. Kill switch: {"serve_pp_long": false} in urma_blend_serve.json (absent = off).
SERVE_PP_LONG_BANDS = ("24-47",)


def serving_pp_long():
    """True when the served/weather.gov pp mix replaces served pp at 24-47h. Fails closed (False)."""
    if not ENABLED:
        return False
    try:
        from .. import runtime_tables
        doc = runtime_tables.get(SERVE_TABLE, SERVE_PATH, _valid_serve)
    except Exception as e:  # noqa: BLE001
        logging.warning(f"  ⚠  urma_blend_shadow: serve switch unreadable ({e}); not serving pp 24-47h")
        return False
    return bool(doc and doc.get("serve_pp_long") is True)


# v0.7.200: raw NBM added as a third input at 24-47h: mean(HRRR, weather.gov, raw NBM). analysis/pp_blend_wf.py (radar Brier,
# 7 wet days 11-22..12-12, walk-forward): vs the two-way mean +9.9% [+0.7, +15.4] 5/7 d, halves +2.2/+12.4; vs weather.gov +10.1%
# (two-way mean +0.2%). Thin (7 wet days, the dry stretch); kill switch {"serve_pp_long_nbm": false} restores the two-way mean.
def serving_pp_long_nbm():
    """True when raw NBM joins the 24-47h rain-chance mean. Fails closed (False)."""
    try:
        from .. import runtime_tables
        doc = runtime_tables.get(SERVE_TABLE, SERVE_PATH, _valid_serve)
    except Exception:  # noqa: BLE001
        return False
    return bool(doc and doc.get("serve_pp_long_nbm") is True)


def apply_pp_long(entry, lead_h):
    """Serve mean(pp, pp_nws, pp_raw_nbm) (v0.7.200; mean(pp, pp_nws) when NBM is missing) in place of pp at 24-47h.
    Keeps the replaced value as pp_pre_urmab. True when it fired."""
    old, nws = entry.get("pp"), entry.get("pp_nws")
    if old is None or nws is None or _band(lead_h, WG_BANDS) not in SERVE_PP_LONG_BANDS or not serving_pp_long():
        return False
    vals = [float(old), float(nws)]
    nb = entry.get("pp_raw_nbm")
    # NBM sometimes drops to 0 for one hour inside a 100% stretch (12-13 run, lead 36): leave it out when it sits > 60 points
    # from the HRRR / weather.gov mean (1-2 of ~40 wet hours per lead at 37-44h).
    if nb is not None and abs(float(nb) - sum(vals) / 2.0) <= 60 and serving_pp_long_nbm():
        vals.append(float(nb))
    entry["pp_pre_urmab"] = old
    entry["pp"] = entry["pp_ppmix"] = int(round(sum(vals) / len(vals)))
    entry["pp_applied"] = "ppmix"
    entry["pp_selector_source"] = "urmab"
    return True


# v0.7.192: wind direction served as the circular mean of weather.gov (wd_nws) and raw NBM (wd_raw_nbm) at 2-47h. Nothing is fitted.
# wd was scored on the logged "observed" direction, which sits 34 deg from URMA 10 m direction in open air (URMA wind >= 8 mph),
# and the NBM L3 layer (served on ~80% of hours) was fitted to it: against URMA direction served wd was 16-20 deg off, weather.gov
# 11-12, raw NBM 10-13. analysis scratch wd_ship.py (942 URMA-direction hours 11-02..12-11, holdout days >= 11-03, 35 d): the mean
# beats served +46.8/+43.4/+42.0/+39.5% (0-5/6-11/12-23/24-47h, lo > 0, halves agree) and is >= weather.gov (+8.6% [+3.4,+14.2] at
# 0-5h, spans 0 elsewhere). Pair log layer "wdmix" (forecast_wdmix / error_wdmix, applied tag "wdmix"); the replaced value is
# wd_pre_urmab. Hours with only one of the two sources serve that one. Kill switch: {"serve_wd": false} in urma_blend_serve.json.
SERVE_WD_MIN_LEAD = 2
# v0.7.202: also at 0-1h under serve_wd_short. Those hours kept the L3_NBM value anchored to the station direction: on URMA
# direction (37 holdout d) served 32.9/27.6 deg vs the mean 10.5/10.6 at lead 0/1 (+67.9% [+57.8,+75.4], +60.9% [+49.5,+69.9],
# 35/37 d); since the v0.7.195 station calibration still 11-16 vs 6-12 deg (2 d). The Right Now direction is current.wind_direction
# (stations), not this array, so it does not move.
SERVE_WD_SHORT_MIN_LEAD = 0
# v0.7.218: ECMWF IFS 10 m direction (wd_ecmwf) joins the mean at 0-47h under serve_wd_ecmwf: circular mean(weather.gov, raw NBM,
# ECMWF). Nothing is fitted. ship_rule walk-forward vs the 2-source mean on URMA direction (URMA wind >= 8 mph, 42 holdout d,
# analysis/wd_blend_wf.py --ecmwf and the equal-mix check): +7.0% [+1.6,+11.7] / +7.5% [+2.7,+12.1] / +8.4% [+3.4,+13.2] /
# +7.7% [+2.7,+13.0] at 0-5/6-11/12-23/24-47h, both halves positive in every band; the same data fitted per band gave +10% (0-23h)
# but the equal mix is what ships. Hours without ECMWF direction serve the 2-source mean. Kill switch {"serve_wd_ecmwf": false}.


def serving_wd(key="serve_wd"):
    """True when the weather.gov / raw NBM direction mean replaces served wd (serve_wd 2-47h, serve_wd_short 0-1h). Fails closed."""
    if not ENABLED:
        return False
    try:
        from .. import runtime_tables
        doc = runtime_tables.get(SERVE_TABLE, SERVE_PATH, _valid_serve)
    except Exception as e:  # noqa: BLE001
        logging.warning(f"  ⚠  urma_blend_shadow: serve switch unreadable ({e}); not serving wd")
        return False
    return bool(doc and doc.get(key) is True)


def apply_wd(entry, lead_h):
    """Serve the circular mean of wd_nws and wd_raw_nbm in place of wd at 2-47h. Keeps the replaced value as wd_pre_urmab. True when it fired."""
    old = entry.get("wd")
    srcs = [float(v) for v in (entry.get("wd_nws"), entry.get("wd_raw_nbm")) if v is not None]
    if entry.get("wd_ecmwf") is not None and serving_wd("serve_wd_ecmwf"):
        srcs.append(float(entry["wd_ecmwf"]))
    if (old is None or not srcs or lead_h < SERVE_WD_SHORT_MIN_LEAD or lead_h > 47
            or not serving_wd("serve_wd" if lead_h >= SERVE_WD_MIN_LEAD else "serve_wd_short")):
        return False
    x = sum(math.sin(math.radians(a)) for a in srcs)
    y = sum(math.cos(math.radians(a)) for a in srcs)
    if abs(x) < 1e-9 and abs(y) < 1e-9:   # exactly opposed: no defined mean, keep the served value
        return False
    entry["wd_pre_urmab"] = old
    entry["wd"] = entry["wd_wdmix"] = int(round(math.degrees(math.atan2(x, y)))) % 360
    entry["wd_applied"] = "wdmix"
    entry["wd_selector_source"] = "urmab"
    return True


# v0.7.197: relative humidity served as the mean of the served value and weather.gov (h_nws) at 6-47h. Nothing is fitted.
# On the Mesonet (observed_stations, the h truth since 11-22) served h runs moist by +3.0/+4.6/+4.8 RH at 6-11/12-23/24-47h,
# weather.gov by -0.6/-0.6/-1.0. analysis/h_nws_mix.py (holdout 20-21 d, 11-22..12-12): the mean beats served +17.4% [+6.9,+25.9],
# +23.8% [+12.1,+32.3], +27.3% [+16.5,+35.2], both halves positive, and beats served minus its own bias (24-47h MAE 4.73 vs 5.40).
# On URMA (NBM's calibration target, ~2.5 RH moister than the stations) the mean does not pass (-4.8/+5.2/+11.5%): the Cove
# stations are the truth we serve to. 2-5h fails (+7.1% [-0.8,+13.7]), so it stays. Fires only on hours whose dp is the independent
# URMA dew point (dp_urmab_independent), because on other hours collector.main rebuilds h from (t, dp) and the shown h would not move.
# Pair log layer "hmix" (forecast_hmix / error_hmix, applied tag "hmix"); the replaced value is h_pre_hmix.
# Kill switch: {"serve_h": false} in urma_blend_serve.json (absent = off).
SERVE_H_MIN_LEAD = 6
# v0.7.201: the same mean at 2-5h under its own switch (serve_h_short), the first ship_rule TIER2 ship: h_nws_mix.py,
# Mesonet, 22 holdout d: +8.2% [-0.4, +15.3], 80% interval > 0, 16/22 d, halves +11.3/+5.5. Revert if the Losing list
# shows h 0-5 losing on >= 5 days.
SERVE_H_SHORT_MIN_LEAD = 2


def serving_h(key="serve_h"):
    """True when the served / weather.gov humidity mean replaces served h (key: serve_h 6-47h, serve_h_short 2-5h). Fails closed."""
    if not ENABLED:
        return False
    try:
        from .. import runtime_tables
        doc = runtime_tables.get(SERVE_TABLE, SERVE_PATH, _valid_serve)
    except Exception as e:  # noqa: BLE001
        logging.warning(f"  ⚠  urma_blend_shadow: serve switch unreadable ({e}); not serving h")
        return False
    return bool(doc and doc.get(key) is True)


def apply_h(entry, lead_h):
    """Serve mean(h, h_nws) in place of h at 6-47h on independent-dp hours. Keeps the replaced value as h_pre_hmix. True when it fired."""
    old, nws = entry.get("h"), entry.get("h_nws")
    if (old is None or nws is None or lead_h < SERVE_H_SHORT_MIN_LEAD or lead_h > 47
            or not entry.get("dp_urmab_independent")
            or not serving_h("serve_h" if lead_h >= SERVE_H_MIN_LEAD else "serve_h_short")):
        return False
    entry["h_pre_hmix"] = old
    entry["h"] = entry["h_hmix"] = int(round(min(100.0, max(0.0, (float(old) + float(nws)) / 2.0))))
    entry["h_applied"] = "hmix"
    entry["h_selector_source"] = "urmab"
    return True


# v0.7.198: wind gusts served as raw NBM at 0-47h. v0.7.141 (11-23) dropped the gust L3_NBM layer to serve raw NBM, but the
# terminal blend still mixed in the HRRR cascade (w 0.2, fit on street-level station gusts that read low), so only ~10% of
# served gust hours equalled raw NBM. analysis/wg_tblend_bypass.py, URMA gust, open directions, holdout after the 11-23 change:
# raw NBM vs served 0-5h +24.8% [+15.9,+33.3] 18/19 d (served 0-1h 5.37 vs NBM 3.07 mph); 6-11 +0.7%, 12-23 +3.0%, 24-47 +4.8%
# (intervals span 0, halves positive bar one -0.7). Raw NBM is the normal source, so 6-47h is parity at worst. Floored at the
# served wind speed (gust >= wind). Pair log layer "wgnbm" (forecast_wgnbm); the replaced value is wg_pre_wgnbm.
# Kill switch: {"serve_wg": false} in urma_blend_serve.json (absent = off).
def serving_wg():
    """True when raw NBM gusts replace served wg at 0-47h. Fails closed (False)."""
    if not ENABLED:
        return False
    try:
        from .. import runtime_tables
        doc = runtime_tables.get(SERVE_TABLE, SERVE_PATH, _valid_serve)
    except Exception as e:  # noqa: BLE001
        logging.warning(f"  ⚠  urma_blend_shadow: serve switch unreadable ({e}); not serving wg")
        return False
    return bool(doc and doc.get("serve_wg") is True)


def apply_wg(entry, lead_h):
    """Serve max(wg_raw_nbm, ws) in place of wg at 0-47h. Keeps the replaced value as wg_pre_wgnbm. True when it fired."""
    nb, old = entry.get("wg_raw_nbm"), entry.get("wg")
    if nb is None or old is None or lead_h < 0 or lead_h > 47 or not serving_wg():
        return False
    ws = entry.get("ws")
    v = max(float(nb), float(ws)) if ws is not None else float(nb)
    entry["wg_pre_wgnbm"] = old
    entry["wg_preempted_source_shadow"] = entry.get("wg_selector_source")
    entry["wg"] = entry["wg_wgnbm"] = round(v, 1)
    entry["wg_applied"] = "wgnbm"
    entry["wg_selector_source"] = "nbm"
    return True


# v0.7.199: hourly rain amount (pa, inches) served as raw NBM at 0-5h and mean(raw NBM, weather.gov) at 6-47h; it was raw HRRR.
# analysis/pa_source_test.py, truth = MRMS 1 h QPE at the Cove, 21-22 holdout days: raw NBM vs served 0-5h +37.0% [+30.0,+43.4];
# mean vs served 6-11h +22.9% [+2.0,+38.3], 12-23h +22.0% [-9.5,+39.1] (fails, point estimate only), 24-47h +31.4% [+20.6,+44.7].
# Wet-hour MAE (>= 0.01 in) served 0.076-0.094 in vs mean 0.047-0.055. When weather.gov is missing at 6-47h raw NBM alone is served;
# when NBM is missing nothing changes. Pair log layer "pamix" (forecast_pamix); the replaced value is pa_pre_pamix.
# Kill switch: {"serve_pa": false} in urma_blend_serve.json (absent = off).
# v0.7.217: cloud cover served as the mean of raw NBM and weather.gov sky cover at 24-47h; it was raw NBM. Nothing is fitted.
# ship_rule (holdout 11-03..12-16, valid-day bootstrap, mix vs served on identical rows): 24-47h on URMA +4.5% [+0.5,+8.2] 16/24 d,
# halves +8.8/+0.2; on the METAR-based observation +6.5% [+2.5,+10.7] 18/24 d, halves +11.1/+2.2. 0-1h, 6-11h and 12-23h fail (a
# half is negative on at least one truth) and 2-5h is +3.6% [0.0,+7.0] on URMA but +1.4% on METAR, so only 24-47h ships.
# When weather.gov is missing nothing changes. Pair log layer "ccmix" (forecast_ccmix); the replaced value is cc_pre_ccmix.
# Kill switch: {"serve_cc_long": false} in urma_blend_serve.json (absent = off).
SERVE_CC_MIN_LEAD = 24


def serving_cc_long():
    """True when the NBM / weather.gov cloud-cover mean replaces served cc at 24-47h. Fails closed (False)."""
    if not ENABLED:
        return False
    try:
        from .. import runtime_tables
        doc = runtime_tables.get(SERVE_TABLE, SERVE_PATH, _valid_serve)
    except Exception as e:  # noqa: BLE001
        logging.warning(f"  ⚠  urma_blend_shadow: serve switch unreadable ({e}); not serving cc")
        return False
    return bool(doc and doc.get("serve_cc_long") is True)


def apply_cc_long(entry, lead_h):
    """Serve mean(raw NBM cc, weather.gov cc) in place of cc at 24-47h. Keeps the replaced value as cc_pre_ccmix."""
    old, nb, nws = entry.get("cc"), entry.get("cc_raw_nbm"), entry.get("cc_nws")
    if old is None or nb is None or nws is None or lead_h < SERVE_CC_MIN_LEAD or lead_h > 47 or not serving_cc_long():
        return False
    entry["cc_pre_ccmix"] = old
    entry["cc"] = entry["cc_ccmix"] = int(round(min(100.0, max(0.0, (float(nb) + float(nws)) / 2.0))))
    entry["cc_applied"] = "ccmix"
    entry["cc_selector_source"] = "urmab"
    return True


def serving_pa():
    """True when the NBM / weather.gov rain amount replaces served pa at 0-47h. Fails closed (False)."""
    if not ENABLED:
        return False
    try:
        from .. import runtime_tables
        doc = runtime_tables.get(SERVE_TABLE, SERVE_PATH, _valid_serve)
    except Exception as e:  # noqa: BLE001
        logging.warning(f"  ⚠  urma_blend_shadow: serve switch unreadable ({e}); not serving pa")
        return False
    return bool(doc and doc.get("serve_pa") is True)


def apply_pa(entry, lead_h):
    """Serve raw NBM (0-5h) or mean(raw NBM, weather.gov) (6-47h) in place of pa. Keeps the replaced value as pa_pre_pamix."""
    old, nb, nws = entry.get("pa"), entry.get("pa_raw_nbm"), entry.get("pa_nws")
    if old is None or nb is None or lead_h < 0 or lead_h > 47 or not serving_pa():
        return False
    v = float(nb) if (lead_h < 6 or nws is None) else (float(nb) + float(nws)) / 2.0
    entry["pa_pre_pamix"] = old
    entry["pa"] = entry["pa_pamix"] = round(max(0.0, v), 3)
    entry["pa_applied"] = "pamix"
    entry["pa_selector_source"] = "urmab"
    return True


# v0.7.187: rain chance at 0-23h recalibrated (Platt, per band) against RADAR truth (MRMS 1h QPE >= 0.25 mm at the Cove).
# Against radar served pp under-forecasts low and mid probabilities (fc 14% -> radar 21%, 24% -> 35%, 34% -> 43%); the pair-log
# gauge truth before v0.7.124 (11-20; instantaneous rate) over-called wet hours (gauge-only wet 11% Sep, 5% Oct) and hid it.
# On the station-network rule used since 11-21 the radar-fit curve still wins +25.5/+20.9/+12.9% (0-5/6-11/12-23h, lo > 0, 14-15/18 d).
# p' = sigmoid(a * logit(p) + b), (a, b) from analysis/mrms_truth_backfill + pp_cal_radar walk-forward (100 d, stable across
# halves: 0-5h a 1.44/1.47 b 1.02/0.86). Walk-forward vs served on radar: 0-5h +11.7%, 6-11h +10.0%, 12-23h +7.6% (24/35 d,
# halves +9.5/+15.7); vs weather.gov on radar 0-5h +31.6% [+14.5,+47.6]. Shipped on the looser one-user bar (lo < 0 vs served).
# Table in urma_blend_serve.json "pp_cal" {band: [a, b]}; kill switch serve_pp_cal (absent = off). Pair-log layer "ppcal"
# (forecast_ppcal / error_ppcal, applied tag "ppcal"); the replaced value is pp_pre_ppcal.
PP_CAL_BANDS = ("0-5", "6-11", "12-23")


def _pp_cal_doc():
    try:
        from .. import runtime_tables
        doc = runtime_tables.get(SERVE_TABLE, SERVE_PATH, _valid_serve)
    except Exception as e:  # noqa: BLE001
        logging.warning(f"  ⚠  urma_blend_shadow: serve switch unreadable ({e}); not serving pp calibration")
        return None
    return doc if (doc and doc.get("serve_pp_cal") is True) else None


def apply_pp_cal(entry, lead_h):
    """Recalibrate served pp at 0-23h with the band's Platt (a, b). Keeps the replaced value as pp_pre_ppcal. True when it fired."""
    old = entry.get("pp")
    band = _band(lead_h, WG_BANDS)
    if old is None or band not in PP_CAL_BANDS or not ENABLED:
        return False
    doc = _pp_cal_doc()
    ab = (doc or {}).get("pp_cal", {}).get(band) if doc else None
    if not ab:
        return False
    p = min(max(float(old) / 100.0, 1e-3), 1 - 1e-3)
    z = ab[0] * math.log(p / (1 - p)) + ab[1]
    new = int(round(100.0 / (1.0 + math.exp(-max(-30.0, min(30.0, z))))))
    entry["pp_pre_ppcal"] = old
    entry["pp"] = entry["pp_ppcal"] = max(0, min(100, new))
    entry["pp_applied"] = "ppcal"
    entry["pp_selector_source"] = "urmab"
    return True

# v0.7.220: pp at 12-19 h = mean(served pp, logistic(HRRR pp, ECMWF precip), weather.gov). 12-19 walk-forward on radar truth
# (analysis/pp_ecmwf_wf.py, 10 wet days, band 12-23): vs served +5.4% [-2.1,+11.2] 7/10 d halves +9.95/+2.51 (tier 2), vs weather.gov
# +12.5% [-4.0,+30.7]. At 12-23 h the fitted ECMWF weight is ~0 (-0.07): the gain is weather.gov joining the mean (control s_nws
# +5.7%), so ECMWF only rides along. 24-47 h fails vs served (+3.0% [-1.6,+10.2]) and is not served; pa_ecmwf is stamped there for a
# forward read. Only leads 12-19 so the 20-27 h seam blend is untouched. Table "pp_ecmwf" {band: [a_hrrr, b_ecmwf, c]} in
# urma_blend_serve.json (analysis/pp_ecmwf_fit.py); replaced value kept as pp_pre_ppecmwf. Kill switch {"serve_pp_ecmwf": false}.
PP_ECMWF_LEADS = (12, 19)


def serving_pp_ecmwf():
    """The pp_ecmwf table when the switch is on, else None. Fails closed."""
    if not ENABLED:
        return None
    try:
        from .. import runtime_tables
        doc = runtime_tables.get(SERVE_TABLE, SERVE_PATH, _valid_serve)
    except Exception as e:  # noqa: BLE001
        logging.warning(f"  ⚠  urma_blend_shadow: serve switch unreadable ({e}); not serving pp_ecmwf")
        return None
    return (doc.get("pp_ecmwf") or {}).get("12-23") if doc and doc.get("serve_pp_ecmwf") is True else None


def apply_pp_ecmwf(entry, lead_h):
    """Run after apply_pp_cal / apply_pp_seam. True when it fired."""
    if not PP_ECMWF_LEADS[0] <= lead_h <= PP_ECMWF_LEADS[1]:
        return False
    old, h1, nws, ec = entry.get("pp"), entry.get("pp_l1"), entry.get("pp_nws"), entry.get("pa_ecmwf")
    if None in (old, h1, nws, ec):
        return False
    abc = serving_pp_ecmwf()
    if not abc:
        return False
    p = min(max(float(h1) / 100.0, 1e-3), 1 - 1e-3)
    z = abc[0] * math.log(p / (1 - p)) + abc[1] * math.log1p(100.0 * max(float(ec), 0.0)) + abc[2]
    e_lr = 100.0 / (1.0 + math.exp(-max(-30.0, min(30.0, z))))
    entry["pp_pre_ppecmwf"] = old
    entry["pp"] = entry["pp_ppecmwf"] = max(0, min(100, int(round((float(old) + e_lr + float(nws)) / 3.0))))
    entry["pp_applied"] = "ppecmwf"
    entry["pp_selector_source"] = "urmab"
    return True


# v0.7.206: smooth the 23/24 h rain-chance seam. Leads 0-23 are Platt-recalibrated HRRR-feed pp (v0.7.187), leads 24-47 the
# mean of that feed, weather.gov and raw NBM (v0.7.200); on 12-13 the two methods gave 33% at 1 PM and 12% at 2 PM, and the
# briefing's rain start landed on the blip. Over 20-27 h the served value moves linearly from the 12-23 h Platt value to the
# 24-47 h mean (w = (lead - 20) / 8). Radar Brier, 22 wet-season days since 11-22: +1.3% at 16-23 h, +1.0% at 24-31 h (19/22 d),
# not significant, never worse; the 12-23 Platt was partly fitted on those days. Kill switch {"serve_pp_seam": false}.
PP_SEAM_LO, PP_SEAM_HI = 20, 28


def apply_pp_seam(entry, lead_h):
    """Run after apply_pp_long and apply_pp_cal. Blend Platt(feed) and mean(feed, weather.gov, NBM) over 20-27 h. True when it fired."""
    if not PP_SEAM_LO <= lead_h < PP_SEAM_HI:
        return False
    doc = _pp_cal_doc()
    if not doc or doc.get("serve_pp_seam") is not True:
        return False
    ab = (doc.get("pp_cal") or {}).get("12-23")
    base = entry.get("pp_pre_ppcal", entry.get("pp_pre_urmab", entry.get("pp")))
    nws = entry.get("pp_nws")
    if not ab or base is None or nws is None:
        return False
    p = min(max(float(base) / 100.0, 1e-3), 1 - 1e-3)
    platt = 100.0 / (1.0 + math.exp(-max(-30.0, min(30.0, ab[0] * math.log(p / (1 - p)) + ab[1]))))
    vals = [float(base), float(nws)]
    nb = entry.get("pp_raw_nbm")
    if nb is not None and abs(float(nb) - sum(vals) / 2.0) <= 60:
        vals.append(float(nb))
    w = (lead_h - PP_SEAM_LO) / float(PP_SEAM_HI - PP_SEAM_LO)
    entry["pp_pre_ppseam"] = entry.get("pp")
    entry["pp"] = entry["pp_ppseam"] = max(0, min(100, int(round((1 - w) * platt + w * sum(vals) / len(vals)))))
    entry["pp_applied"] = "ppseam"
    entry["pp_selector_source"] = "urmab"
    return True



# v0.7.186: stronger L2 for t at 2-5h. L2 adds delta = t_l2 - t_l1 (weighted station bias) to raw HRRR; the served t at 2-5h
# is L2 (field-blend HRRR weight 1.0), so t = served + (K - 1) * delta with K = 2.0 doubles the applied station bias.
# analysis/l2_amplitude_wf on URMA truth (12-06, 30 d): fixed K 2.0 +9.8% [+4.2, +14.6] 20/30 d, halves +4.6/+13.5;
# walk-forward alpha +9.5% [+4.3, +14.2] 15/23 d (alpha drifting up 1.8 -> 2.6). K 2.5 fails (lo +0.1, first half -1.6).
# Pair log layer "l2amp" (forecast_l2amp / error_l2amp); the replaced value is t_pre_l2amp.
# Kill switch: {"serve_t_l2amp": false} in urma_blend_serve.json (absent = off).
SERVE_T_L2AMP_BANDS = ("2-5",)
T_L2AMP_K = 2.0


def serving_t_l2amp():
    """True when t at 2-5h is served with the L2 station bias amplified. Fails closed (False)."""
    if not ENABLED:
        return False
    try:
        from .. import runtime_tables
        doc = runtime_tables.get(SERVE_TABLE, SERVE_PATH, _valid_serve)
    except Exception as e:  # noqa: BLE001
        logging.warning(f"  ⚠  urma_blend_shadow: serve switch unreadable ({e}); not serving t 2-5h L2 amp")
        return False
    return bool(doc and doc.get("serve_t_l2amp") is True)


def apply_t_l2amp(entry, lead_h):
    """t = served t + (K - 1) * (t_l2 - t_l1) at 2-5h. Keeps the replaced value as t_pre_l2amp. True when it fired."""
    old, l1, l2 = entry.get("t"), entry.get("t_l1"), entry.get("t_l2")
    if None in (old, l1, l2) or not (2 <= lead_h < 6) or not serving_t_l2amp():
        return False
    if entry.get("t_applied") == "urmab":   # v0.7.208: serve_t_short serves t_urmab at 2-5h; l2amp must not stack on it (untested)
        return False
    entry["t_pre_l2amp"] = old
    entry["t"] = entry["t_l2amp"] = round(float(old) + (T_L2AMP_K - 1.0) * (float(l2) - float(l1)), 1)
    entry["t_applied"] = "l2amp"
    entry["t_selector_source"] = "urmab"
    return True
