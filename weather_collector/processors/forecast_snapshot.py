"""
Rolling log of corrected 48h forecast snapshots, stored in GCS.

Every collector run writes one compact snapshot of what we think the next
48 hours will look like. Kept for RETENTION_DAYS days for downstream
forecast-vs-observed calibration (decay curves, POP accuracy, dew point
drift, etc.). One entry per hour, fields use short keys to keep file
size manageable across two weeks of 10-minute runs.
"""
import logging
import math
from datetime import datetime, timedelta, timezone as _dt_timezone

import pytz

from ..gcs_io import load_json, upload_json
from ..utils import magnus_dew_point_f
from . import cl_persistence_gate, ch_persistence_gate, wd_persistence_gate, urma_blend_shadow
from .ch_persistence_gate import (
    _cell_fires as _chp_cell_fires,
    _diurnal_skip as _chp_diurnal_skip,
    _lead_band as _chp_lead_band,
    _load_table as _chp_load_table,
    _persistence_source as _chp_persistence_source,
    _valid_hour_local as _chp_valid_hour_local,
)
from .forecast_text import _extract_nws_value, _extract_nws_interval


GCS_PATH = "forecast_log.json"
RETENTION_DAYS = 14
SNAPSHOT_HOURS = 48
TZ = pytz.timezone("America/New_York")

# 2026-09-05 v0.6.551: chp_nbm ch kill. Sentry HOT — layer help +32.1% →
# +0.8% (Δ +31.3pp) on fresh window; 4 se_flow/pre_frontal cells all
# flipped help→hurt as L4_NBM input got easier and persistence-of-obs
# blend didn't track. Small scope (~676 fresh rows) but net-negative on
# the NBM-routed ch path. Reversible; flip back when sentry clears.
CHP_NBM_CH_KILL = True


# v0.6.431 — NWS gridpoint (NBM-derived official NWS forecast) as an alternate
# forecast source alongside HRRR/GFS/Pirate. Stamped per-hour under `{short}_nws`
# so the pair log emits forecast_nws + error_nws for downstream benchmarking.
# NWS gridpoint properties are irregular-interval (typically hourly out to
# ~72h then 3-hourly) and each entry carries a validTime range; we align to
# our hourly grid by asking for the value valid at each hour's timestamp.
# Fields covered (NWS gridpoint returns unit-tagged values; we convert to
# our internal units):
#   t  ← temperature (degC → F)
#   dp ← dewpoint (degC → F)
#   pp ← probabilityOfPrecipitation (percent, no conversion)
#   ws ← windSpeed (km/h → mph)
#   wd ← windDirection (deg, no conversion)
# v0.7.130 (11-22, plan Step 3.6) — recorded only, so the scorecard can grade
# these against weather.gov after ~14 days; the selector never routes them to
# NWS (l1_selector._NWS_FIELDS_WIRE_ELIGIBLE):
#   h  ← relativeHumidity (percent)
#   wg ← windGust (km/h → mph)
#   cc ← skyCover (percent)
#   pa ← quantitativePrecipitation (mm per validTime block → in per hour)
# Not covered (NWS gridpoint returns no equivalent): cl, cm, ch, sr, pr.
_NWS_FIELDS = ("t", "dp", "pp", "ws", "wd", "h", "wg", "cc", "pa")

# Phase 1 (option-1 parallel HRRR/NBM cascade, 2026-08-18) — NBM CO grib
# point extract fetched hourly by nbm-ingester CF, stamped per-hour as
# {short}_raw_nbm so downstream (pair log, L2/L3/L4 NBM cascades, selector)
# have a clean HRRR-vs-NBM comparison. Fields NBM emits: see
# weather_collector/fetchers/nbm_point.py — no cl/cm/h/pr/pa/pp (single-
# source, HRRR-only forever).
_NBM_FIELDS = ("t", "dp", "ws", "wd", "wg", "sr", "cc", "ch", "h", "pa", "pp")  # pa+pp added v0.6.517; no L2+ cascade, raw_nbm stamps only for future selector eval

# Phase 2 (2026-08-18) — L2_nbm coverage. Intersection of (fields NBM emits)
# with (fields L2 corrects), minus derived (cc = Ccd(cl,cm,ch), dp = Magnus(t,h)).
# For each of these 5 fields the snapshot stamps {field}_l2_nbm using the
# same correction delta L2 applied to HRRR: `l2_nbm = raw_nbm + (l2_hrrr −
# raw_hrrr)`. Rationale: station-derived corrections are (in v1) treated as
# model-agnostic — the delta L2 computed for HRRR is what the NBM cascade
# would also need. Refinable in Phase 5+ once station-vs-NBM bias data
# accumulates. wd uses circular subtraction/addition.
_L2_NBM_FIELDS = ("t", "ws", "wd", "wg", "h", "ch", "sr", "dp", "cc")

# v0.6.499 (2026-08-26) — NATIVE NBM L2 for ALL NBM-scope fields.
# Full delta-transfer retirement.
#
# Additive-bias family (t/h/dp): re-anchors the station consensus +
#   Kalman gain + decay curve against NBM raw at h=0 (mirror of the
#   HRRR L2 math in corrected_hourly.py). dp derived Magnus(t, h).
# Wind family (ws/wg/wd): mirror of wind_blend.py's linear time-decay
#   blend of the current observed value into [0, BLEND_HOURS) of the
#   forecast, applied to NBM raw arrays. wd uses circular unit-vector
#   blend with the same WIND_DIR_MIN_SPEED calm-floor guard.
# Cloud family (cc/ch): mirror of cloud_obs_blend.py's hourly[0]-only
#   K*(obs_mean - raw) adjustment, reusing the K + obs means computed
#   for HRRR (stored in weather_data.hourly.cloud_l2_meta).
# Identity (sr): HRRR has no L2 for sr — no station network for solar,
#   nothing to mirror.
#
# All native math shares the SAME station observations / Kalman gain /
# decay curves the HRRR side uses. The only substitution is which raw
# forecast the correction anchors against. That is exactly the fix the
# 2026-08-26 nbm_l2_delta_audit prescribed: the station-network bias
# IS model-independent, but the anchor (raw at h=0) is not, and the
# delta transfer conflated the two.
_L2_NBM_NATIVE = frozenset({"t", "h", "dp", "ws", "wg", "wd", "cc", "ch"})


def _build_nbm_raw_array(times, nbm_by_valid_utc, field, n_leads):
    """Extract per-lead NBM raw values for one field by walking `times`
    (local ET) and looking up each hour's UTC key in the NBM extract.
    Returns a list of length n_leads with None for gaps. v0.6.498."""
    out = []
    for j in range(n_leads):
        if j >= len(times) or not times[j]:
            out.append(None); continue
        try:
            _naive = datetime.fromisoformat(times[j][:16])
            _utc = TZ.localize(_naive).astimezone(_dt_timezone.utc)
            _key = _utc.strftime("%Y-%m-%dT%H:00:00Z")
            _fields = nbm_by_valid_utc.get(_key) or {}
            _v = _fields.get(field)
            out.append(float(_v) if _v is not None else None)
        except (ValueError, TypeError):
            out.append(None)
    return out
_L2_NBM_IDENTITY = frozenset({"sr"})
# Legacy alias for one grep cycle; retire in a follow-up.
_L2_NBM_DELTA_SKIP = _L2_NBM_IDENTITY

# Phase 3 (2026-08-19) — L3_NBM coverage. Per-lead signed bias applied to
# {field}_l2_nbm: `l3_nbm = l2_nbm - bias_table[field][lead_h]`. Table
# comes from analysis/l3_nbm_fit.py fitting the pair log's error_l2_nbm
# residual. wd excluded (would need per-layer sin/cos plumbing, matches
# HRRR-side L3_FIELDS not carrying wd). Shadow-only until Phase 4
# selector arms user-visible NBM outputs.
from .l6_nbm import (
    ENABLED as _L6_NBM_ENABLED,
    L6_NBM_FIELDS as _L6_NBM_FIELDS,
    l6_nbm_correction as _l6_nbm_correction,
    _sb_active_forecast as _l6_nbm_sb_active_forecast,
)
from .l5_nbm import (
    l5_nbm_correction as _l5_nbm_correction,
)
from .l4_nbm import (
    L4_NBM_FIELDS as _L4_NBM_FIELDS,
    l4_nbm_correction as _l4_nbm_correction,
)
from .l3_nbm import (
    L3_NBM_FIELDS as _L3_NBM_FIELDS,
    L3_NBM_WD as _L3_NBM_WD,
    l3_nbm_bias as _l3_nbm_bias,
    l3_nbm_wd_components as _l3_nbm_wd_components,
)
from . import gate_firing_log as _gate_firing_log
from .skip_table_nbm import should_skip as _should_skip_nbm
# v0.7.8 (2026-09-28) — regime classifier, imported here so shadow-stamps
# and selector picks use the SAME regime forecast_error_log will later
# record on the pair-log row. Previously the field loop used
# state_stamp's per-lead regime (built from RAW hourly[] arrays without
# cloud_cover), while forecast_error_log rebuilds regime from the
# snapshot's per-hour dict WITH cloud_cover. The mismatch stamped
# v0.7.6 shadow blends onto pair-log rows whose recorded regime was
# different — 78/93 rows in the first 12h landed on nor_easter cells
# not in curated JSON. Fix: classify inside the field loop from the
# same entry keys forecast_error_log reads, mirroring its call.
from .regime_classifier import classify_synoptic_regime as _classify_synoptic_regime
# Phase 4 (2026-08-19) — L1 selector. Picks HRRR or NBM cascade output
# per (field, lead-band). When "nbm", replace the user-visible {field}
# with {field}_l3_nbm. Table refit nightly by analysis/l1_selector_fit.py.
from .l1_selector import (
    pick_source as _selector_pick_source,
    pick_source_with_mechanism as _selector_pick_source_with_mech,
    learned_predict as _learned_predict,
    blender_omega as _blender_omega,
    BLENDER_APPLIED_FIELDS as _BLENDER_APPLIED_FIELDS,
)
# v0.7.6 (2026-09-26) — L1 static blender, universal ω per field on curated
# (regime, band) cells for h and dp. Blends at the L1 seat (raw HRRR L1 vs
# raw NBM L1), bypassing the cascade. v0.7.20 (2026-10-02) flipped the first
# cell to live apply (h/nw_flow/24-47); the rest stay shadow telemetry. Gate
# is is_applied(), not ENABLED — see l1_static_blend.py docstring.
from . import l1_static_blend as _l1_static_blend
from . import terminal_static_blend as _terminal_static_blend
# Phase 4b (2026-08-19) — wdp NBM sibling. Applies HRRR-side wdp's
# predicted-transition persistence gate to the NBM cascade too, so
# cells the selector routes to NBM don't silently lose wdp's coverage.
# Shares the same curated table (wd_persistence_gate_curated.json).
from . import wd_persistence_gate as _wdp


def _nws_value_at(nws_gridpoints, nws_key, target_utc, convert):
    """Extract an NWS gridpoint value at target_utc (tz-aware UTC), applying
    the unit conversion. Returns None if the property is missing or the
    target time falls outside any validTime interval."""
    if not nws_gridpoints:
        return None
    prop = nws_gridpoints.get(nws_key)
    if not prop:
        return None
    raw = _extract_nws_value(prop, target_utc)
    if raw is None:
        return None
    try:
        return convert(float(raw))
    except (TypeError, ValueError):
        return None


