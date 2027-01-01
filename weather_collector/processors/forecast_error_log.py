"""
Joiner: appends matched-pair rows to forecast_error_log.jsonl via GCS compose.

Each tick:
- Reads state file to find the last obs_time already processed
- Walks every new obs entry past last_processed (since v0.6.4 — was previously
  gated on "completed hour bucket" which held back current-hour obs for up to
  60 min; pairs are per-obs and don't need the hour to be fully sampled)
- For each new obs, generates pairs against every snapshot that predicted its hour
- Uploads the new pairs as a tiny temp .jsonl object
- Composes main + temp → main (server-side, constant cost regardless of main size)
- Deletes the temp object
- Updates the state file

Format: JSONL (one JSON object per line) so concatenation via GCS compose
yields a still-valid file. Pruning to RETENTION_DAYS and flattening of the
composite component count both happen in the daily Fitter pass (Piece 3).

Runs every 10 min from collector.main() because obs only retains 24h — if we
ran less often, pairs would fall out of the obs window before being matched.
"""
import json
import logging
from datetime import datetime

import pytz

from ..gcs_io import BUCKET, get_client, load_json, upload_json
from ..utils import redact_secrets
from .regime_classifier import classify_flow_regime, classify_synoptic_regime


MAIN_PATH = "forecast_error_log.jsonl"
TEMP_PREFIX = "forecast_error_log_temp_"
STATE_PATH = "forecast_error_state.json"
FORECAST_LOG_PATH = "forecast_log.json"
OBS_LOG_PATH = "obs_temp_log.json"
TZ = pytz.timezone("America/New_York")

# Forecast-snapshot short keys → obs-log field names.
# 'pp' is handled separately (observed = hourly rain occurrence on 0/100 scale).
FIELD_MAP = {
    "t":  "temp",
    "ws": "wind_mph",
    "wg": "gust_mph",
    "h":  "humidity",
    "dp": "dew_point_f",
    "pr": "pressure_in",
    "cc": "cloud_cover",
    "sr": "solar_wm2",
    "pa": "precip_amount_in",
    "cl": "cloud_low",
    "cm": "cloud_mid",
    "ch": "cloud_high",
    "wd": "wind_dir",  # circular field — Fitter handles via sin/cos components, see _circular_diff
    "pp": "precip_in", # binary obs: 0 if precip_in==0, 100 otherwise — special-cased in loop body
}

import math

def _circular_diff_deg(forecast_deg, observed_deg):
    """Signed angular difference in [-180, 180] (forecast − observed, wrap-aware).
    Example: forecast=5, observed=355 → +10 (not −350).
    """
    d = (forecast_deg - observed_deg + 180) % 360 - 180
    return d


def _parse(stamp):
    """Local-naive ISO minute string → naive datetime."""
    return datetime.strptime(stamp, "%Y-%m-%dT%H:%M")