_LEARNED_BANDS = (("0-5", 0, 6), ("6-11", 6, 12), ("12-23", 12, 24), ("24-47", 24, 48))


def _band_for_lead(lead_h):
    """Local band mapper — mirrors l1_selector._band_for. Kept here so
    forecast_snapshot doesn't depend on a private symbol."""
    for name, lo, hi in _LEARNED_BANDS:
        if lo <= lead_h < hi:
            return name
    return None


def _safe_float(v):
    try:
        return float(v) if v is not None else None
    except (TypeError, ValueError):
        return None


def _build_learned_features(field, i, ims_i, valid_hour_local, derived, cross_run_spread, times, entry):
    """Assemble the 12-feature dict the learned per-obs classifier consumes.

    Feature-name order MUST match FEATURE_NAMES in
    analysis/l1_selector_per_obs_classifier_stage1_v2.py:
      ims, xr_spread, lead_h, sin_hod, cos_hod, cc_inter_sigma,
      pressure_trend, wd_sin, wd_cos, ws_fc, cloud_low_fc, solar_wm2_fc.

    Any None value causes l1_selector._learned_override to fall through
    (fail-safe). Emits None-values freely — the classifier can't fire on
    a partial feature set anyway.

    v0.7.44: wd/ws/cl/sr come from the snapshot entry, the source the
    fitters' state_fc uses, not the final hourly arrays (post-wdp/router/Lsr).
    For sr — last in the selector loop — entry wd/ws already hold their
    post-swap values, matching state_fc exactly; entry sr is still sr L2,
    which the v5 fitter now trains on (sr row's forecast_l2).
    """
    wd_i = _safe_float(entry.get("wd"))
    ws_i = _safe_float(entry.get("ws"))
    cloud_low_i = _safe_float(entry.get("cl"))
    solar_i = _safe_float(entry.get("sr"))

    # xr_spread is per (field, valid_time). Match cross_run_spread's keying.
    xr = None
    if cross_run_spread and i < len(times):
        vt_key = times[i]
        if vt_key:
            # cross_run_spread keys are minute-precision "YYYY-MM-DDTHH:MM"; times[i]
            # may include seconds. Strip past minute.
            vt_norm = vt_key[:16] if len(vt_key) >= 16 else vt_key
            entry = ((cross_run_spread.get(field) or {}).get(vt_norm)) or {}
            xr = _safe_float(entry.get("spread"))

    p_trend = _safe_float((derived or {}).get("pressure_trend_hpa_3h"))
    cc_sigma = _safe_float((derived or {}).get("cloud_inter_source_sigma"))

    if valid_hour_local is None:
        sin_hod = cos_hod = None
    else:
        h_ang = 2 * math.pi * (valid_hour_local % 24) / 24.0
        sin_hod = math.sin(h_ang)
        cos_hod = math.cos(h_ang)

    if wd_i is None:
        wd_sin = wd_cos = None
    else:
        wd_rad = math.radians(wd_i)
        wd_sin = math.sin(wd_rad)
        wd_cos = math.cos(wd_rad)

    return {
        "ims": ims_i,
        "xr_spread": xr,
        "lead_h": float(i),
        "sin_hod": sin_hod,
        "cos_hod": cos_hod,
        "cc_inter_sigma": cc_sigma,
        "pressure_trend": p_trend,
        "wd_sin": wd_sin,
        "wd_cos": wd_cos,
        "ws_fc": ws_i,
        "cloud_low_fc": cloud_low_i,
        "solar_wm2_fc": solar_i,
    }