def _pairs_for_obs(obs_entry, obs_hour_iso, snapshots):
    """All matched-pair rows for one obs entry across every covering snapshot."""
    pairs = []
    obs_time = obs_entry["time"]
    v_hour = _parse(obs_hour_iso).replace(minute=0, second=0, microsecond=0)

    for snap in snapshots:
        run = snap.get("run")
        if not run:
            continue
        try:
            run_dt = _parse(run)
        except (ValueError, TypeError):
            continue
        # Quick reject: snapshot's first forecast hour is the run hour, so any
        # snapshot whose run is *after* the obs's hour can't predict that hour.
        run_hour = run_dt.replace(minute=0, second=0, microsecond=0)
        if run_hour > v_hour:
            continue
        target_hour = None
        for h in snap.get("hours", []):
            if h.get("v") == obs_hour_iso:
                target_hour = h
                break
        if target_hour is None:
            continue
        lead_h = int(round((v_hour - run_hour).total_seconds() / 3600))

        # v0.6.29 conditional-state metadata. Same value for every pair from
        # this (snapshot, obs) join. Forecast-side state pulls from the
        # snapshot's target_hour (which has the L2 values via legacy top-level
        # keys) + snapshot-level fields. Observed-side state pulls from the
        # obs_entry. The Fitter doesn't aggregate by these yet — they're
        # logged for downstream stratification analyses (Research section).
        state_fc = {}
        for key, src in (("wind_speed","ws"), ("wind_dir","wd"),
                          ("solar_wm2","sr"), ("cloud_cover","cc"),
                          ("cloud_low","cl"), ("cloud_mid","cm"),
                          ("cloud_high","ch"), ("pressure_in","pr"),
                          ("precip_in","pa")):
            v = target_hour.get(src)
            if v is not None:
                state_fc[key] = v
        # v0.7.240: the residual models are served the solar value from before sr_resid_gbm, so log that one.
        if target_hour.get("sr_pre_sgbm") is not None:
            state_fc["solar_wm2"] = target_hour["sr_pre_sgbm"]
        pt = snap.get("pressure_trend_hpa_3h")
        if pt is not None:
            state_fc["pressure_trend_hpa_3h"] = pt
        # C1d candidate: inter-source σ from the KBOS+KBVY cloud blend at
        # snapshot run time. Joins onto every pair row from this snapshot.
        cloud_sigma = snap.get("cloud_inter_source_sigma")
        cloud_n_src = snap.get("cloud_n_sources")
        # v0.6.38 regime labels — two orthogonal axes per state. flow is
        # pure direction (which way is the air moving); synoptic is the
        # coastal-flavored pattern (sea breeze, nor'easter, frontal, etc.).
        try:
            fc_hour_local = int(obs_hour_iso[11:13])
        except (ValueError, IndexError, TypeError):
            fc_hour_local = None
        fc_flow = classify_flow_regime(state_fc.get("wind_dir"),
                                       state_fc.get("wind_speed"))
        fc_syn = classify_synoptic_regime(
            state_fc.get("wind_dir"), state_fc.get("wind_speed"),
            state_fc.get("pressure_in"), state_fc.get("pressure_trend_hpa_3h"),
            fc_hour_local, target_hour.get("t"),
            cloud_cover=state_fc.get("cloud_cover"))
        if fc_flow is not None: state_fc["regime_flow"] = fc_flow
        if fc_syn is not None:  state_fc["regime_synoptic"] = fc_syn
        # v0.7.35 — the per-hour regime the selector / learned / blender
        # lookups used (pre-selector-swap values). Fitters for those tables
        # should bucket on this, not on regime_synoptic above. See forecast_snapshot.py regime_runtime.
        if target_hour.get("regime_runtime") is not None:
            state_fc["regime_runtime"] = target_hour["regime_runtime"]

        state_obs = {}
        for key, src in (("wind_speed","wind_mph"), ("wind_dir","wind_dir"),
                          ("solar_wm2","solar_wm2"), ("cloud_cover","cloud_cover"),
                          ("cloud_low","cloud_low"), ("cloud_mid","cloud_mid"),
                          ("cloud_high","cloud_high"), ("pressure_in","pressure_in"),
                          ("precip_in","precip_amount_in"), ("humidity","humidity"),
                          ("temp","temp")):
            v = obs_entry.get(src)
            if v is not None:
                state_obs[key] = v
        # Obs side: derive hour from obs_time, pull temp from obs_entry. Obs
        # doesn't carry its own pressure trend so we reuse the snapshot's
        # pt — synoptic pressure trend is slow-varying enough that the
        # snapshot's value is a reasonable proxy.
        try:
            obs_hour_local = int(obs_time[11:13])
        except (ValueError, IndexError, TypeError):
            obs_hour_local = None
        obs_flow = classify_flow_regime(state_obs.get("wind_dir"),
                                        state_obs.get("wind_speed"))
        obs_syn = classify_synoptic_regime(
            state_obs.get("wind_dir"), state_obs.get("wind_speed"),
            state_obs.get("pressure_in"), pt,
            obs_hour_local, state_obs.get("temp"),
            cloud_cover=state_obs.get("cloud_cover"))
        if obs_flow is not None: state_obs["regime_flow"] = obs_flow
        if obs_syn is not None:  state_obs["regime_synoptic"] = obs_syn

        for short, long in FIELD_MAP.items():
            if short not in target_hour or target_hour[short] is None:
                continue
            raw_obs = obs_entry.get(long)
            if raw_obs is None:
                continue
            # POP: forecast probability vs binary observed rain occurrence
            # on the same 0-100 scale (any measurable precip in the hour = 100).
            if short == "pp":
                observed = 100.0 if float(raw_obs) > 0 else 0.0
            else:
                observed = raw_obs
            forecast = float(target_hour[short])
            obs_f = float(observed)
            # Wind direction is circular: error is angular difference, and the
            # Fitter aggregates sin/cos components separately to avoid wrap-around
            # pathologies in the mean.
            if short == "wd":
                err = _circular_diff_deg(forecast, obs_f)
                f_rad = math.radians(forecast); o_rad = math.radians(obs_f)
                pair = {
                    "obs_time": obs_time,
                    "run_time": run,
                    "valid_time": obs_hour_iso,
                    "lead_h": lead_h,
                    "field": short,
                    "forecast": round(forecast, 3),
                    "observed": round(obs_f, 3),
                    "error": round(err, 3),         # angular Δ in [-180, 180], for display
                    "error_sin": round(math.sin(f_rad) - math.sin(o_rad), 5),
                    "error_cos": round(math.cos(f_rad) - math.cos(o_rad), 5),
                }
                # v0.6.367: emit forecast_lN + error_lN for wd on the same
                # cadence as every other field. Errors use circular angular
                # diff. Enables per-layer wd MAE aggregation in the Fitter's
                # per_layer_mae_by_lead["wd"], which was previously all-null
                # because this wd branch bypassed the per-layer loop below.
                # Frontend WINNING FIELDS tile then picks wd up automatically
                # (currently shows Prod == raw since wd has no correction
                # layers yet; will surface a real Δ once wd_persistence_gate
                # or a future L2/L3/L4 wd correction ships).
                # Emit per-layer sin/cos error components (residuals in radian
                # space) alongside the display-only circular_diff error_{lyr}.
                # L3_NBM's wd fit consumes error_sin_l2_nbm + error_cos_l2_nbm
                # as its residual signal, matching decay_fit's wd_components
                # path off the top-level error_sin/error_cos. Doing it for
                # every layer keeps the door open for L4_NBM etc without
                # revisiting this branch.
                for lyr in ("l1", "l2", "l3", "l4", "l5", "l6", "chp", "clp", "wdp", "l1r", "nws", "ecmwf", "raw_nbm", "l2_nbm", "l3_nbm", "l4_nbm", "l5_nbm", "l6_nbm", "chp_nbm", "wdp_nbm", "urmab", "ppmix", "wdmix", "hmix", "ccmix", "wgnbm", "pamix", "ppseam", "ppecmwf", "tgbm", "hgbm", "sgbm", "ggbm", "tnud", "dpstill", "l2amp", "ppcal", "ens", "ens_e", "ens_g", "gem"):
                    v = target_hour.get(f"{short}_{lyr}")
                    if v is not None:
                        vf = float(v)
                        pair[f"forecast_{lyr}"] = round(vf, 3)
                        pair[f"error_{lyr}"] = round(_circular_diff_deg(vf, obs_f), 3)
                        v_rad = math.radians(vf)
                        pair[f"error_sin_{lyr}"] = round(math.sin(v_rad) - math.sin(o_rad), 5)
                        pair[f"error_cos_{lyr}"] = round(math.cos(v_rad) - math.cos(o_rad), 5)
                # v0.6.400: applied_layer stamp for wd — this branch takes an
                # early `continue` below, so without stamping here every wd
                # pair-log row has missed applied_layer since v0.6.269. Made
                # wdp's firing cells invisible to per_layer_mae_by_lead["wd"]
                # .production and to the 07-27 gate metric. Fixed 08-09.
                applied = target_hour.get(f"{short}_applied")
                if applied:
                    pair["applied_layer"] = applied
                sel = target_hour.get(f"{short}_selector_source")
                if sel:
                    pair["selector_source"] = sel
                # v0.7.0 — shadow-stamp pass-through, wd branch (mirrors main branch).
                _short_prefix = f"{short}_"
                for _k, _v in target_hour.items():
                    if _k.endswith("_shadow") and _k.startswith(_short_prefix) and _v is not None:
                        pair[_k[len(_short_prefix):]] = _v
                if state_fc:  pair["state_fc"]  = state_fc
                if state_obs: pair["state_obs"] = state_obs
                if cloud_sigma is not None:
                    pair["cloud_inter_source_sigma"] = cloud_sigma
                if cloud_n_src is not None:
                    pair["cloud_n_sources"] = cloud_n_src
                pairs.append(pair)
                continue
            pair = {
                "obs_time": obs_time,
                "run_time": run,
                "valid_time": obs_hour_iso,
                "lead_h": lead_h,
                "field": short,
                "forecast": round(forecast, 3),
                "observed": round(obs_f, 3),
                "error": round(forecast - obs_f, 3),
            }
            # Model-free truth candidate (station-only aggregate), t/h/dp/ws/wg.
            _os = None
            if short == "t":
                _os = obs_entry.get("temp_stations")
            elif short == "h":
                _os = obs_entry.get("humidity_stations")
            elif short == "ws":
                _os = obs_entry.get("wind_mph_stations")
            elif short == "wg":
                _os = obs_entry.get("gust_mph_stations")
            elif short == "dp":
                _ts, _hs = obs_entry.get("temp_stations"), obs_entry.get("humidity_stations")
                if _ts is not None and _hs is not None:
                    from ..utils import magnus_dew_point_f
                    _os = magnus_dew_point_f(_ts, _hs)
            if _os is not None:
                pair["observed_stations"] = round(float(_os), 3)
                pair["model_t_obs"] = obs_entry.get("model_t")
                pair["obs_kalman_gain"] = obs_entry.get("kalman_gain")
                pair["obs_bias_std"] = obs_entry.get("bias_std")
                pair["obs_n_stations"] = obs_entry.get("n_stations")
            # v0.6.25: per-layer forecast values + errors when the snapshot
            # captured them (post-deploy snapshots only). Pre-v0.6.25 snapshots
            # only have the top-level short keys, no _lN suffixes — those pairs
            # carry no per-layer detail and quietly contribute only to the L4
            # accuracy stats. For wind direction (wd) the per-layer error uses
            # circular angular diff instead of linear subtract.
            # l5 only present for `sr` (regime-aware solar). l6 only present
            # for `t` (cove regime correction, retired) and cc/cl/cm/ch (Lc).
            # v0.6.361: chp only for ch (ch_persistence_gate output post-Lc);
            # clp only for cl (cl_persistence_gate output post-Lc — v0.6.379
            # successor to the retired cl_persistence_short_lead).
            # These stay flat vs l6 whenever the specialist gate is disabled
            # or skips the cell. Iterating the full list is safe because
            # target_hour.get returns None for absent keys.
            for lyr in ("l1", "l2", "l3", "l4", "l5", "l6", "chp", "clp", "wdp", "l1r", "nws", "ecmwf", "raw_nbm", "l2_nbm", "l3_nbm", "l4_nbm", "l5_nbm", "l6_nbm", "chp_nbm", "wdp_nbm", "urmab", "ppmix", "wdmix", "hmix", "ccmix", "wgnbm", "pamix", "ppseam", "ppecmwf", "tgbm", "hgbm", "sgbm", "ggbm", "tnud", "dpstill", "l2amp", "ppcal", "ens", "ens_e", "ens_g", "gem"):
                v = target_hour.get(f"{short}_{lyr}")
                if v is not None:
                    pair[f"forecast_{lyr}"] = round(float(v), 3)
                    if short == "wd":
                        pair[f"error_{lyr}"] = round(_circular_diff_deg(float(v), obs_f), 3)
                    else:
                        pair[f"error_{lyr}"] = round(float(v) - obs_f, 3)
            # v0.6.269: applied-layer stamp — the layer whose forecast IS
            # what users saw for this (field, run, lead). Fitter aggregates
            # per_layer_mae_by_lead[field].production from this.
            applied = target_hour.get(f"{short}_applied")
            if applied:
                pair["applied_layer"] = applied
            # Phase 4 (2026-08-19) — L1 selector source ("hrrr"|"nbm") for
            # this (field, hour). Stamped by forecast_snapshot when l3_nbm
            # is available for the field. Present on t/ws/wg/wd/h rows.
            sel = target_hour.get(f"{short}_selector_source")
            if sel:
                pair["selector_source"] = sel
            # v0.7.7: which rule in pick_source's precedence chain made the
            # pick ("ims_threshold" / "learned_gbm" / "regime_override" /
            # "band_pool" / "default_hrrr" / "pbl_morning_kill"). Lets
            # retro-scoring separate router-driven picks from precedence
            # picks that happen to land on the same source.
            mech = target_hour.get(f"{short}_selector_mechanism")
            if mech:
                pair["selector_mechanism"] = mech
            # v0.7.0 — shadow-stamp pass-through. Any {short}_*_shadow key in
            # the snapshot flows into the pair row with the short-prefix
            # stripped. Covers v0.6.646 learned_pick_shadow/learned_prob_shadow
            # (silently dead-lettered until now) and v0.7.0 blender's
            # blend_omega_shadow/blend_shadow. Generic-shape so future shadow
            # experiments don't need a pair-log-writer edit.
            _short_prefix = f"{short}_"
            for _k, _v in target_hour.items():
                if _k.endswith("_shadow") and _k.startswith(_short_prefix) and _v is not None:
                    pair[_k[len(_short_prefix):]] = _v
            # v0.7.0 — error_blend residual when blender fired. Mirrors the
            # error_lN pattern in the loop above so per_layer_mae_by_lead["blend"]
            # picks it up automatically. shadow-only until BLENDER_APPLIED_ENABLED
            # flips; then it's the served error.
            _blend_fc = pair.get("blend_shadow")
            if _blend_fc is not None:
                pair["forecast_blend"] = round(float(_blend_fc), 3)
                pair["error_blend"] = round(float(_blend_fc) - obs_f, 3)
            # v0.7.57 — same residual for the L1 static blend and the terminal
            # static blend, so applied rows carry error_{applied_layer}.
            # Pre-v0.7.57 applied l1_blend rows had no error_l1_blend and
            # dropped out of every scorer keyed on error_{applied}
            # (mae_over_time prod_real, sentries).
            for _lay in ("l1_blend", "tblend"):
                _v = pair.get(f"{_lay}_shadow")
                if _v is not None:
                    pair[f"forecast_{_lay}"] = round(float(_v), 3)
                    pair[f"error_{_lay}"] = round(float(_v) - obs_f, 3)
            # v0.7.114 — t served from t_urmab: keep what would have been served, so the
            # forward score and tripwire still compare against it.
            _pre = target_hour.get(f"{short}_pre_urmab")
            if _pre is not None:
                pair["forecast_pre_urmab"] = round(float(_pre), 3)
                pair["error_pre_urmab"] = round(float(_pre) - obs_f, 3)
            # v0.7.170 — ch served as raw HRRR (applied "hrrr_sat", v0.7.154) had no error_hrrr_sat, so scorers fell back
            # to error_l4 or the L2 top-level error. Stamp the served value and the value it replaced.
            if short == "ch" and target_hour.get("ch_applied") == "hrrr_sat" and target_hour.get("ch") is not None:
                pair["forecast_hrrr_sat"] = round(float(target_hour["ch"]), 3)
                pair["error_hrrr_sat"] = round(float(target_hour["ch"]) - obs_f, 3)
                _pre = target_hour.get("ch_pre_hrrr")
                if _pre is not None:
                    pair["forecast_pre_hrrr"] = round(float(_pre), 3)
                    pair["error_pre_hrrr"] = round(float(_pre) - obs_f, 3)
            # v0.6.309: shadow-log model shortwave + diffuse for sr pairs so
            # we can compare against Tempest's total-shortwave obs on the same
            # units. `forecast` (direct-beam only) stays the primary forecast —
            # this is diagnostic-only until we decide the migration path.
            if short == "sr":
                sw = target_hour.get("sr_sw")
                if sw is not None:
                    pair["forecast_shortwave"] = int(sw)
                diff_v = target_hour.get("sr_diffuse")
                if diff_v is not None:
                    pair["forecast_diffuse"] = int(diff_v)
            if state_fc:  pair["state_fc"]  = state_fc
            if state_obs: pair["state_obs"] = state_obs
            if cloud_sigma is not None:
                pair["cloud_inter_source_sigma"] = cloud_sigma
            if cloud_n_src is not None:
                pair["cloud_n_sources"] = cloud_n_src
            pairs.append(pair)
    return pairs


def _generate_new_pairs(forecast_log, obs_log, last_processed, last_processed_hour=""):
    """Pure function — given inputs, return (new_pairs, latest_obs_time, latest_hour).

    Emits pairs for AT MOST ONE obs per hour. Multiple obs within the same
    hour (e.g., ticks at :07, :17, :27, :37, :47, :57) are temporal sub-samples
    of the same atmospheric state — pairing all of them against the same
    hourly forecast inflates pair counts 6× without adding independent
    information. Statistically that makes confidence intervals on MAE etc.
    artificially tight by √6 ≈ 2.5×.

    The first obs of each hour wins; later ticks in the same hour are
    skipped. Across calls, last_processed_hour acts as a watermark on the
    HOUR axis, so deduplication survives the joiner being invoked once per
    10-min tick.

    Existing pair-log rows (pre-this-fix) keep their 6× inflation; the
    transition self-resolves as the 30-day retention window rolls forward.
    """
    snapshots = forecast_log.get("snapshots", [])
    obs_entries = obs_log.get("entries", [])
    if not snapshots or not obs_entries:
        return [], last_processed, last_processed_hour

    # Snapshot-side dedup companion to the obs-side dedup below. The forecast
    # log carries one snapshot per 10-min tick (:07/:17/:27/:37/:47/:57), but
    # HRRR advances hourly — the 6 snapshots within a run hour cache the same
    # underlying model output and produce the same lead_h for a given obs,
    # yielding 6 identical pair rows. Keep only the earliest snapshot per
    # run-hour so pair counts reflect independent forecasts. Caught 2026-07-17
    # after the pair log hit 2.5 GB (30-day window); with this dedup it drops
    # to ~400 MB and Fitter n's stop being inflated by 6× (CIs were tight by
    # √6 ≈ 2.5×). Old inflated rows self-resolve as the 30-day retention rolls.
    seen_run_hours = set()
    deduped = []
    for s in sorted(snapshots, key=lambda x: x.get("run", "")):
        run = s.get("run")
        if not run or len(run) < 13:
            continue
        run_hour = run[:13]
        if run_hour in seen_run_hours:
            continue
        seen_run_hours.add(run_hour)
        deduped.append(s)
    snapshots = deduped

    new_pairs = []
    latest = last_processed
    latest_hour = last_processed_hour
    seen_hours_in_call = set()

    for e in obs_entries:
        t = e.get("time")
        if not t or len(t) < 13:
            continue
        if t <= last_processed:
            continue
        hour_key_str = t[:13]  # "YYYY-MM-DDTHH"
        # Skip if this hour was already emitted by a prior call or earlier
        # in this call. String compare works because format is sortable.
        if hour_key_str <= last_processed_hour:
            continue
        if hour_key_str in seen_hours_in_call:
            continue
        seen_hours_in_call.add(hour_key_str)

        hour_key_iso = hour_key_str + ":00"
        new_pairs.extend(_pairs_for_obs(e, hour_key_iso, snapshots))
        if t > latest:
            latest = t
        if hour_key_str > latest_hour:
            latest_hour = hour_key_str
    return new_pairs, latest, latest_hour