def append_forecast_snapshot(hourly, derived=None, nws_gridpoints=None, nbm_extract=None, current=None, hyperlocal=None, cross_run_spread=None, ecmwf_hourly=None, ens_pp=None, gem_t=None):
    """Append a snapshot of the corrected 48h forecast for later validation.
    Prunes snapshots older than RETENTION_DAYS on each write. No-op if the
    hourly data has no usable hours.

    Optional `derived` argument (added v0.6.29) — when provided, snapshot-level
    state fields like pressure_trend_hpa_3h are stamped as metadata on each
    snapshot for downstream conditional-state analysis (same value applies to
    all hours in this snapshot).
    """
    now_local = datetime.now(TZ)
    run_stamp = now_local.replace(second=0, microsecond=0).strftime("%Y-%m-%dT%H:%M")
    cutoff = (now_local - timedelta(days=RETENTION_DAYS)).strftime("%Y-%m-%dT%H:%M")

    # Phase 1 — build a valid-UTC → NBM-lead-values map so we can look up
    # NBM's forecast for each of our snapshot hours without a per-hour scan.
    nbm_by_valid_utc = {}
    if nbm_extract and isinstance(nbm_extract, dict):
        leads = nbm_extract.get("leads") or {}
        valid_map = nbm_extract.get("lead_valid_utc") or {}
        for lead_str, fields in leads.items():
            v = valid_map.get(lead_str)
            if v and fields:
                nbm_by_valid_utc[v] = fields

    # Phase 4b (2026-08-19) — wdp NBM sibling state. Read once here so
    # the per-hour loop can gate wd_l3_nbm on the same predicted-transition
    # signal HRRR-side wdp uses. Persistence source = current observed wd
    # (post-wind_blend consensus, matching HRRR-side wdp's source).
    _wdp_state_curr = ((derived or {}).get("state") or {}).get("regime_synoptic") or "unknown"
    # Phase 8 (2026-08-21) — chp_nbm sibling state. Same regime + persistence
    # value HRRR-side chp reads (hourly[0].cloud_cover_high Kalman-blended),
    # applied to the NBM cascade's ch_l4_nbm on cells where the chp gate table
    # says SHIP/MARGIN and the diurnal-skip regime × valid-hour doesn't suppress.
    # Reuses ch_persistence_gate primitives so the NBM sibling can't drift from
    # the HRRR-side gate rule. Overwrites ch_l4_nbm in place on fire (matches
    # wdp_nbm precedent — deepest NBM layer for ch is L4).
    # _chp_persistence_source(weather_data) expects a dict shaped
    # {"hourly": ...}; append_forecast_snapshot only receives `hourly`
    # directly, so synthesize the minimal shape.
    _chp_nbm_persist_val, _ = _chp_persistence_source({"hourly": hourly})
    _chp_nbm_table = _chp_load_table()
    _chp_nbm_cells = _chp_nbm_table.get("cells", {}) if _chp_nbm_table else {}
    _wdp_state_fc_by_lead = (derived or {}).get("regime_runtime_by_lead") or []
    # v0.7.43 — the selector/blender lookups below use the same array when
    # present (state_stamp.runtime_regime_by_lead, computed before wdp).
    _runtime_regime_by_lead = (derived or {}).get("regime_runtime_by_lead") or []

    # v0.7.50 — NBM skip-table lookups key on the per-lead runtime regime,
    # the label the skip audits bucket on (pair-log state_fc.regime_runtime).
    # Was _wdp_state_curr (current-obs regime, one label for all 48 leads):
    # at 12-47h the cells fired on hours the audits never scored them on.
    def _skip_regime(i):
        if i < len(_runtime_regime_by_lead) and _runtime_regime_by_lead[i]:
            return _runtime_regime_by_lead[i]
        return _wdp_state_curr
    _wdp_persist_val = ((current or {}).get("wind_direction"))
    try:
        _wdp_persist_val = float(_wdp_persist_val) if _wdp_persist_val is not None else None
    except (TypeError, ValueError):
        _wdp_persist_val = None

    times = hourly.get("times", [])

    # v0.6.498 — NATIVE NBM L2 arrays for t/h/dp. Precompute here so the
    # per-lead loop below is a pure lookup. Anchors the station-consensus
    # bias against NBM raw at h=0 (instead of HRRR raw at h=0), then
    # applies the same Kalman gain + decay curve HRRR L2 uses. dp is
    # Magnus-derived from the two native corrected arrays.
    _nbm_l2_native_arrays = {"t": None, "h": None, "dp": None}
    try:
        if nbm_by_valid_utc:
            # Find NBM raw values for lead 0 (first hourly timestamp).
            _first_t = times[0] if times else None
            _lead0_key = None
            if _first_t:
                try:
                    _naive = datetime.fromisoformat(_first_t[:16])
                    _lead0_utc = TZ.localize(_naive).astimezone(_dt_timezone.utc)
                    _lead0_key = _lead0_utc.strftime("%Y-%m-%dT%H:00:00Z")
                except (ValueError, TypeError):
                    pass
            _nbm_lead0 = nbm_by_valid_utc.get(_lead0_key or "", {}) or {}
            _raw_nbm_t_0 = _nbm_lead0.get("t")
            _raw_nbm_h_0 = _nbm_lead0.get("h")
            _raw_hrrr_t_arr = hourly.get("temperature", [])
            _raw_hrrr_h_arr = hourly.get("humidity", [])
            _raw_hrrr_t_0 = _raw_hrrr_t_arr[0] if _raw_hrrr_t_arr else None
            _raw_hrrr_h_0 = _raw_hrrr_h_arr[0] if _raw_hrrr_h_arr else None
            _hyp = hyperlocal or {}
            _weighted_bias = _hyp.get("weighted_bias", 0) or 0
            _bias_humid = _hyp.get("bias_humidity", 0) or 0
            _K = _hyp.get("kalman_gain", 1.0)
            if _K is None:
                _K = 1.0
            from .corrected_hourly import _decay_factors, _soft_ramp_factors, _load_l2_taus
            _taus, _ = _load_l2_taus()
            _n_leads = min(SNAPSHOT_HOURS, max(len(_raw_hrrr_t_arr), len(_raw_hrrr_h_arr), 0))
            _t_decay = _decay_factors(_taus.get("t"), _n_leads)
            _h_decay = _soft_ramp_factors(_n_leads)
            # NBM biases: station consensus minus NBM raw at h=0. Equivalent
            # to HRRR bias shifted by (raw_hrrr[0] - raw_nbm[0]).
            _nbm_t_arr = None
            _nbm_h_arr = None
            if (_raw_hrrr_t_0 is not None and _raw_nbm_t_0 is not None):
                _bias_nbm_t = _weighted_bias + (float(_raw_hrrr_t_0) - float(_raw_nbm_t_0))
                # Build lead-0..N-1 NBM raw temperature array from the extract
                # by walking each lead's target UTC and looking up.
                _nbm_t_arr = _build_nbm_raw_array(times, nbm_by_valid_utc, "t", _n_leads)
                _nbm_l2_native_arrays["t"] = [
                    (round(_nbm_t_arr[j] + _K * _bias_nbm_t * _t_decay[j], 1)
                     if (_nbm_t_arr[j] is not None and j < len(_t_decay)) else None)
                    for j in range(_n_leads)
                ]
            if (_raw_hrrr_h_0 is not None and _raw_nbm_h_0 is not None):
                _bias_nbm_h = _bias_humid + (float(_raw_hrrr_h_0) - float(_raw_nbm_h_0))
                _nbm_h_arr = _build_nbm_raw_array(times, nbm_by_valid_utc, "h", _n_leads)
                _nbm_l2_native_arrays["h"] = [
                    (round(_nbm_h_arr[j] + _K * _bias_nbm_h * _h_decay[j], 1)
                     if (_nbm_h_arr[j] is not None and j < len(_h_decay)) else None)
                    for j in range(_n_leads)
                ]
            # dp derived from native t + h via Magnus
            if _nbm_l2_native_arrays["t"] is not None and _nbm_l2_native_arrays["h"] is not None:
                _dp_arr = []
                for j in range(_n_leads):
                    tv = _nbm_l2_native_arrays["t"][j]
                    hv = _nbm_l2_native_arrays["h"][j]
                    dp = magnus_dew_point_f(tv, hv) if (tv is not None and hv is not None) else None
                    _dp_arr.append(dp)
                _nbm_l2_native_arrays["dp"] = _dp_arr

            # v0.6.499 — NATIVE NBM L2 for wind family (ws/wg/wd). Mirrors
            # wind_blend.py's linear time-decay blend of the current observed
            # value into the next BLEND_HOURS of forecast, applied to NBM raw
            # arrays instead of HRRR raw arrays. Same observed value, same
            # weight curve; leads >= BLEND_HOURS pass raw_nbm through.
            from .wind_blend import BLEND_HOURS as _WIND_BLEND_HOURS, WIND_DIR_MIN_SPEED as _WIND_DIR_MIN_SPEED
            _cur = current or {}
            _obs_ws = _cur.get("wind_speed")
            _obs_wg = _cur.get("wind_gusts")
            _obs_wd = _cur.get("wind_direction")
            _nbm_ws_arr = _build_nbm_raw_array(times, nbm_by_valid_utc, "ws", _n_leads) if _obs_ws is not None else None
            _nbm_wg_arr = _build_nbm_raw_array(times, nbm_by_valid_utc, "wg", _n_leads) if _obs_wg is not None else None
            _nbm_wd_arr = _build_nbm_raw_array(times, nbm_by_valid_utc, "wd", _n_leads) if _obs_wd is not None else None
            def _wind_blend(obs, raw_arr):
                if obs is None or raw_arr is None:
                    return None
                out = []
                for j in range(_n_leads):
                    if j >= len(raw_arr) or raw_arr[j] is None:
                        out.append(None); continue
                    if j < _WIND_BLEND_HOURS:
                        w = max(0.0, 1.0 - j / _WIND_BLEND_HOURS)
                        out.append(round(obs * w + raw_arr[j] * (1 - w), 1))
                    else:
                        out.append(round(raw_arr[j], 1))
                return out
            _nbm_l2_native_arrays["ws"] = _wind_blend(_obs_ws, _nbm_ws_arr)
            _nbm_l2_native_arrays["wg"] = _wind_blend(_obs_wg, _nbm_wg_arr)
            # wd uses circular unit-vector blend with calm-floor guard.
            if _obs_wd is not None and _nbm_wd_arr is not None:
                import math as _math_wd
                _wd_out = []
                _obs_wd_f = float(_obs_wd)
                _obs_ws_f = float(_obs_ws) if _obs_ws is not None else 0.0
                for j in range(_n_leads):
                    if j >= len(_nbm_wd_arr) or _nbm_wd_arr[j] is None:
                        _wd_out.append(None); continue
                    if j >= _WIND_BLEND_HOURS:
                        _wd_out.append(round(float(_nbm_wd_arr[j])))
                        continue
                    _fc_ws_j = (_nbm_ws_arr[j] if _nbm_ws_arr and j < len(_nbm_ws_arr) and _nbm_ws_arr[j] is not None
                                else _obs_ws_f)
                    if max(_obs_ws_f, _fc_ws_j or 0.0) < _WIND_DIR_MIN_SPEED:
                        _wd_out.append(round(float(_nbm_wd_arr[j])))
                        continue
                    _w = max(0.0, 1.0 - j / _WIND_BLEND_HOURS)
                    _or = _math_wd.radians(_obs_wd_f)
                    _fr = _math_wd.radians(float(_nbm_wd_arr[j]))
                    _s = _w * _math_wd.sin(_or) + (1 - _w) * _math_wd.sin(_fr)
                    _c = _w * _math_wd.cos(_or) + (1 - _w) * _math_wd.cos(_fr)
                    if abs(_s) < 1e-9 and abs(_c) < 1e-9:
                        _wd_out.append(round(float(_nbm_wd_arr[j])))
                    else:
                        _wd_out.append(round((_math_wd.degrees(_math_wd.atan2(_s, _c)) + 360.0) % 360.0))
                _nbm_l2_native_arrays["wd"] = _wd_out

            # v0.6.499 — NATIVE NBM L2 for cloud family (cc/ch). Mirrors
            # cloud_obs_blend.py: at hourly[0] only, apply K * (obs_mean - raw).
            # Reuses the Kalman gain + obs means computed for HRRR (stored in
            # cloud_l2_meta by cloud_obs_blend). Leads >= 1 pass raw_nbm through
            # (HRRR L2 cloud also only touches hourly[0]).
            _cloud_meta = hourly.get("cloud_l2_meta", {}) or {}
            _cloud_K = _cloud_meta.get("kalman_gain")
            _cloud_applied = _cloud_meta.get("fields_applied", []) or []
            _obs_mean_by_field = {"cc": None, "ch": None}
            for _entry in _cloud_applied:
                _field_key = _entry.get("field", "")
                if _field_key == "cloud_cover":
                    _obs_mean_by_field["cc"] = _entry.get("obs_mean")
                elif _field_key == "cloud_cover_high":
                    _obs_mean_by_field["ch"] = _entry.get("obs_mean")
            for _cf in ("cc", "ch"):
                _obs_mean = _obs_mean_by_field.get(_cf)
                _nbm_cf_arr = _build_nbm_raw_array(times, nbm_by_valid_utc, _cf, _n_leads)
                if _obs_mean is not None and _cloud_K is not None and _nbm_cf_arr is not None:
                    _arr = [None] * _n_leads
                    _r0 = _nbm_cf_arr[0] if _nbm_cf_arr else None
                    if _r0 is not None:
                        _new0 = _r0 + _cloud_K * (_obs_mean - _r0)
                        _new0 = max(0, min(100, round(_new0)))
                        _arr[0] = _new0
                    for j in range(1, _n_leads):
                        _arr[j] = _nbm_cf_arr[j]
                    _nbm_l2_native_arrays[_cf] = _arr
                elif _nbm_cf_arr is not None:
                    # No obs → identity passthrough
                    _nbm_l2_native_arrays[_cf] = list(_nbm_cf_arr)
    except Exception as _e:
        logging.warning(f"  ⚠  Native NBM L2 precompute failed: {_e}")
        _nbm_l2_native_arrays = {"t": None, "h": None, "dp": None,
                                  "ws": None, "wg": None, "wd": None,
                                  "cc": None, "ch": None}

    # Per-layer forecast arrays. The Fitter (decay_fit) computes per-layer MAE
    # by comparing each layer's forecast against the same observation, so we
    # snapshot all 4 layers' values per hour. Mapping:
    #   L1 (raw)        = raw_* or the unprocessed model array
    #   L2 (mesonet)    = *_post_l2 (added by decay_apply.py)
    #   L3 (post-decay) = *_post_l3 (added by decay_apply.py)
    #   L4 (final)      = the live corrected_* / _post_diurnal array
    # Fields with no L2 (wind/POP/cloud) have L1 == L2.
    layers = {
        # Temperature: cove L6 sits AFTER L4 in the stack. When ENABLED, the
        # pre-cove L4 array is preserved as corrected_temperature_post_l4 by
        # stamp_cove_correction so we can isolate L6's contribution; when
        # disabled, the post_l4 key is absent and l4 falls back to the live
        # corrected_temperature (cove is a no-op in that path).
        # v0.6.432: l1r (L1-router) layer holds the router's user-visible output.
        # At leads <6h it equals l6 (router falls through to cascade); at ≥6h
        # for routed hours it holds the NWS-gridpoint value. The upstream l6
        # slot reads from *_pre_router when the router preserved it, so l6
        # remains the cascade's honest output and error_l6 stays scoring the
        # cascade even after v0.6.432 flipped.
        "t":  {"l1": hourly.get("temperature", []),
               "l2": hourly.get("corrected_temperature_post_l2", []),
               "l3": hourly.get("corrected_temperature_post_l3", []),
               "l4": hourly.get("corrected_temperature_post_l4",
                                hourly.get("corrected_temperature_pre_router",
                                           hourly.get("corrected_temperature", []))),
               "l6": hourly.get("corrected_temperature_pre_router",
                                hourly.get("corrected_temperature", [])),
               "l1r": hourly.get("corrected_temperature", [])},
        "h":  {"l1": hourly.get("humidity", []),
               "l2": hourly.get("corrected_humidity_post_l2", []),
               "l3": hourly.get("corrected_humidity_post_l3", []),
               "l4": hourly.get("corrected_humidity", [])},
        # v0.6.432: l1r holds post-router live wind_speed; l4 falls back to
        # wind_speed_pre_router where the router captured it so error_l4
        # continues to score the cascade honestly.
        "ws": {"l1": hourly.get("raw_wind_speed", hourly.get("wind_speed", [])),
               "l2": hourly.get("wind_speed_post_l2", []),
               "l3": hourly.get("wind_speed_post_l3", []),
               "l4": hourly.get("wind_speed_pre_router",
                                hourly.get("wind_speed", [])),
               "l1r": hourly.get("wind_speed", [])},
        "wg": {"l1": hourly.get("raw_wind_gusts", hourly.get("wind_gusts", [])),
               "l2": hourly.get("wind_gusts_post_l2", []),
               "l3": hourly.get("wind_gusts_post_l3", []),
               "l4": hourly.get("wind_gusts", [])},
        "pp": {"l1": hourly.get("raw_precipitation_probability",
                                 hourly.get("precipitation_probability", [])),
               "l2": hourly.get("precipitation_probability_post_l2", []),
               "l3": hourly.get("precipitation_probability_post_l3", []),
               "l4": hourly.get("precipitation_probability", [])},
        "pr": {"l1": hourly.get("raw_pressure_in", []),
               "l2": hourly.get("corrected_pressure_in_post_l2", []),
               "l3": hourly.get("corrected_pressure_in_post_l3", []),
               "l4": hourly.get("corrected_pressure_in", [])},
        # Clouds: Lc (cloud saturation-unbiasing) sits AFTER L4 for
        # cc / cl / cm / ch. When ENABLED, pre-Lc array is preserved as
        # <field>_post_l4 by stamp_cloud_saturation_correction so we can
        # isolate Lc's contribution; when disabled, post_l4 is absent and
        # l4 falls back to the live array (Lc is a no-op in that path).
        # Lc rides the l6 slot (Lt was L6-temperature-only, retired 07-13).
        "cc": {"l1": hourly.get("raw_cloud_cover", hourly.get("cloud_cover", [])),
               "l2": hourly.get("cloud_cover_post_l2", []),
               "l3": hourly.get("cloud_cover_post_l3", []),
               "l4": hourly.get("cloud_cover_post_l4",
                                hourly.get("cloud_cover", [])),
               "l6": hourly.get("cloud_cover", [])},
        # Solar: L5 (regime correction) sits AFTER L4 in the stack — same
        # shape as cove L6 for temperature. When ENABLED, pre-L5 array is
        # preserved as direct_radiation_post_l4 so l4 stays L4-only; the
        # post-L5 array (live direct_radiation) is captured as l5. When
        # disabled, post_l4 is absent and l4 falls back to direct_radiation
        # (L5 is a no-op in that path).
        "sr": {"l1": hourly.get("raw_direct_radiation", hourly.get("direct_radiation", [])),
               "l2": hourly.get("direct_radiation_post_l2", []),
               "l3": hourly.get("direct_radiation_post_l3", []),
               "l4": hourly.get("direct_radiation_post_l4",
                                hourly.get("direct_radiation", [])),
               "l5": hourly.get("direct_radiation", [])},
        "pa": {"l1": hourly.get("raw_precipitation", hourly.get("precipitation", [])),
               "l2": hourly.get("precipitation_post_l2", []),
               "l3": hourly.get("precipitation_post_l3", []),
               "l4": hourly.get("precipitation", [])},
        # v0.6.361 pattern (same as ch): l6 attributes Lc alone, "clp"
        # attributes cl_persistence_gate (v0.6.379 successor to the retired
        # cl_persistence_short_lead). Slot populates whenever the gate flips
        # ENABLED; today it mirrors the post-Lc array.
        "cl": {"l1": hourly.get("raw_cloud_cover_low", hourly.get("cloud_cover_low", [])),
               "l2": hourly.get("cloud_cover_low_post_l2", []),
               "l3": hourly.get("cloud_cover_low_post_l3", []),
               "l4": hourly.get("cloud_cover_low_post_l4",
                                hourly.get("cloud_cover_low", [])),
               "l6": hourly.get("cloud_cover_low_post_lc",
                                hourly.get("cloud_cover_low", [])),
               # v0.6.382p: prefer shadow key so ENABLED=False shadow
               # values reach the pair log (falls back to live array when
               # gate is ENABLED — shadow == live in that case).
               "clp": hourly.get("cloud_cover_low_shadow_clp",
                                 hourly.get("cloud_cover_low", []))},
        "cm": {"l1": hourly.get("raw_cloud_cover_mid", hourly.get("cloud_cover_mid", [])),
               "l2": hourly.get("cloud_cover_mid_post_l2", []),
               "l3": hourly.get("cloud_cover_mid_post_l3", []),
               "l4": hourly.get("cloud_cover_mid_post_l4",
                                hourly.get("cloud_cover_mid", [])),
               "l6": hourly.get("cloud_cover_mid", [])},
        # v0.6.361: l6 for ch now attributes Lc's contribution alone —
        # points at post_lc (pre-persistence-gate) when the persistence gate
        # preserved it, else falls back to the live array (same as before,
        # since with persistence disabled the live array IS post-Lc). The
        # "chp" slot captures post-persistence-gate (the true final applied)
        # so ch_persistence_gate's impact can be plotted separately from Lc.
        "ch": {"l1": hourly.get("raw_cloud_cover_high", hourly.get("cloud_cover_high", [])),
               "l2": hourly.get("cloud_cover_high_post_l2", []),
               "l3": hourly.get("cloud_cover_high_post_l3", []),
               "l4": hourly.get("cloud_cover_high_post_l4",
                                hourly.get("cloud_cover_high", [])),
               "l6": hourly.get("cloud_cover_high_post_lc",
                                hourly.get("cloud_cover_high", [])),
               # v0.6.382p: prefer shadow key (matches clp/wdp pattern —
               # no behavior change today since chp is ENABLED=True and
               # shadow == live).
               "chp": hourly.get("cloud_cover_high_shadow_chp",
                                 hourly.get("cloud_cover_high", []))},
        # Wind direction is circular — needs special sin/cos math in Fitter
        # and Apply. v0.6.368 added wd to L2 (wind_blend circular unit-vector
        # blend). v0.6.382 added wdp (wd_persistence_gate) — post-L2 specialist
        # that overwrites wind_direction on gate-fired cells. l3 = l4 = l2 =
        # wind_direction_pre_wd_gate (L2 blend result). wdp slot holds the
        # post-wdp array. wind_direction_pre_wd_gate is stashed by
        # wd_persistence_gate.py PRE_GATE_KEY BEFORE the gate overwrites
        # hourly.wind_direction; falls back to hourly.wind_direction when the
        # gate is disabled or fired on zero cells (identity fallback).
        # v0.6.432: wdp reads from wind_direction_pre_router when set (so
        # wdp's contribution is scored against the pre-router array, not the
        # router-overridden live one). l1r holds the post-router live value.
        "wd": {"l1": hourly.get("raw_wind_direction", hourly.get("wind_direction", [])),
               "l2": hourly.get("wind_direction_pre_wd_gate", hourly.get("wind_direction", [])),
               "l3": hourly.get("wind_direction_pre_wd_gate", hourly.get("wind_direction", [])),
               "l4": hourly.get("wind_direction_pre_wd_gate", hourly.get("wind_direction", [])),
               "wdp": hourly.get("wind_direction_shadow_wdp",
                                 hourly.get("wind_direction_pre_router",
                                            hourly.get("wind_direction", []))),
               "l1r": hourly.get("wind_direction", [])},
    }
    # Dew point is derived from t + h via Magnus at each layer (no separate model array).
    # Backward-compat top-level keys (t / h / ws / wg / pp / pr / cc) kept = L4 final.

    def _round_for(field, val):
        if val is None:
            return None
        if field == "pr":  return round(val, 3)
        if field == "pa":  return round(val, 3)
        if field in ("pp", "cc", "cl", "cm", "ch"):
            return round(max(0.0, min(100.0, val)))
        if field == "sr":
            return round(max(0.0, val))
        if field == "wd": return round(val)
        return round(val, 1)

    def _derive_applied_layer(field_layers, i, eps=1e-6):
        """Deepest layer whose value at index i differs from the previously
        captured layer's value by > eps. Every correction gate today is
        deterministic at forecast time (L2/L3/L4 by field membership; L5 by
        sun-up threshold; L6 by regime + sea-breeze; marine-layer by wd+hour;
        future skip table by state_fc regime). All those decisions land in
        the per-layer arrays as either "changed the value" (fired) or
        "identical to prior layer" (skipped). So this equality-based walk
        recovers the actual applied layer per (field, lead) — the value
        users see is arr_applied[i]. Falls back to "l1" if nothing above l1
        has a distinct value.
        """
        applied = None
        prev_val = None
        # v0.6.361: iteration order = pipeline order. Specialists that run
        # after Lc/L5 (chp, clp) walked last so applied_layer stamps them
        # when their contribution differs from the prior layer.
        # v0.6.390j: skip specialist keys when the corresponding module is
        # ENABLED=False. Shadow arrays are still written unconditionally
        # (v0.6.382p flip-gate visibility fix), so without this guard a
        # dormant specialist gets stamped as the applied layer and poisons
        # every downstream metric that reads applied_layer (Fitter's
        # per_layer_mae_by_lead[.].production and mae_over_time[.].prod_real).
        # v0.6.432: l1r appended at the end so router attribution wins over
        # l4/l6/wdp on hours where the router fired (value differs from
        # cascade output). At leads <6h, l1r == prior layer so walk falls
        # back to cascade attribution.
        for lk in ("l1", "l2", "l3", "l4", "l5", "l6", "chp", "clp", "wdp", "l1r"):
            if lk == "clp" and not cl_persistence_gate.ENABLED: continue
            if lk == "chp" and not ch_persistence_gate.ENABLED: continue
            if lk == "wdp" and not wd_persistence_gate.ENABLED: continue
            arr = field_layers.get(lk) or []
            if i >= len(arr) or arr[i] is None:
                continue
            v = arr[i]
            if applied is None:
                applied = lk
                prev_val = v
            elif abs(v - prev_val) > eps:
                applied = lk
                prev_val = v
        return applied or "l1"

    hours = []
    # F4 (2026-08-21) — per-NBM-layer gate-firing telemetry. Accumulate
    # fires/skips per field across the snapshot's hour loop; emit one
    # record_firing() call per NBM operator after the loop. Mirrors the
    # HRRR-side L3/L4 telemetry from decay_apply.py.
    def _gc_new():
        return {
            lyr: {f: {"fires": 0, "skips": 0}
                  for f in fields}
            for lyr, fields in (
                ("l3_nbm", list(_L3_NBM_FIELDS) + [_L3_NBM_WD]),
                ("l4_nbm", list(_L4_NBM_FIELDS)),
                ("l5_nbm", ["sr"]),
                ("l6_nbm", list(_L6_NBM_FIELDS)),
                ("chp_nbm", ["ch"]),
                ("wdp_nbm", [_L3_NBM_WD]),
            )
        }
    # v0.7.62 — counts per REGIME THE DECISION USED. Skips key on the
    # per-lead runtime regime since v0.7.50, so fires are bucketed by
    # _skip_regime(i); chp_nbm's cell gate still keys on the run-level
    # regime and logs there. Was one run-level bucket for everything, so the
    # applicability map's per-regime firing counts didn't match the decisions.
    _nbm_gate_by_reg = {}
    _nbm_leads_by_reg = {}
    for i, t in enumerate(times[:SNAPSHOT_HOURS]):
        _gc_reg = _skip_regime(i)
        _nbm_gate_counts = _nbm_gate_by_reg.setdefault(_gc_reg, _gc_new())
        _nbm_leads_by_reg[_gc_reg] = _nbm_leads_by_reg.get(_gc_reg, 0) + 1
        if not t:
            continue
        entry = {"v": t}
        # Per-layer values per field
        for field, lyrs in layers.items():
            for lyr_key, arr in lyrs.items():
                if i < len(arr) and arr[i] is not None:
                    entry[f"{field}_{lyr_key}"] = _round_for(field, arr[i])
        # v0.6.269: applied-layer stamp per (field, lead). Recovers the actual
        # user-visible layer for this lead so the pair-log downstream can
        # score a real per-row Production error instead of the approximation
        # that treats one layer as "the applied one" per field. dp is derived
        # (applied stamp inherited from t's applied layer). v0.6.382: wd
        # participates now that wdp writes a distinct value on gate-fired cells.
        for field, lyrs in layers.items():
            applied = _derive_applied_layer(lyrs, i)
            entry[f"{field}_applied"] = applied
        # Backward-compat top-level keys. CRITICAL: these must equal the L2
        # (pre-decay) value, NOT L4. The Fitter reads the top-level key as
        # "the forecast" and calibrates decay corrections from (forecast - obs).
        # If top-level = L4 (post-decay), the calibration would see ~0 error
        # and decay corrections would shrink to zero. Pre-v0.6.25b the snapshot
        # was taken BEFORE decay_apply so the legacy key was naturally L2. We
        # now snapshot AFTER decay_apply to capture all 4 layers — preserving
        # legacy semantics requires explicitly using the _l2 value here.
        for field in ("t","h","ws","wg","pp","pr","cc","sr","pa","cl","cm","ch","wd"):
            l2 = entry.get(f"{field}_l2")
            if l2 is not None:
                entry[field] = l2
        # Dew point per layer (derived from t/h at each layer via Magnus)
        for lyr_key in ("l1","l2","l3","l4"):
            tv = entry.get(f"t_{lyr_key}")
            hv = entry.get(f"h_{lyr_key}")
            if tv is not None and hv is not None:
                dp = magnus_dew_point_f(tv, hv)
                if dp is not None:
                    entry[f"dp_{lyr_key}"] = dp
        # Legacy dp = dp_l2 for the same Fitter-calibration reason as above.
        if entry.get("dp_l2") is not None:
            entry["dp"] = entry["dp_l2"]
        # Applied-layer stamp for dp — same equality walk as above but on the
        # derived dp_lN values we just computed.
        dp_applied = None
        prev = None
        for lk in ("l1","l2","l3","l4"):
            v = entry.get(f"dp_{lk}")
            if v is None:
                continue
            if dp_applied is None:
                dp_applied = lk
                prev = v
            elif abs(v - prev) > 1e-6:
                dp_applied = lk
                prev = v
        if dp_applied:
            entry["dp_applied"] = dp_applied
        # v0.6.309: shadow-log shortwave + diffuse solar radiation from
        # Open-Meteo alongside sr's direct_radiation. Diagnostic only —
        # Tempest station sr sensors measure total shortwave, so pairing
        # them against direct-beam-only forecast_l1 gives a "bias" that's
        # really a definitional gap. Storing sw + diffuse per-hour lets
        # forecast_error_log stamp them on each sr pair for an apples-to-
        # apples model-vs-obs comparison.
        sw_arr = hourly.get("shortwave_radiation", [])
        diff_arr = hourly.get("diffuse_radiation", [])
        if i < len(sw_arr) and sw_arr[i] is not None:
            entry["sr_sw"] = round(float(sw_arr[i]))
        if i < len(diff_arr) and diff_arr[i] is not None:
            entry["sr_diffuse"] = round(float(diff_arr[i]))
        # Parse this hour's local-ET timestamp into tz-aware UTC once —
        # used by both the NWS gridpoint alignment (v0.6.431) and the NBM
        # raw stamp (Phase 1, 2026-08-18).
        try:
            naive = datetime.fromisoformat(t[:16])  # "YYYY-MM-DDTHH:MM"
            target_utc = TZ.localize(naive).astimezone(_dt_timezone.utc)
        except (ValueError, TypeError):
            target_utc = None
        # v0.7.75 — ECMWF IFS raw t/h at this hour (local-time keyed), the
        # third input of the field-level blend. Pair log emits
        # forecast_ecmwf / error_ecmwf.
        _ec = (ecmwf_hourly or {}).get(t[:13]) if isinstance(t, str) else None
        if _ec:
            for _ef in ("t", "h", "ws", "sr", "dp"):
                if _ec.get(_ef) is not None:
                    entry[f"{_ef}_ecmwf"] = _round_for(_ef, float(_ec[_ef]))
        # v0.7.188 SHADOW — ensemble rain probability (share of ECMWF/GEFS members wet), local-hour keyed. Pair log layers
        # ens / ens_e / ens_g (forecast_ens ...); never served, never walked by applied_layer.
        _en = (ens_pp or {}).get(t[:13]) if isinstance(t, str) else None
        if _en:
            for _ek, _col in (("ens", "pp_ens"), ("ens_e", "pp_ens_e"), ("ens_g", "pp_ens_g")):
                if _en.get(_ek) is not None:
                    entry[_col] = round(float(_en[_ek]))
        # v0.7.189 SHADOW — GEM 2 m temperature (F), local-hour keyed. Pair log layer gem (forecast_gem / error_gem for t).
        _gt = (gem_t or {}).get(t[:13]) if isinstance(t, str) else None
        if _gt is not None:
            entry["t_gem"] = _round_for("t", float(_gt))
        # v0.6.431 — NWS gridpoint (NBM-derived) values at this hour.
        if nws_gridpoints:
            if target_utc is not None:
                # temperature: degC → F
                v = _nws_value_at(nws_gridpoints, "temperature", target_utc,
                                  lambda c: c * 9.0 / 5.0 + 32.0)
                if v is not None:
                    entry["t_nws"] = _round_for("t", v)
                # dewpoint: degC → F
                v = _nws_value_at(nws_gridpoints, "dewpoint", target_utc,
                                  lambda c: c * 9.0 / 5.0 + 32.0)
                if v is not None:
                    entry["dp_nws"] = _round_for("dp", v)
                # POP: percent, no conversion
                v = _nws_value_at(nws_gridpoints, "probabilityOfPrecipitation",
                                  target_utc, lambda x: x)
                if v is not None:
                    entry["pp_nws"] = _round_for("pp", v)
                # wind speed: km/h → mph
                v = _nws_value_at(nws_gridpoints, "windSpeed", target_utc,
                                  lambda k: k * 0.621371)
                if v is not None:
                    entry["ws_nws"] = _round_for("ws", v)
                # wind direction: deg, no conversion
                v = _nws_value_at(nws_gridpoints, "windDirection", target_utc,
                                  lambda d: d)
                if v is not None:
                    entry["wd_nws"] = _round_for("wd", v)
                # v0.7.130 — h / wg / cc / pa, recorded for the scorecard only.
                v = _nws_value_at(nws_gridpoints, "relativeHumidity", target_utc,
                                  lambda x: x)
                if v is not None:
                    entry["h_nws"] = _round_for("h", v)
                v = _nws_value_at(nws_gridpoints, "windGust", target_utc,
                                  lambda k: k * 0.621371)
                if v is not None:
                    entry["wg_nws"] = _round_for("wg", v)
                v = _nws_value_at(nws_gridpoints, "skyCover", target_utc,
                                  lambda x: x)
                if v is not None:
                    entry["cc_nws"] = _round_for("cc", v)
                # QPF is a block total: spread it evenly over the block's hours.
                qpf, qpf_h = _extract_nws_interval(
                    nws_gridpoints.get("quantitativePrecipitation"), target_utc)
                if qpf is not None and qpf_h:
                    try:
                        entry["pa_nws"] = _round_for("pa", float(qpf) / 25.4 / qpf_h)
                    except (TypeError, ValueError):
                        pass
        # Phase 1 (2026-08-18) — NBM raw stamp per field for parallel
        # HRRR/NBM cascade. Look up this hour's valid UTC in the extract's
        # lead_valid_utc map; if the ingester covered it, stamp _raw_nbm
        # for every field NBM emits. Fields NBM does not emit (cl/cm/pr)
        # get nothing here — selector always picks HRRR for those.
        # pa/pp/tstm_prob were added to the extractor v0.6.512/517;
        # pa+pp raw_nbm stamps land here (no L2+ cascade yet — feed for
        # future selector eval, first 7d of data lands ~09-04). Depends
        # on target_utc already computed from the nws branch above being
        # tz-aware UTC.
        if nbm_by_valid_utc and target_utc is not None:
            key = target_utc.strftime("%Y-%m-%dT%H:00:00Z")
            fields = nbm_by_valid_utc.get(key)
            if fields:
                for f in _NBM_FIELDS:
                    v = fields.get(f)
                    if v is not None:
                        entry[f"{f}_raw_nbm"] = _round_for(f, v)
                # Phase 2 (2026-08-18) — L2_nbm = raw_nbm + (l2_hrrr − raw_hrrr)
                # per field where the HRRR side already stamped l1 + l2 above.
                # wd uses circular arithmetic (delta in [-180, 180], sum wraps
                # into [0, 360)). Skip when any input is missing.
                import math as _math
                for f in _L2_NBM_FIELDS:
                    raw_nbm = entry.get(f"{f}_raw_nbm")
                    if raw_nbm is None:
                        continue
                    # v0.6.498 — NATIVE L2 for t/h/dp: apply the same
                    # station-consensus bias + Kalman gain + decay curve
                    # used by HRRR L2, but anchored against NBM raw at
                    # h=0 instead of HRRR raw at h=0. Precomputed above
                    # the loop as _nbm_l2_native_arrays.
                    if f in _L2_NBM_NATIVE:
                        native_arr = _nbm_l2_native_arrays.get(f)
                        if native_arr is not None and i < len(native_arr) and native_arr[i] is not None:
                            entry[f"{f}_l2_nbm"] = _round_for(f, native_arr[i])
                        else:
                            entry[f"{f}_l2_nbm"] = _round_for(f, raw_nbm)
                        continue
                    # sr and any other IDENTITY field: no L2 either side.
                    if f in _L2_NBM_IDENTITY:
                        entry[f"{f}_l2_nbm"] = _round_for(f, raw_nbm)
                        continue
                    # Phase 2 pending: ws/wg/wd/cc/ch still use the delta
                    # transfer. To be replaced with native L2 once
                    # wind_blend.py + cloud_obs_blend.py are re-plumbed.
                    raw_hrrr = entry.get(f"{f}_l1")
                    l2_hrrr = entry.get(f"{f}_l2")
                    # If HRRR side has no L2 correction for this field
                    # (fields where L2 didn't fire this hour, etc.), the
                    # L2 delta is 0 by construction — l2_nbm passes
                    # raw_nbm through unchanged. Honest fall-through.
                    if raw_hrrr is None or l2_hrrr is None:
                        entry[f"{f}_l2_nbm"] = _round_for(f, raw_nbm)
                        continue
                    if f == "wd":
                        # Circular: delta = signed angular diff in (-180, 180]
                        d = (l2_hrrr - raw_hrrr + 180.0) % 360.0 - 180.0
                        combined = (raw_nbm + d) % 360.0
                        entry[f"{f}_l2_nbm"] = _round_for(f, combined)
                    else:
                        entry[f"{f}_l2_nbm"] = _round_for(f, raw_nbm + (l2_hrrr - raw_hrrr))
                # Phase 3 (2026-08-19) — L3_NBM. Scalar fields (t/ws/wg/h)
                # subtract a per-lead signed bias. wd uses circular sin/cos
                # correction: subtract per-lead sin/cos residuals then atan2
                # back to degrees. Both branches identity-fall-through when
                # the curated table has no coverage (bias 0.0 / (0.0, 0.0)).
                for f in _L3_NBM_FIELDS:
                    l2_nbm = entry.get(f"{f}_l2_nbm")
                    if l2_nbm is None:
                        continue
                    if _should_skip_nbm(f, "l3_nbm", _skip_regime(i), i):
                        _nbm_gate_counts["l3_nbm"][f]["skips"] += 1
                        continue
                    entry[f"{f}_l3_nbm"] = _round_for(f, l2_nbm - _l3_nbm_bias(f, i))
                    _nbm_gate_counts["l3_nbm"][f]["fires"] += 1
                wd_l2_nbm = entry.get(f"{_L3_NBM_WD}_l2_nbm")
                if wd_l2_nbm is not None:
                    if _should_skip_nbm(_L3_NBM_WD, "l3_nbm", _skip_regime(i), i):
                        _nbm_gate_counts["l3_nbm"][_L3_NBM_WD]["skips"] += 1
                        wd_l2_nbm = None
                if wd_l2_nbm is not None:
                    sin_c, cos_c = _l3_nbm_wd_components(i)
                    wd_rad = _math.radians(float(wd_l2_nbm))
                    s = _math.sin(wd_rad) - sin_c
                    c = _math.cos(wd_rad) - cos_c
                    corrected = _math.degrees(_math.atan2(s, c)) % 360.0
                    entry[f"{_L3_NBM_WD}_l3_nbm"] = _round_for(_L3_NBM_WD, corrected)
                    _nbm_gate_counts["l3_nbm"][_L3_NBM_WD]["fires"] += 1
                    # Phase 4b — wdp NBM sibling. Same gate as HRRR-side wdp
                    # (regime × band + predicted-transition), applied to
                    # wd_l3_nbm instead of hourly.wind_direction. Keeps
                    # both cascades symmetric so the selector picks between
                    # apples-to-apples wdp-corrected wd values.
                    if _wdp_persist_val is not None and i < len(_wdp_state_fc_by_lead):
                        fc_regime_i = _wdp_state_fc_by_lead[i] or "unknown"
                        if (fc_regime_i != _wdp_state_curr
                                and _wdp.should_fire_at(fc_regime_i, i)):
                            if _should_skip_nbm(_L3_NBM_WD, "wdp_nbm", _skip_regime(i), i):
                                _nbm_gate_counts["wdp_nbm"][_L3_NBM_WD]["skips"] += 1
                            else:
                                # F3-B fix: stamp wdp_nbm as a distinct layer key
                                # so pair-log can score its residual independently
                                # (error_wdp_nbm). Selector walk below picks it as
                                # the deepest NBM layer for wd.
                                entry[f"{_L3_NBM_WD}_wdp_nbm"] = _round_for(
                                    _L3_NBM_WD, _wdp_persist_val % 360.0)
                                entry[f"{_L3_NBM_WD}_wdp_nbm_fired"] = True
                                _nbm_gate_counts["wdp_nbm"][_L3_NBM_WD]["fires"] += 1
                # Phase 5 (2026-08-21) — L4_NBM. Diurnal (hour-of-day) residual
                # correction on the NBM cascade. Mirrors HRRR L4 whitelist
                # (cc/ch). `l4_nbm = l3_nbm − correction(field, hod)`. Identity
                # fall-through when the curated bin is null / thin.
                try:
                    _hod = int(t[11:13])
                except (ValueError, TypeError, IndexError):
                    _hod = None
                if _hod is not None and 0 <= _hod < 24:
                    for f in _L4_NBM_FIELDS:
                        l3_nbm = entry.get(f"{f}_l3_nbm")
                        if l3_nbm is None:
                            continue
                        if _should_skip_nbm(f, "l4_nbm", _skip_regime(i), i):
                            _nbm_gate_counts["l4_nbm"][f]["skips"] += 1
                            continue
                        entry[f"{f}_l4_nbm"] = _round_for(
                            f, l3_nbm - _l4_nbm_correction(f, _hod))
                        _nbm_gate_counts["l4_nbm"][f]["fires"] += 1
                # Phase 6 (2026-08-21) — L5_NBM. sr-only regime × hour
                # solar bias. Mirrors HRRR L5. Applied to sr_l3_nbm (sr
                # skips L4_NBM by design — sr not in L4_NBM_FIELDS). The
                # regime used is the current-tick synoptic regime (same as
                # HRRR L5), reused from _wdp_state_curr. Sun-up gated on
                # the NBM raw solar at this lead. Identity fall-through
                # when regime is unknown or the curated cell is unfit.
                if _hod is not None and 0 <= _hod < 24:
                    sr_l3_nbm = entry.get("sr_l3_nbm")
                    sr_raw_nbm_i = entry.get("sr_raw_nbm")
                    _regime_now = _wdp_state_curr if _wdp_state_curr != "unknown" else None
                    if sr_l3_nbm is not None:
                        if _should_skip_nbm("sr", "l5_nbm", _skip_regime(i), i):
                            _nbm_gate_counts["l5_nbm"]["sr"]["skips"] += 1
                        else:
                            delta = _l5_nbm_correction(_regime_now, _hod, sr_raw_nbm_i)
                            entry["sr_l5_nbm"] = _round_for("sr", sr_l3_nbm + delta)
                            _nbm_gate_counts["l5_nbm"]["sr"]["fires"] += 1
                # Phase 7 (2026-08-21) — L6_NBM. t-only cove microclimate
                # correction (regime × wind octant × hour_of_day). Mirrors
                # HRRR's `cove_correction.py`. Shipped ENABLED=False as
                # shape-only scaffold: the branch runs but the correction
                # is 0.0 today, so `t_l6_nbm` is not stamped. Enablement
                # gated on the "does NBM L2 double-count waterfront?"
                # investigation. t skips L4_NBM (t not in L4_NBM_FIELDS)
                # and L5_NBM (sr-only), matching HRRR t.
                if _L6_NBM_ENABLED and _hod is not None and 0 <= _hod < 24:
                    for f in _L6_NBM_FIELDS:
                        l3_nbm = entry.get(f"{f}_l3_nbm")
                        if l3_nbm is None:
                            continue
                        if _should_skip_nbm(f, "l6_nbm", _skip_regime(i), i):
                            _nbm_gate_counts["l6_nbm"][f]["skips"] += 1
                            continue
                        wd_i = entry.get(f"{_L3_NBM_WD}_l3_nbm")
                        sb_i = _l6_nbm_sb_active_forecast(_hod, wd_i)
                        delta = _l6_nbm_correction(wd_i, sb_i, _hod)
                        entry[f"{f}_l6_nbm"] = _round_for(f, l3_nbm + delta)
                        _nbm_gate_counts["l6_nbm"][f]["fires"] += 1
                # Phase 8 (2026-08-21) — chp_nbm sibling. Same gate rule as
                # HRRR-side chp: on cells where the (regime × lead_band) table
                # says SHIP/MARGIN and diurnal skip doesn't suppress, replace
                # ch_l4_nbm with persistence-of-obs. Overwrites l4_nbm in place
                # (matches wdp_nbm precedent). Fired flag stamped for pair-log
                # attribution. Regime is current-tick (same as HRRR chp).
                if (ch_persistence_gate.ENABLED
                        and not CHP_NBM_CH_KILL
                        and _chp_nbm_persist_val is not None
                        and _chp_nbm_cells):
                    ch_l4_nbm = entry.get("ch_l4_nbm")
                    if ch_l4_nbm is not None:
                        band = _chp_lead_band(i)
                        vhour = _chp_valid_hour_local(times, i)
                        if (band is not None
                                and not _chp_diurnal_skip(_wdp_state_curr, vhour)
                                and _chp_cell_fires(_chp_nbm_cells, _wdp_state_curr, band)):
                            if _should_skip_nbm("ch", "chp_nbm", _skip_regime(i), i):
                                _nbm_gate_by_reg.setdefault(_wdp_state_curr, _gc_new())["chp_nbm"]["ch"]["skips"] += 1
                            else:
                                # F3-B fix: stamp chp_nbm as a distinct layer key
                                # (error_chp_nbm in pair-log). Selector walk below
                                # picks it as deepest NBM layer for ch.
                                entry["ch_chp_nbm"] = _round_for(
                                    "ch", max(0.0, min(100.0, _chp_nbm_persist_val)))
                                entry["ch_chp_nbm_fired"] = True
                                _nbm_gate_by_reg.setdefault(_wdp_state_curr, _gc_new())["chp_nbm"]["ch"]["fires"] += 1
        # Phase 4 (2026-08-19; scope expanded v0.6.540 2026-09-02) — L1
        # selector. For each field the selector table covers, ask the
        # selector which source to pick per (field, lead=i). When "nbm",
        # override the user-visible {field} value with the deepest
        # available NBM-side layer. Selector source is stamped as
        # {field}_selector_source for pair-log attribution. HRRR fall-
        # through is safe (equals pre-Phase-4 Prod behavior) because
        # pick_source returns "hrrr" for out-of-scope fields.
        #
        # v0.6.540 scope-mismatch fix: previously this loop iterated
        # `_L3_NBM_FIELDS + wd` (5 fields), so selector picks for the
        # other 4 fields in the selector table (t, dp, ws, sr) were
        # silently dropped — the table said route-to-NBM, the runtime
        # kept shipping HRRR. Loop now iterates over every field the
        # selector table advertises; NBM fallback chain extended to
        # l2_nbm > raw_nbm at the tail so fields without deep NBM
        # cascades (dp, ws) can still be routed honestly.
        _SELECTOR_FIELDS = ("t", "dp", "h", "ws", "wg", "wd", "cc", "ch", "sr")
        # v0.7.8 (2026-09-28) — regime for this lead, computed from the SAME
        # entry keys forecast_error_log later reads to build state_fc.regime_synoptic.
        # Kept aligned so shadow-stamps and selector picks land on the same cell
        # the pair-log will record. Mirrors forecast_error_log.py's call at line
        # ~133 (ws, wd, pr, cc, t + snap-level pressure_trend). None inputs are
        # handled by the classifier — returns None then, matching pair-log behavior.
        # Kept as `_fc_regime_i` for local var-name compatibility.
        # NOT aligned once the selector routes t/ws/wd/cc to NBM: the swap
        # below changes the entry keys after this call, so the pair log's
        # regime_synoptic differs on ~20% of routed hours. Use regime_runtime.
        _pt_snap = (derived or {}).get("pressure_trend_hpa_3h")
        # v0.6.606 — pass valid-hour local for the HRRR PBL morning-overshoot
        # workaround (t + stagnant_high + EDT 04-08 → NBM). Falls back to
        # None if hour extraction fails; selector's morning gate stays inert.
        _valid_hour_local_i = _chp_valid_hour_local(times, i)
        _fc_regime_i = (_runtime_regime_by_lead[i]
                        if i < len(_runtime_regime_by_lead) else None)
        if _fc_regime_i is None:
            try:
                _fc_regime_i = _classify_synoptic_regime(
                    entry.get("wd"), entry.get("ws"),
                    entry.get("pr"), _pt_snap,
                    _valid_hour_local_i, entry.get("t"),
                    cloud_cover=entry.get("cc"),
                )
            except Exception:
                _fc_regime_i = None
        # v0.7.35 (2026-10-08) — record the per-hour regime the selector,
        # learned-classifier and blender lookups below actually used. The pair log's
        # state_fc.regime_synoptic is reclassified from the FINAL entry, after
        # the selector loop swaps NBM values into t/ws/wd/cc, and disagrees
        # with this one on ~20% of routed hours (10-08 measurement).
        if _fc_regime_i is not None:
            entry["regime_runtime"] = _fc_regime_i
        for f in _SELECTOR_FIELDS:
            # Any NBM value at all — raw_nbm is the floor. If absent,
            # NBM had no data this hour; skip.
            raw_nbm_v = entry.get(f"{f}_raw_nbm")
            if raw_nbm_v is None:
                continue
            # v0.6.640 — pass per-obs ims (|forecast_l1 - forecast_raw_nbm|) so
            # the selector can honor ims-conditioned per-obs rules (currently
            # shadow-guarded to h/sea_breeze/24-47h only). Fallback to None when
            # either side is missing; selector's ims override stays inert then.
            _l1_v = entry.get(f"{f}_l1")
            try:
                _ims_i = (abs(float(_l1_v) - float(raw_nbm_v))
                          if _l1_v is not None and raw_nbm_v is not None else None)
            except (TypeError, ValueError):
                _ims_i = None
            # v0.6.645 — build the 12-feature dict the learned per-obs
            # classifier consumes. Must exactly match FEATURE_NAMES order in
            # analysis/l1_selector_per_obs_classifier_stage1_v2.py. Any missing
            # feature (None) causes _learned_override to fail-safe fall-through.
            _feats = _build_learned_features(
                f, i, _ims_i, _valid_hour_local_i,
                derived, cross_run_spread, times, entry,
            )
            # v0.6.646 — shadow telemetry: stamp classifier's would-pick and
            # underlying probability whenever the (field, regime, band) has a
            # curated cell. Runs REGARDLESS of LEARNED_SELECTOR_SHADOW_ENABLED
            # so pair-log retro can compare learned vs actual pick during the
            # 7-day shadow window before a flag flip is entertained.
            _fc_band_i = _band_for_lead(i)
            _learned_p, _learned_prob = _learned_predict(
                f, _fc_regime_i, _fc_band_i, _feats
            )
            if _learned_p is not None:
                entry[f"{f}_learned_pick_shadow"] = _learned_p
                entry[f"{f}_learned_prob_shadow"] = round(_learned_prob, 4)
            # v0.7.0 — L1 blender shadow stamp. Computes ω per obs when the
            # (field, regime, band) has a curated cell; stamps ω and the
            # corresponding blend forecast alongside forecast_l1 for retro
            # comparison during the 7-day shadow window. HRRR-terminal choice
            # here mirrors HRRR_TERMINAL in analysis/l1_blender_stage1.py:
            # l6 for ch/t, l5 for sr, l4 for dp/h/wg. NBM-terminal falls
            # through l3_nbm → l2_nbm → raw_nbm. Runs REGARDLESS of the
            # BLENDER_APPLIED_ENABLED flag so shadow telemetry accrues.
            _omega = _blender_omega(f, _fc_regime_i, _fc_band_i, _feats)
            _blend_shadow_v = None
            if _omega is not None:
                if f in ("ch", "t"):
                    _hrrr_term_v = entry.get(f"{f}_l6") or entry.get(f"{f}_l5") or entry.get(f"{f}_l4")
                elif f == "sr":
                    _hrrr_term_v = entry.get(f"{f}_l5") or entry.get(f"{f}_l4")
                else:  # dp, h, wg, ws, wd, cc
                    _hrrr_term_v = entry.get(f"{f}_l4") or entry.get(f"{f}_l3") or entry.get(f"{f}_l2")
                _nbm_term_v = (entry.get(f"{f}_l3_nbm") or entry.get(f"{f}_l2_nbm") or raw_nbm_v)
                if _hrrr_term_v is not None and _nbm_term_v is not None:
                    try:
                        _blend_shadow_v = _omega * float(_hrrr_term_v) + (1 - _omega) * float(_nbm_term_v)
                        entry[f"{f}_blend_omega_shadow"] = round(_omega, 4)
                        entry[f"{f}_blend_shadow"] = _round_for(f, _blend_shadow_v)
                    except (TypeError, ValueError):
                        _blend_shadow_v = None
            # v0.7.6 — L1 static blender shadow stamp. Universal ω per field on
            # curated (regime, band) cells for h and dp. Blends the RAW L1
            # forecasts directly (fc_l1 and raw_nbm_v), NOT the terminals —
            # analysis showed L1-blend-no-cascade beats terminal-blend and
            # cascade-on-blended-L1 on these fields. Runs regardless of the
            # module's ENABLED flag so pair-log accrues shadow telemetry.
            _l1_blend_v = _l1_static_blend.blend_l1(f, _fc_regime_i, _fc_band_i, _l1_v, raw_nbm_v)
            if _l1_blend_v is not None:
                entry[f"{f}_l1_blend_shadow"] = _round_for(f, _l1_blend_v)
            source, _mechanism = _selector_pick_source_with_mech(
                f, i, _fc_regime_i, _valid_hour_local_i, _ims_i, _feats
            )
            entry[f"{f}_selector_source"] = source
            # v0.7.7 — mechanism tag for pair-log attribution. Lets the
            # verdict analysis at 10-03 distinguish v0.7.5 router picks
            # ("ims_threshold" / "learned_gbm") from precedence-chain
            # picks that happen to land on the same source. Silent on any
            # consumer that doesn't read it.
            entry[f"{f}_selector_mechanism"] = _mechanism
            # v0.7.71 — field-level terminal blend: one daily-refit w per field
            # on every row of terminal_static_blend.FIELD_APPLIED, ahead of
            # every other routing/blend path. Serves under the "tblend" label
            # so writeback, error_tblend and the scorers need no change;
            # {f}_tblend_scope_shadow = "field" separates it from cell blends.
            # v0.7.73: h and sr take the w of the local valid hour's block.
            # v0.7.74: t takes the w of its lead band.
            _fw = _terminal_static_blend.field_weight(
                f, int(t[11:13]) if isinstance(t, str) and len(t) >= 13 else None,
                _fc_band_i)
            if _fw is not None:
                _keys = (("l6", "l5", "l4") if f == "t" else ("l5", "l4") if f == "sr"
                         else ("l4", "l3", "l2"))
                _fh = next((entry[f"{f}_{k}"] for k in _keys
                            if entry.get(f"{f}_{k}") is not None), None)
                _fn = next((v for v in (entry.get(f"{f}_l3_nbm"), entry.get(f"{f}_l2_nbm"), raw_nbm_v)
                            if v is not None), None)
                if _fh is not None and _fn is not None:
                    _fv = _fw * float(_fh) + (1.0 - _fw) * float(_fn)
                    # v0.7.75 — t and h: 3-way blend with ECMWF IFS raw when
                    # this hour has an ECMWF value and the table has w3;
                    # otherwise the 2-way blend above serves.
                    _w3 = _terminal_static_blend.field_weight3(
                        f, int(t[11:13]) if isinstance(t, str) and len(t) >= 13 else None,
                        _fc_band_i)
                    _fe = entry.get(f"{f}_ecmwf")
                    if _w3 is not None and _fe is not None:
                        _fv = _w3[0] * float(_fh) + _w3[1] * float(_fn) + _w3[2] * float(_fe)
                        _fw = _w3[0]
                        entry[f"{f}_tblend_wn_shadow"] = round(_w3[1], 3)
                        entry[f"{f}_tblend_we_shadow"] = round(_w3[2], 3)
                    entry[f"{f}_preempted_source_shadow"] = source
                    entry[f"{f}_tblend_shadow"] = _round_for(f, _fv)
                    entry[f"{f}_tblend_w_shadow"] = round(_fw, 3)
                    entry[f"{f}_tblend_scope_shadow"] = "field"
                    entry[f] = _round_for(f, _fv)
                    entry[f"{f}_applied"] = "tblend"
                    entry[f"{f}_selector_source"] = "tblend"
                    continue
            # v0.7.0 — for fields in BLENDER_APPLIED_FIELDS with a curated cell
            # that matched (i.e. _blend_shadow_v computed), blender wins over
            # selector (source stamped as "blend"). Un-curated cells and fields
            # not in the allowlist fall through to the selector unchanged.
            # v0.7.2 flipped {dp} into the allowlist as the first progressive
            # rollout — retro shadow-scoring cleared all 3 dp curated cells.
            if f in _BLENDER_APPLIED_FIELDS and _blend_shadow_v is not None:
                # v0.7.21 — preserve what the selector WOULD have picked
                # before we overwrite the stamp. Without this the row loses
                # the only record of the counterfactual, and any retro scorer
                # comparing blend-vs-served ends up comparing the blend
                # against itself. Named with the _shadow suffix so it rides
                # forecast_error_log's generic {short}_*_shadow pass-through
                # into the pair log (arrives as `preempted_source_shadow`)
                # without a pair-log-writer edit in two branches.
                entry[f"{f}_preempted_source_shadow"] = source
                entry[f] = _round_for(f, _blend_shadow_v)
                entry[f"{f}_applied"] = "blend"
                entry[f"{f}_selector_source"] = "blend"
                continue
            # v0.7.6 — L1 static blender apply: when this (field, regime,
            # band) is cleared for apply, L1-blend replaces the served
            # forecast for this hour. Bypasses L2/L3/L4 entirely. Precedence
            # after the v0.7.0 terminal blender — but the two mechanisms are
            # non-overlapping today (v0.7.0 applies to empty frozenset()).
            # v0.7.20 — gate is is_applied(), NOT the bare ENABLED flag: the
            # module is now ENABLED with a per-cell allowlist (h/nw_flow/24-47
            # only). Reading ENABLED here would apply all 20 curated cells.
            if _l1_blend_v is not None and _l1_static_blend.is_applied(
                f, _fc_regime_i, _fc_band_i
            ):
                # v0.7.21 — see A1: keep the pre-empted selector source so
                # l1_static_blend_shadow_verify can reconstruct the served
                # counterfactual for applied rows instead of scoring the
                # blend against itself.
                entry[f"{f}_preempted_source_shadow"] = source
                entry[f] = _round_for(f, _l1_blend_v)
                entry[f"{f}_applied"] = "l1_blend"
                entry[f"{f}_selector_source"] = "l1_blend"
                continue
            # v0.7.57 — terminal static blend: w*HRRR_terminal +
            # (1-w)*NBM_terminal on curated (field, regime, band) cells.
            # Same terminals as the v0.7.0 learned blender above. Stamps
            # {f}_tblend_shadow on every covered cell; replaces the served
            # forecast only where terminal_static_blend.is_applied().
            _tb_w = _terminal_static_blend.weight(f, _fc_regime_i, _fc_band_i)
            if _tb_w is not None:
                if f in ("ch", "t"):
                    _tb_h = entry.get(f"{f}_l6") or entry.get(f"{f}_l5") or entry.get(f"{f}_l4")
                elif f == "sr":
                    _tb_h = entry.get(f"{f}_l5") or entry.get(f"{f}_l4")
                else:
                    _tb_h = entry.get(f"{f}_l4") or entry.get(f"{f}_l3") or entry.get(f"{f}_l2")
                _tb_n = entry.get(f"{f}_l3_nbm") or entry.get(f"{f}_l2_nbm") or raw_nbm_v
                _tb_v = _terminal_static_blend.blend(f, _fc_regime_i, _fc_band_i, _tb_h, _tb_n)
                if _tb_v is not None:
                    entry[f"{f}_tblend_shadow"] = _round_for(f, _tb_v)
                    entry[f"{f}_tblend_w_shadow"] = round(_tb_w, 3)
                    if _terminal_static_blend.is_applied(f, _fc_regime_i, _fc_band_i):
                        entry[f"{f}_preempted_source_shadow"] = source
                        entry[f] = _round_for(f, _tb_v)
                        entry[f"{f}_applied"] = "tblend"
                        entry[f"{f}_selector_source"] = "tblend"
                        continue
            if source == "nws":
                # 3-way walker cleared this (field, regime, band) for NWS
                # routing (NWS beat both HRRR and NBM in the 3-way fitter,
                # halves-stable, cleared 3-day gate OR escalation). Use the
                # stamped {f}_nws value; if NWS had no forecast this hour
                # (coverage gap), fall through to HRRR by leaving entry[f]
                # untouched (safe default = current HRRR walker output).
                nws_v = entry.get(f"{f}_nws")
                if nws_v is not None:
                    entry[f] = nws_v
                    entry[f"{f}_applied"] = "nws"
                # else: leave HRRR walker's entry[f] / {f}_applied intact.
            elif source == "nbm":
                # Deepest available NBM-side layer wins:
                #   wd  → wdp_nbm > l3_nbm > l2_nbm > raw_nbm
                #   ch  → chp_nbm > l4_nbm > l3_nbm > l2_nbm > raw_nbm
                #   t   → l6_nbm > l2_nbm > raw_nbm  (t skips L3/L4/L5 NBM)
                #   sr  → l5_nbm > l2_nbm > raw_nbm  (sr skips L3/L4 NBM)
                #   cc  → l4_nbm > l3_nbm > l2_nbm > raw_nbm
                #   wg/h → l3_nbm > l2_nbm > raw_nbm
                #   dp/ws → l2_nbm > raw_nbm  (no deeper NBM cascade yet)
                # F3-A fix: also overwrite {f}_applied so downstream Prod
                # attribution (analysis/_prod.prod_error → error_{applied})
                # returns the NBM-side residual instead of the HRRR walker's.
                # F3-B: chp_nbm/wdp_nbm participate as distinct deepest layers.
                nbm_layer_priority = (
                    ("wdp_nbm", entry.get(f"{f}_wdp_nbm")),
                    ("chp_nbm", entry.get(f"{f}_chp_nbm")),
                    ("l6_nbm",  entry.get(f"{f}_l6_nbm")),
                    ("l5_nbm",  entry.get(f"{f}_l5_nbm")),
                    ("l4_nbm",  entry.get(f"{f}_l4_nbm")),
                    ("l3_nbm",  entry.get(f"{f}_l3_nbm")),
                    ("l2_nbm",  entry.get(f"{f}_l2_nbm")),
                    ("raw_nbm", raw_nbm_v),
                )
                for _layer_name, _val in nbm_layer_priority:
                    if _val is not None:
                        entry[f] = _val
                        entry[f"{f}_applied"] = _layer_name
                        break
        # v0.7.72 — dp from the field-blended t and h. collector.main() rebuilds
        # corrected_humidity from (corrected_temperature, corrected_dew_point)
        # after this snapshot, so a blended h never reached the PWA while dp
        # stayed on its own cascade. Serving dp = Magnus(t, h) makes the
        # rebuilt RH equal the blended h, and scored +25.6% vs shipped dp
        # (14d, 10-20). Writeback covers dp via "tblend".
        if (entry.get("t_tblend_scope_shadow") == "field"
                and entry.get("h_tblend_scope_shadow") == "field"):
            _dpv = magnus_dew_point_f(entry.get("t"), entry.get("h"))
            if _dpv is not None:
                entry["dp_preempted_source_shadow"] = entry.get("dp_selector_source")
                entry["dp_tblend_shadow"] = _dpv
                entry["dp_tblend_scope_shadow"] = "field"
                entry["dp"] = _dpv
                entry["dp_applied"] = "tblend"
                entry["dp_selector_source"] = "tblend"
        # Rebuild branch — URMA-truth bias-then-blend t, shadow only (stamps t_urmab).
        try:
            urma_blend_shadow.stamp(entry, i)
            # v0.7.114 — serve it (6-47h). dp follows the new t: Magnus(t, h), same rule as v0.7.72,
            # so collector.main()'s RH rebuild from (t, dp) still equals the served h.
            if urma_blend_shadow.apply(entry, i):
                if entry.get("h_tblend_scope_shadow") == "field" and entry.get("dp_tblend_scope_shadow") == "field":
                    _dpv2 = magnus_dew_point_f(entry.get("t"), entry.get("h"))
                    if _dpv2 is not None:
                        entry["dp_pre_urmab"] = entry.get("dp")
                        entry["dp_tblend_shadow"] = _dpv2
                        entry["dp"] = _dpv2
            # v0.7.140 — dew point blend served for dew point only (6-23h, kill switch off by default).
            urma_blend_shadow.apply_dp(entry, i)
            urma_blend_shadow.apply_h(entry, i)   # v0.7.197: h = mean(served, weather.gov) at 6-47h (Mesonet truth)
            urma_blend_shadow.apply_ch(entry, i)
            urma_blend_shadow.apply_ws(entry, i)   # v0.7.169: raw NBM wind speed at 6-23h (URMA truth)
            urma_blend_shadow.apply_ws_short(entry, i)   # v0.7.177: ws_urmab at 0-5h (URMA truth)
            urma_blend_shadow.apply_ws_mid(entry, i)   # v0.7.179: ws_urmab at 6-11h (URMA truth)
            urma_blend_shadow.apply_ws_12(entry, i)   # v0.7.180: ws_urmab at 12-23h (URMA truth)
            urma_blend_shadow.apply_ws_long(entry, i)   # v0.7.181: ws_urmab at 24-47h (URMA truth)
            urma_blend_shadow.apply_pp_long(entry, i)   # v0.7.183: pp = mean(served, weather.gov) at 24-47h
            urma_blend_shadow.apply_wg(entry, i)   # v0.7.198: wg = raw NBM at 0-47h, floored at ws (URMA gust truth)
            urma_blend_shadow.apply_pa(entry, i)   # v0.7.199: rain amount = raw NBM 0-5h, mean(NBM, weather.gov) 6-47h (MRMS truth)
            urma_blend_shadow.apply_wd(entry, i)   # v0.7.192: wd = circular mean(weather.gov, raw NBM) at 2-47h (URMA direction truth)
            urma_blend_shadow.apply_pp_cal(entry, i)   # v0.7.187: pp recalibrated at 0-23h (radar truth)
            urma_blend_shadow.apply_pp_seam(entry, i)   # v0.7.206: smooth the 23/24h pp seam (20-27h ramp)
            urma_blend_shadow.apply_t_l2amp(entry, i)   # v0.7.186: t 2-5h = served + (K-1) * L2 delta (URMA truth)
        except Exception as _e:  # noqa: BLE001
            logging.warning(f"  ⚠  urma_blend_shadow stamp failed ({_e})")
        hours.append(entry)

    # F4 (2026-08-21) — emit gate-firing records per NBM operator so
    # gate_firing_rollup can audit NBM dormancy the same way it audits
    # HRRR L3/L4. v0.7.62: one record per (operator, decision regime).
    for _reg, _counts in _nbm_gate_by_reg.items():
        for _lyr in ("l3_nbm", "l4_nbm", "l5_nbm", "l6_nbm", "chp_nbm", "wdp_nbm"):
            # Emit zero-count records too: "0 fires despite ticks in this
            # regime" is the dormancy signal the applicability map's ★ reads.
            _bf = _counts[_lyr]
            _gate_firing_log.record_firing(
                operator=_lyr.upper(),
                regime=_reg,
                by_field=_bf,
                leads=_nbm_leads_by_reg.get(_reg, 0),
            )

    if not hours:
        return

    # v0.6.442 — publish per-field L1_selected arrays into hourly so the
    # debug page's "Base forecast (L1)" column reads the honest L1 output
    # (selector's chosen raw source per lead) rather than raw HRRR alone.
    #   selector picked NBM → {f}_raw_nbm (raw NBM value at that lead)
    #   selector picked HRRR / fall-through → {f}_l1 (raw HRRR value)
    # For fields the selector doesn't touch (no NBM cascade — pa, pp, pr,
    # cl, cm), l1_selected always = raw HRRR.
    for _f in ("t", "h", "dp", "ws", "wg", "wd", "cc", "cl", "cm", "ch", "sr", "pp", "pa", "pr"):
        arr = []
        for _h in hours:
            src = _h.get(f"{_f}_selector_source")
            if src == "nbm":
                v = _h.get(f"{_f}_raw_nbm")
            elif src == "l1_blend":
                # v0.7.20 — the L1 static blender's output IS an L1-seat
                # quantity (omega*l1 + (1-omega)*raw_nbm), so the honest
                # "Base forecast (L1)" value for an applied row is the
                # blend, not raw HRRR.
                v = _h.get(f"{_f}_l1_blend_shadow")
            else:
                v = _h.get(f"{_f}_l1")
            arr.append(v)
        if any(v is not None for v in arr):
            hourly[f"l1_selected_{_f}"] = arr

    # F6 (2026-08-21) — writeback selector's picks to the user-visible
    # hourly arrays. Prior to this fix, hourly[array_name] (which the PWA
    # reads) always carried the HRRR L4-corrected value; the selector's
    # NBM picks landed only in entry[f] (snapshot log) + l1_selected_*
    # (debug-page read). Users saw HRRR even for cells where the selector
    # picked NBM. Now: for each selector-picks-NBM hour, overwrite the
    # corresponding hourly array slot with the selector's chosen value
    # (which is entry[f] — the deepest available NBM layer per F3-A).
    # Bounds-checked per array to avoid IndexError on shorter hourly arrays.
    _SELECTOR_WRITEBACK = {
        "t":  "corrected_temperature",
        "dp": "corrected_dew_point",
        "h":  "corrected_humidity",
        "ws": "wind_speed",
        "wg": "wind_gusts",
        "cc": "cloud_cover",
        "sr": "direct_radiation",
        "ch": "cloud_cover_high",
        "wd": "wind_direction",
        "pp": "precipitation_probability",   # v0.7.183: only hours whose pp_selector_source is "urmab" (24-47h mix)
        "pa": "precipitation",   # v0.7.199: only hours whose pa_selector_source is "urmab" (pamix)
    }
    # v0.7.20 — the writeback must cover "l1_blend" as well as "nbm". The
    # L1 static blender writes entry[f] (snapshot log + pair log) but the
    # user-visible hourly arrays are built by corrected_hourly/decay_apply
    # from the HRRR cascade. Without l1_blend here, an applied cell would be
    # scored on a value the PWA never served — the same class of bug F6 fixed
    # for NBM picks. See feedback_shadow_write_applied_layer_trap.
    # v0.7.21 — allowlist completed. Four source values can reach this loop
    # and each one means entry[f] diverges from the cascade-built array:
    # "nbm" (F6), "l1_blend" (v0.7.20), "nws" (3-way walker wire) and "blend"
    # (v0.7.0 terminal blender). nws and blend were latent — nws has zero
    # cleared cells today and _BLENDER_APPLIED_FIELDS is empty — so neither
    # was biting yet, but both would have shipped the same
    # scored-a-value-users-never-saw bug the moment a cell cleared.
    # v0.7.57 — + "tblend" (terminal static blend).
    _WRITEBACK_SOURCES = ("nbm", "l1_blend", "nws", "blend", "tblend", "urmab")
    for _f, _array_name in _SELECTOR_WRITEBACK.items():
        _arr = hourly.get(_array_name)
        if not isinstance(_arr, list):
            continue
        for _i, _h in enumerate(hours):
            if _i >= len(_arr):
                break
            _src = _h.get(f"{_f}_selector_source")
            # v0.7.169: served raw HRRR high cloud (v0.7.154, applied "hrrr_sat") keeps selector_source "hrrr",
            # which is not a writeback source, so the app kept the cascade's ch (11-28 04:00: scored 64, shown 0).
            if _src not in _WRITEBACK_SOURCES and _h.get(f"{_f}_applied") != "hrrr_sat":
                continue
            # "nws" is stamped as the source even when {f}_nws was missing for
            # this hour and the apply block deliberately fell through to the
            # HRRR walker. In that case {f}_applied is NOT "nws" and entry[f]
            # is already the array's own value — writing it back would be a
            # no-op at best and a silent re-round at worst.
            if _src == "nws" and _h.get(f"{_f}_applied") != "nws":
                continue
            _v = _h.get(_f)
            if _v is not None:
                _arr[_i] = _v

    # v0.7.140 — hours whose dp is the independent URMA dew point blend: recompute_derived_moisture_arrays
    # must not rebuild humidity from (t, dp) there (it would replace the humidity blend).
    _ind = [bool(_h.get("dp_urmab_independent")) for _h in hours]
    if any(_ind):
        hourly["dp_independent"] = _ind + [False] * max(0, len(hourly.get("corrected_dew_point") or []) - len(_ind))
    else:
        hourly.pop("dp_independent", None)

    log = load_json(GCS_PATH, default={"snapshots": []})
    snapshots = [s for s in log.get("snapshots", []) if s.get("run", "") >= cutoff]
    snap_entry = {"run": run_stamp, "hours": hours}
    # Snapshot-level state fields (apply to all hours in this snapshot) — used
    # by the Joiner to stamp state on each pair for conditional-state analysis.
    if derived:
        pt = derived.get("pressure_trend_hpa_3h")
        if pt is not None:
            snap_entry["pressure_trend_hpa_3h"] = round(float(pt), 2)
        sigma = derived.get("cloud_inter_source_sigma")
        if sigma is not None:
            snap_entry["cloud_inter_source_sigma"] = round(float(sigma), 2)
        n_src = derived.get("cloud_n_sources")
        if n_src is not None:
            snap_entry["cloud_n_sources"] = int(n_src)
    snapshots.append(snap_entry)
    upload_json({"snapshots": snapshots}, GCS_PATH, "forecast_log.json")