def update_forecast_error_log():
    """Joiner entry point — call every 10 min from collector.main().

    Append-only via GCS compose. Constant per-tick cost regardless of how
    big the main file has grown.
    """
    state = load_json(STATE_PATH, default={"last_processed": "", "last_processed_hour": ""})
    from .. import forecast_log_store
    forecast_log = forecast_log_store.get()   # shared parse (v0.7.210); includes this tick's snapshot
    obs_log = load_json(OBS_LOG_PATH, default={"entries": []})

    last_processed = state.get("last_processed", "")
    # If state predates the hour-watermark field, infer it from last_processed
    # so we don't replay every recent obs against an empty hour watermark.
    last_processed_hour = state.get("last_processed_hour") or last_processed[:13]
    new_pairs, latest, latest_hour = _generate_new_pairs(
        forecast_log, obs_log, last_processed, last_processed_hour
    )

    if not new_pairs:
        # If we advanced the watermark with no eligible obs (rare), persist it
        # so we don't keep re-scanning the same window.
        if latest != last_processed or latest_hour != last_processed_hour:
            upload_json(
                {"last_processed": latest, "last_processed_hour": latest_hour},
                STATE_PATH, "forecast_error_state.json",
            )
        return

    client = get_client()
    bucket = client.bucket(BUCKET)
    main_blob = bucket.blob(MAIN_PATH)
    temp_name = f"{TEMP_PREFIX}{latest.replace(':', '-')}.jsonl"
    temp_blob = bucket.blob(temp_name)

    jsonl_text = "".join(json.dumps(p) + "\n" for p in new_pairs)

    try:
        temp_blob.upload_from_string(jsonl_text, content_type="application/x-ndjson")
        if main_blob.exists():
            # Server-side stitch: main + temp → main. Cost is O(1) regardless
            # of how big main has grown. Component count of main grows by 1.
            main_blob.compose([main_blob, temp_blob])
            temp_blob.delete()
        else:
            # First run — promote temp to main, no compose needed.
            bucket.copy_blob(temp_blob, bucket, MAIN_PATH)
            temp_blob.delete()
        upload_json(
            {"last_processed": latest, "last_processed_hour": latest_hour},
            STATE_PATH, "forecast_error_state.json",
        )
        logging.info(f"  ✓ Appended {len(new_pairs):,} forecast-error pairs (through {latest})")
    except Exception as e:
        logging.error(f"  ✗ Forecast error log append failed: {redact_secrets(e)}")
        # Clean up temp if it got uploaded but compose failed
        try:
            if temp_blob.exists():
                temp_blob.delete()
        except Exception:
            pass
        raise
