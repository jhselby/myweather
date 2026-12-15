#!/usr/bin/env python3
"""
Wyman Cove Weather Station - Main Collector
Orchestrates all data fetching and processing
"""
import ctypes
import gc
import json
import logging
import math
import os
import time
import traceback
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytz

from .config import (LAT, LON, SCHEMA_VERSION, LOCATION_NAME, WIND_EXPOSURE_TABLE,
                     WORRY_NOTICEABLE, WORRY_NOTABLE, WORRY_SIGNIFICANT, WORRY_SEVERE)
from .gcs_io import BUCKET, get_client, load_json, upload_json
from .stale_cache import apply_stale_fallbacks, load_prev_weather_data
from .utils import iso_utc_now, compute_age_minutes, redact_secrets

# Import fetchers (data fetching orchestration is fully in fetchers/fetch_all.py;
# briefing AI is called directly from main() since it needs the assembled
# weather_data as input).
from .fetchers.briefing_ai import apply_briefing_to_weather_data
from .fetchers.fetch_all import fetch_all_sources
from .fetchers.open_meteo import fetch_directional_clouds
from .processors.wet_bulb import add_wet_bulb_temps
from .processors.sea_breeze import detect_sea_breeze
from .processors.hyperlocal import build_hyperlocal_data
from .processors.station_bias import load_history, save_history, update_history, compute_offsets
from .processors.precip_850mb import add_850mb_precip_type
from .processors.precip_surface import add_corrected_precip_types
from .processors.sunset_directional import build_sunset_directional_data

# Import all processors
from .processors.frost import update_frost_log
from .processors.pressure import compute_pressure_trend_hpa, get_best_pressure_trend, classify_pressure_alarm
from .processors.wind_risk import compute_wind_risk
from .processors.trough import compute_trough_signal
from .processors.thunderstorm import detect_thunderstorm
from .processors.forecast_text import generate_forecast_text
from .processors.wind_blend import select_observed_wind, blend_observed_into_hourly
from .processors.corrected_hourly import add_corrected_hourly_arrays
from .processors.daily_extremes import compute_daily_extremes
from .processors.current_derived import compute_current_derived
from .processors.fog_metrics import compute_fog_metrics
from .processors.hourly_7day import normalize_for_payload, normalize_for_forecast_generation
from .processors.hourly_trim import trim_hourly_to_current_hour
from .processors.forecast_error_log import update_forecast_error_log
from .processors.decay_fit import fit_decay_corrections
from .processors.decay_apply import apply_decay_corrections, recompute_derived_moisture_arrays, preserve_raw_forecast_arrays
from .processors.raw_integrity import snapshot_raw_baseline, verify_raw_integrity
from .processors.normalize import normalize_current, normalize_hourly, normalize_daily, empty_hourly

FROST_LOG_GCS_PATH = "frost_log.json"
WEATHER_DATA_GCS_PATH = "weather_data.json"
FROST_LOG_TMP = Path("/tmp/frost_log.json")


def _download_frost_log_from_gcs():
    """Download frost_log.json from GCS to /tmp. Silently skips if not found."""
    try:
        client = get_client()
        blob = client.bucket(BUCKET).blob(FROST_LOG_GCS_PATH)
        if blob.exists():
            blob.download_to_filename(str(FROST_LOG_TMP))
            logging.info(f"  ✓ Downloaded frost_log.json from GCS")
        else:
            logging.info(f"  ℹ  No frost_log.json in GCS yet (first run)")
    except Exception as e:
        logging.warning(f"  ⚠  Could not download frost_log.json from GCS: {redact_secrets(e)}")


def build_weather_data(current_data, hourly_data, daily_data, pws_data, tide_data,
                       kbos_data, kbvy_data, buoy_data, alert_data,
                       sources, wu_data=None, frost_log=None, salem_water_temp=None, sunset_directional=None, nws_gridpoints=None, hourly_7day_data=None, pirate_data=None, birds_data=None, daily_temps_data=None, tempest_data=None):
    """
    Build the complete weather data structure from all sources.
    This is the main processing function that combines all fetched data.
    """
    weather_data = {
        "schema_version": SCHEMA_VERSION,
        "generated_at": iso_utc_now(),
        "location": LOCATION_NAME,
        "sources": sources,
        "wind_exposure_table": [list(row) for row in WIND_EXPOSURE_TABLE],
        # Single source of truth for wind-impact thresholds. Both briefing.js
        # and app-main.js read from here so they label the same wind event
        # the same way. See config.py WORRY_NOTICEABLE..WORRY_SEVERE.
        "worry_thresholds": {
            "noticeable":  WORRY_NOTICEABLE,
            "notable":     WORRY_NOTABLE,
            "significant": WORRY_SIGNIFICANT,
            "severe":      WORRY_SEVERE,
        },
    }

    # Current conditions
    weather_data["current"] = normalize_current(current_data) or {}

    # ASOS condition override - prefer observed conditions over model
    if kbvy_data and kbvy_data.get("present_weather"):
        weather_data["current"]["condition_override"] = kbvy_data["present_weather"]
        weather_data["current"]["condition_source"] = "KBVY observed"
    
    
    # Wind: override model with best available observation
    select_observed_wind(weather_data, kbvy_data, wu_data, tempest_data,
                         kbos_data=kbos_data)

    # Hourly forecast
    normalized_hourly = normalize_hourly(hourly_data)
    if normalized_hourly is not None:
        weather_data["hourly"] = normalized_hourly


    # Pirate Weather cloud cover fallback when HRRR is down
    if pirate_data and pirate_data.get("hourly_cloud_cover"):
        if "hourly" not in weather_data:
            # HRRR completely unavailable — seed a minimal hourly block from PW
            _eastern = pytz.timezone("America/New_York")
            _pw_times = [
                _eastern.localize(datetime.fromtimestamp(ts)).strftime("%Y-%m-%dT%H:%M")
                for ts in pirate_data.get("hourly_times", [])
                if ts is not None
            ]
            weather_data["hourly"] = empty_hourly()
            weather_data["hourly"]["times"] = _pw_times
            weather_data["hourly"]["cloud_cover"] = pirate_data["hourly_cloud_cover"][:len(_pw_times)]
            logging.warning("  ⚠️ HRRR unavailable — using Pirate Weather cloud cover for hourly block")
        elif not weather_data["hourly"].get("cloud_cover"):
            # HRRR returned data but cloud cover is empty — patch from PW
            weather_data["hourly"]["cloud_cover"] = pirate_data["hourly_cloud_cover"][:len(weather_data["hourly"]["times"])]
            logging.warning("  ⚠️ HRRR cloud cover empty — patched from Pirate Weather")

    # Snapshot every hourly array with a raw_ counterpart, BEFORE any layer
    # runs. verify_raw_integrity at end of build_weather_data compares each
    # raw_<field> against this snapshot and logs drift to
    # raw_pollution_log.jsonl. Catches the L5-class failure (layer mutates
    # source array before raw_ copy exists). Must sit before
    # blend_observed_into_hourly, which is the first correction to touch
    # wind_speed[0] / wind_gusts[0].
    _raw_baseline = snapshot_raw_baseline(weather_data)

    # Blend observed wind into the next 24h of forecast (exposed coastal location)
    blend_observed_into_hourly(weather_data)
    # 7-day hourly forecast (GFS) — shipped projection
    if hourly_7day_data:
        weather_data["hourly_7day"] = normalize_for_payload(hourly_7day_data.get("hourly", {}))

    # Daily forecast
    normalized_daily = normalize_daily(daily_data)
    if normalized_daily is not None:
        weather_data["daily"] = normalized_daily

    # PWS data
    if pws_data:
        weather_data["pws"] = pws_data

    # Tide data
    if tide_data:
        weather_data["tides"] = tide_data
        # Dock Day Score needs tide_curve at top level
        weather_data["tide_curve"] = tide_data.get("curve", {"times": [], "heights": []})

    # NOAA observations
    if kbos_data:
        weather_data["kbos"] = kbos_data
    if kbvy_data:
        weather_data["kbvy"] = kbvy_data
    if buoy_data:
        weather_data["buoy_44013"] = buoy_data

    if alert_data:
        weather_data["alerts"] = alert_data

    # Salem water temp

    if nws_gridpoints:
        weather_data["nws_gridpoints"] = nws_gridpoints
    if salem_water_temp is not None:
        weather_data["salem_water_temp_f"] = salem_water_temp

    # WU stations (optional)
    if wu_data:
        weather_data["wu_stations"] = wu_data

    # Frost log
    if frost_log:
        weather_data["frost_log"] = frost_log

    # Pirate Weather (minutely precip, solar, CAPE)
    if pirate_data:
        weather_data["pirate_weather"] = pirate_data

    if tempest_data:
        weather_data["tempest"] = tempest_data

    # --- Derived calculations ---
    # Bind derived to weather_data["derived"] so subsequent extracted modules
    # that use setdefault("derived", {}) pick up the same dict object.
    derived = weather_data.setdefault("derived", {})

    # Pressure trend
    model_trend = compute_pressure_trend_hpa(hourly_data)
    if model_trend is not None:
        derived["pressure_trend_hpa_3h"] = model_trend

    best_tend, tend_src = get_best_pressure_trend(kbos_data, buoy_data, model_trend)
    if best_tend is not None:
        derived["best_pressure_tend"] = round(best_tend, 1)
        derived["best_pressure_tend_src"] = tend_src
        
        alarm = classify_pressure_alarm(best_tend)
        derived["pressure_alarm"] = alarm["alarm"]
        derived["pressure_alarm_label"] = alarm["alarm_label"]

    # Hyperlocal corrections with per-station bias tracking
    _gcs = get_client()
    _station_history = load_history(_gcs, BUCKET)
    _station_offsets = compute_offsets(_station_history)
    build_hyperlocal_data(weather_data, wu_data, pws_data, kbos_data, tempest_data=tempest_data, station_offsets=_station_offsets, kbvy_data=kbvy_data)
    try:   # v0.7.138 shadow: Cove value = Mesonet + adjustment learned from Neptune Rd
        from .processors.cove_value import apply as _cove_apply
        _cove_apply(weather_data.get("hyperlocal"))
    except Exception as _e:  # noqa: BLE001
        logging.warning(f"  ⚠  cove_value hook failed ({_e})")
    update_history(_station_history, wu_data, tempest_data)
    save_history(_station_history, _gcs, BUCKET)

    # v0.7.94: permanent per-station reading archive (split-network L2 test).
    from .processors.station_readings_log import append_station_readings
    append_station_readings(weather_data, tempest_data, _station_offsets)

    # WU archive (WU_ARCHIVE_ENABLED): live set 4x/day + the rest 2x/day; archive only, nothing served reads it.
    from .processors import wu_archive
    if wu_archive.WU_ARCHIVE_ENABLED:
        from .fetchers.wu_scraper_realtime import STATIONS as _WU_IDS
        wu_archive.append_wu_archive(_WU_IDS)

    # Per-tick inter-cluster spread (Marblehead/Salem/Swampscott PWS clusters).
    # Best-effort logger feeding the C1 confidence-layer axis evaluation.
    # Orthogonality to R6 confirmed 2026-06-20 (16/20 field-band combos).
    try:
        from .processors.cluster_spread import stamp_and_log as stamp_cluster_spread
        stamp_cluster_spread(weather_data, wu_data, _gcs, BUCKET)
    except Exception as e:
        logging.warning(f"  ⚠  cluster_spread skipped: {e}")
    try:
        from .processors.cluster_spread import stamp_and_log_tempest
        stamp_and_log_tempest(weather_data, tempest_data, _gcs, BUCKET)
    except Exception as e:
        logging.warning(f"  ⚠  cluster_spread_tempest skipped: {e}")

    # v0.6.402: stamp_state MUST run before add_corrected_hourly_arrays because
    # the pr L2 regime gate (v0.6.401) reads derived.state.regime_synoptic to
    # decide fires. Previously state_stamp lived at ~line 353, so on every tick
    # derived.state was None when the pr gate ran and zero cells fired. The
    # rest of the pipeline (decay_apply skip table, solar, confidence_layer)
    # still sees the same populated state further down.
    try:
        from .processors.state_stamp import stamp_state
        stamp_state(weather_data)
    except Exception as e:
        logging.warning(f"  ⚠  state stamp failed: {redact_secrets(e)}")

    # Bias-corrected hourly arrays (must run after build_hyperlocal_data)
    add_corrected_hourly_arrays(weather_data)
    _hyp = weather_data.get("hyperlocal", {})

    # Daily extremes: log current obs to rolling 24h log + 48h forecast snapshot,
    # then derive today (obs + remaining forecast), yesterday (obs only),
    # tomorrow (forecast only), and current-hour atmospheric fields.
    compute_daily_extremes(weather_data)

    # Current-conditions derived metrics: corrected dew point + spread + cloud
    # base, corrected feels-like (with solar if available), and NWS heat index.
    compute_current_derived(weather_data)

    # Fog metrics: current risk + 18-hour probability array + dissipation hour
    compute_fog_metrics(weather_data)

    # Wet bulb temperatures (for precipitation type classification)
    if "hourly" in weather_data:
        add_wet_bulb_temps(weather_data)

    
    # Wind risk
    wind_risk = compute_wind_risk(weather_data)
    if wind_risk:
        weather_data["wind_risk"] = wind_risk
        if wind_risk.get("gust", {}).get("peak_time"):
            derived["wind_peak_time"] = wind_risk["gust"]["peak_time"]

    # Trough signal
    trough_data = compute_trough_signal(hourly_data)
    if trough_data:
        derived.update(trough_data)

    # `derived` is already weather_data["derived"] (bound via setdefault above).
    # Prune the key if nothing was added so the payload stays the same as before.
    if not weather_data["derived"]:
        weather_data.pop("derived", None)
    
    # Add these AFTER derived dict is set
    add_850mb_precip_type(weather_data)
    detect_sea_breeze(weather_data)
    
    # Surface precipitation type (corrected, using corrected wet bulb)
    # Must be called AFTER derived dict is set at line 300
    hyperlocal_data = weather_data.get("hyperlocal", {})
    add_corrected_precip_types(weather_data, hyperlocal_data)

    # Thunderstorm detection — stamp NBM TSTM 6h-forward max onto derived so
    # the detector's "Possible" branch can widen beyond CAPE alone. Best-effort:
    # if the NBM extract is missing or stale, the CAPE-only path still fires.
    try:
        _nbm = load_json("nbm_point_extract.json", default=None)
        if _nbm and _nbm.get("leads") and _nbm.get("lead_valid_utc"):
            now_utc = datetime.now(timezone.utc)
            horizon = now_utc + timedelta(hours=6)
            vals = []
            for lead_str, v_iso in _nbm["lead_valid_utc"].items():
                v_dt = datetime.fromisoformat(v_iso.replace("Z", "+00:00"))
                if now_utc <= v_dt <= horizon:
                    p = (_nbm["leads"].get(lead_str) or {}).get("tstm_prob")
                    if p is not None:
                        vals.append(p)
            if vals:
                weather_data.setdefault("derived", {})["nbm_tstm_prob_6h_max"] = max(vals)
    except Exception as e:
        logging.warning(f"  ⚠  NBM TSTM 6h max derive failed: {redact_secrets(e)}")

    ts = detect_thunderstorm(weather_data)
    weather_data["derived"]["thunderstorm"] = ts
    if ts.get("sky_override"):
        weather_data.setdefault("current", {})["condition_override"] = ts["sky_override"]
    
    # Log raw GFS values for HRRR-vs-GFS spread analysis. Must run BEFORE
    # normalize_for_forecast_generation rewrites the dict in place — the
    # logger reads native Open-Meteo keys (temperature_2m, etc).
    if hourly_7day_data and "hourly" in hourly_7day_data:
        try:
            from .processors.forecast_spread_log import append_gfs_snapshot
            append_gfs_snapshot(hourly_7day_data["hourly"])
        except Exception as e:
            logging.warning(f"  ⚠  GFS spread snapshot failed: {redact_secrets(e)}")

    # Log raw Pirate Weather pp per tick (14-day retention) so pp
    # source-blend can be re-tested at 3 sources (HRRR + GFS + Pirate)
    # once this log accrues 14+ days. Booked v0.6.382q after 2-source
    # blend HOLD showed HRRR+GFS near-collinear.
    if pirate_data:
        try:
            from .processors.pirate_l1_log import append_pirate_snapshot
            append_pirate_snapshot(pirate_data)
        except Exception as e:
            logging.warning(f"  ⚠  Pirate L1 snapshot failed: {redact_secrets(e)}")

    # Cove-gradient hypothesis: log waterfront vs inland Tempest temps
    # alongside the Salem Channel water temp so we can later test whether
    # the (waterfront − inland) air-temp differential is driven by the
    # land–water thermal gap. Stratifies on sea-breeze active and wind dir.
    try:
        from .processors.cove_gradient_log import append_cove_snapshot
        append_cove_snapshot(weather_data)
    except Exception as e:
        logging.warning(f"  ⚠  Cove gradient snapshot failed: {redact_secrets(e)}")

    # Water temperature: GoMOFS vs buoys 44013/44029, hourly, never pruned.
    try:
        from .processors.water_temp_log import append_water_temp
        append_water_temp(weather_data)
    except Exception as e:
        logging.warning(f"  ⚠  Water temp log failed: {redact_secrets(e)}")

    # Frontal-passage detection: log per-tick cove obs (T/Td/P/wind),
    # then run the detector to classify quiet/active/recent. Surfaces a
    # frontal block in weather_data for the frontend card + Gemini.
    try:
        from .processors.frontal_log import append_frontal_snapshot
        from .processors.frontal_detection import detect_and_log_frontal
        append_frontal_snapshot(weather_data)
        weather_data["frontal"] = detect_and_log_frontal()
    except Exception as e:
        logging.warning(f"  ⚠  Frontal detection failed: {redact_secrets(e)}")
        weather_data["frontal"] = {"state": "quiet", "event": None, "recent_events": []}

    # Cove correction was previously stamped here; moved post-decay_apply so
    # the cove Δ sits BETWEEN L4 and the snapshot (genuine L6), rather than
    # being silently absorbed into the L2 column when L3/L4 run on top of it.
    # See call site after apply_decay_corrections in run_collector.

    # v0.6.285: preserve raw forecast arrays BEFORE any correction runs. Was
    # buried inside apply_decay_corrections (which runs AFTER L5), so
    # raw_direct_radiation was capturing the L5-corrected value instead of raw
    # HRRR. Debug page's Raw model line for sr was showing L5-corrected numbers
    # as a result. Fixed by preserving here (idempotent — decay_apply still
    # calls this too, both paths are guarded by `dst not in hourly`).
    preserve_raw_forecast_arrays(weather_data)

    # Solar L5 correction (regime-aware solar). Indexed by
    # derived.state.regime_synoptic. Live since 2026-06-28 v0.6.248; skip
    # regimes ne_flow + calm since 2026-07-02 v0.6.280.
    try:
        from .processors.solar_correction import stamp_solar_correction
        stamp_solar_correction(weather_data)
    except Exception as e:
        logging.warning(f"  ⚠  Solar L5 stamp failed: {redact_secrets(e)}")

    # sr sea_breeze cc-gated Lsr override (Stage 3 sandbox, gated OFF).
    # 2026-07-17 Stage 2 PROMOTE (pooled +25.27%, halves +29.0%/+21.5%,
    # lead-band clean). Overrides Lsr's direct_radiation with per-hour-
    # bias-corrected shortwave_radiation on cc-gated sea_breeze cells.
    # Runs after Lsr so the override sits on top of a defined baseline;
    # flip ENABLED after 07-24 weekly halves re-run confirms.
    try:
        from .processors.sr_sea_breeze_lsr_override import stamp_sr_sea_breeze_correction
        stamp_sr_sea_breeze_correction(weather_data)
    except Exception as e:
        logging.warning(f"  ⚠  sr sea_breeze override stamp failed: {redact_secrets(e)}")

    # Marine-layer cc correction (Stage 3 sandbox, gated OFF). Stamps the
    # NE-flow-morning cc over-call from Stage 2 (2026-06-21 read) so we
    # can observe per-tick what would be subtracted; flip ENABLED after
    # weekly Sun-morning re-reads through 07-12 confirm.
    try:
        from .processors.marine_layer_correction import stamp_marine_layer_correction
        stamp_marine_layer_correction(weather_data)
    except Exception as e:
        logging.warning(f"  ⚠  Marine layer stamp failed: {redact_secrets(e)}")

    # Cross-run spread (xr_q axis) — computed live from forecast_log.json.
    # Stamps weather_data["cross_run_spread"]; consumer-less today, wired in
    # ahead of confidence_layer's future by_xr_q multiplier. See
    # [[project_cross_run_spread_c1_axis]].
    try:
        from .processors.cross_run_spread import stamp as stamp_cross_run_spread
        stamp_cross_run_spread(weather_data)
        _release_freed_heap()
    except Exception as e:
        logging.warning(f"  ⚠  cross_run_spread stamp failed: {redact_secrets(e)}")

    # Confidence-layer C1 (regime-transition aware uncertainty, gated OFF).
    # Stamps per-(field, band) widened/narrowed MAE bands on transition hours.
    # Does NOT modify any forecast value — this is the first non-MAE-reducing
    # layer in the stack. See [[project-c1-pivot-to-confidence]].
    try:
        from .processors.confidence_layer import stamp_confidence
        stamp_confidence(weather_data)
    except Exception as e:
        logging.warning(f"  ⚠  C1 confidence stamp failed: {redact_secrets(e)}")


    # Process 7-day hourly data for forecast text generation
    if hourly_7day_data and "hourly" in hourly_7day_data:
        normalize_for_forecast_generation(hourly_7day_data, weather_data)

    # Generate forecast text AFTER 850mb data is added
    # Use 7-day hourly data for forecast if available, otherwise fall back to 2-day
    if hourly_7day_data and "hourly" in hourly_7day_data:
        forecast_hourly = {"hrrr": weather_data.get("hourly"), "gfs": hourly_7day_data["hourly"]}
    elif "hourly" in weather_data:
        forecast_hourly = weather_data["hourly"]
    else:
        forecast_hourly = None
    
    # v0.7.203: multi-day highs/lows candidate (five debiased models) for the card's days 2-5; served under serve_multiday.
    try:
        from .processors import multiday as _multiday
        _multiday.stamp(weather_data)
    except Exception as e:  # noqa: BLE001
        logging.warning(f"  ⚠  multiday stamp failed: {redact_secrets(e)}")

    if forecast_hourly and "daily" in weather_data:
        _hyp_bias = weather_data.get("hyperlocal", {}).get("weighted_bias", 0) or 0
        forecast_text = generate_forecast_text(forecast_hourly, weather_data["daily"], nws_gridpoints, temp_bias=_hyp_bias, derived=weather_data.get("derived", {}))
        if forecast_text:
            weather_data["forecast_text"] = forecast_text

    if sunset_directional:
        weather_data["sunset_directional"] = sunset_directional

    if birds_data:
        weather_data["birds"] = birds_data

    # Non-blocking invariant check: raw_<field> arrays must still equal the
    # snapshot taken before any correction layer ran. Drift is logged to
    # raw_pollution_log.jsonl in GCS. See processors/raw_integrity.py.
    try:
        verify_raw_integrity(weather_data, _raw_baseline)
    except Exception as e:
        logging.warning(f"  ⚠  raw_integrity verify raised: {redact_secrets(e)}")

    return weather_data


def _rss_mib():
    # Prefer /proc/self/status VmRSS on Linux (current RSS, no runtime ambiguity).
    # ru_maxrss values went weird on 08-16 (all ticks reported ~1.3 MiB despite
    # a running collector); yesterday's -00497 revision had reported plausible
    # 47 → 854 MiB — root cause unclear, but /proc sidesteps it entirely.
    try:
        with open("/proc/self/status") as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) / 1024  # kB → MiB
    except FileNotFoundError:
        pass  # macOS dev — fall through
    except Exception:
        return -1
    try:
        import resource
        r = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        return r / 1024 / 1024 if r > 1_000_000 else r / 1024
    except Exception:
        return -1


def _release_freed_heap():
    # glibc keeps freed heap pages in the process. The cross-run stamp parses the
    # whole forecast_log.json (~21 MiB) each tick; its objects are freed on return
    # but RSS stays ~350 MiB higher until malloc_trim hands the pages back.
    gc.collect()
    try:
        ctypes.CDLL("libc.so.6").malloc_trim(0)
    except Exception:
        pass


def main():
    """Main execution function."""
    logging.info("\n" + "=" * 60)
    logging.info("Wyman Cove Weather - Modular Collector v2.0")
    logging.info("=" * 60 + "\n")

    total_t0 = time.time()
    _rss_start = _rss_mib()
    print(f"MEMPROBE start_rss_mib={_rss_start:.1f}", flush=True)  # 2026-08-15 v0.6.414: was logging.info, silently dropped in Cloud Run (no basicConfig; root logger at WARNING).

    # forecast_log.json is parsed once per tick (v0.7.210); drop any copy a warm process kept.
    from . import forecast_log_store
    forecast_log_store.reset()

    # Load previous weather data for stale fallback cache
    prev_weather_data = load_prev_weather_data()

    # Download frost log from GCS before fetching (needed for update_frost_log)
    _download_frost_log_from_gcs()

    # Fetch all data — Open-Meteo sequential, everything else parallel.
    fetched = fetch_all_sources()

    # Update frost log (reads/writes /tmp/frost_log.json)
    t0 = time.time()
    logging.info("🌡️ Updating frost log...")
    frost_log = update_frost_log(fetched.daily_data)
    logging.info(f"  ⏱  Frost log: {time.time() - t0:.1f}s")

    # Upload updated frost log back to GCS
    if FROST_LOG_TMP.exists():
        try:
            frost_log_data = json.loads(FROST_LOG_TMP.read_text())
            upload_json(frost_log_data, FROST_LOG_GCS_PATH, "frost_log.json")
        except Exception as e:
            logging.warning(f"  ⚠  Could not upload frost_log.json: {redact_secrets(e)}")

    sunset_directional = None
    if fetched.daily_data and fetched.daily_data.get("daily") and fetched.daily_data["daily"].get("sunset"):
        t0 = time.time()
        sunset_directional = build_sunset_directional_data(
            fetched.daily_data["daily"]["sunset"],
            LAT, LON,
            fetch_directional_clouds
        )
        logging.info(f"  ⏱  Sunset directional: {time.time() - t0:.1f}s")

    # Build complete weather data
    t0 = time.time()
    weather_data = build_weather_data(
        fetched.current_data, fetched.hourly_data, fetched.daily_data,
        fetched.pws_data, fetched.tide_data, fetched.kbos_data, fetched.kbvy_data, fetched.buoy_data,
        fetched.alert_data, fetched.sources,
        wu_data=fetched.wu_data,
        frost_log=frost_log,
        salem_water_temp=fetched.salem_water_temp,
        sunset_directional=sunset_directional,
        nws_gridpoints=fetched.nws_gridpoints_data,
        hourly_7day_data=fetched.hourly_7day_data,
        pirate_data=fetched.pirate_data,
        birds_data=fetched.birds_data,
        daily_temps_data=fetched.daily_temps_data,
        tempest_data=fetched.tempest_data
    )
    logging.info(f"  ⏱  Build weather data: {time.time() - t0:.1f}s")
    _release_freed_heap()

    # (AI briefing moved to the end of the pipeline, 11-25: it must see the final served state.
    # At this point the hourly arrays are still pre-correction, so a headline written here could
    # contradict the sky card, which reads the final hourly[0].)

    # Trim hourly arrays so they start at the current local hour
    trim_hourly_to_current_hour(weather_data)

    # L2 cloud blend — Kalman-gated KBOS+KBVY METAR override of hourly[0]
    # cloud_cover (+ L/M/H splits). Same _kalman_gain_cloud() pattern as the
    # temp/humidity L2 logic in hyperlocal.py, just runs AFTER trim so the
    # model reference is HRRR (correct) rather than GFS (the parallel-fetch
    # bug being fixed). When sources agree (low bias_std) K is high → obs
    # dominates; when sources disagree wildly K is low → HRRR dominates.
    try:
        from .processors.cloud_obs_blend import blend_metar_cloud_into_hourly
        blend_metar_cloud_into_hourly(weather_data,
                                      fetched.kbos_data, fetched.kbvy_data)
    except Exception as e:
        logging.warning(f"  ⚠  L2 cloud blend skipped: {redact_secrets(e)}")

    # Apply per-lead decay corrections (Piece 4) on top of the existing bias
    # correction and wind blend. Runs after trim so array index == lead_h.
    # Snapshot was already logged inside build_weather_data, so this does not
    # affect what the Fitter measures next round (keeps corrections stable).
    try:
        apply_decay_corrections(weather_data)
    except Exception as e:
        logging.warning(f"  ⚠  Decay apply failed: {redact_secrets(e)}")

    # Lt — cove regime correction. Stamped here, after L3/L4, so the cove Δ
    # is the last layer in the temperature stack and the snapshot/pair log
    # can isolate it as its own column. Modifies corrected_temperature in
    # place when ENABLED=True; the pre-cove array is preserved as
    # corrected_temperature_post_l4 inside stamp_cove_correction so the
    # forecast snapshot can attribute L4 vs (L4+Lt) cleanly.
    try:
        from .processors.cove_correction import stamp_cove_correction
        stamp_cove_correction(weather_data)
    except Exception as e:
        logging.warning(f"  ⚠  Cove correction stamp failed: {redact_secrets(e)}")

    # Lc — cloud saturation-unbiasing (specialist, cc/cl/cm/ch). Post-L4
    # per-(field, value_bin) shift learned by analysis/lc_fit.py. Runs after
    # L3/L4 so the input is the L4-corrected forecast. ENABLED gated —
    # module still stamps telemetry when False so we can watch it under
    # the 7-day live-layer change gate before flipping.
    try:
        from .processors.cloud_saturation_correction import stamp_cloud_saturation_correction
        stamp_cloud_saturation_correction(weather_data)
    except Exception as e:
        logging.warning(f"  ⚠  Cloud saturation stamp failed: {redact_secrets(e)}")

    # Ccd — cc from-derivation (v0.6.389j 2026-07-30). Replace Pirate-fed cc
    # with derived-max(cl_l6, cm_l6, ch_l6) except in SKIP_REGIMES (se_flow,
    # unknown) where Pirate + Lc wins on held-out. Runs AFTER Lc so cm/ch
    # arrive Lc-corrected; cl arrives raw due to its own _FIELD_SKIP. h_cc_
    # derivation held-out test (2026-07-30): +8.5% pooled MAE vs current cc.
    # ENABLED=False; module stamps telemetry for the 7-day gate.
    try:
        from .processors.cc_from_derivation import stamp_cc_from_derivation
        stamp_cc_from_derivation(weather_data)
    except Exception as e:
        logging.warning(f"  ⚠  cc from-derivation stamp failed: {redact_secrets(e)}")

    # ch persistence gate — regime × lead_band bypass of L4 for ch. Runs
    # AFTER Lc so persistence overwrites L4+Lc where the gate fires; Lc's
    # shift was fit against L4 and would re-introduce bias if applied on
    # top of persistence. ENABLED gated; module still stamps telemetry
    # when False for the 7-day live-layer change gate.
    try:
        from .processors.ch_persistence_gate import stamp_ch_persistence_gate
        stamp_ch_persistence_gate(weather_data)
    except Exception as e:
        logging.warning(f"  ⚠  ch persistence gate stamp failed: {redact_secrets(e)}")

    # cl persistence gate — regime × lead_band bypass for cloud_cover_low.
    # Successor to cl_persistence_short_lead (retired v0.6.379); the narrow
    # 0-5h-all-regimes shape hypothesis was disproven by h_cl_persistence_blend_stage2
    # (persistence wins beyond 0-5h in calm/se_flow/unknown all-leads +
    # nw_flow 24-47h; loses at sea_breeze 0-5h). Runs AFTER Lc for the
    # bias-reintroduction reason (Lc was fit against L1 for cl). ENABLED gated;
    # module stamps telemetry when False for the 7-day live-layer change gate.
    try:
        from .processors.cl_persistence_gate import stamp_cl_persistence_gate
        stamp_cl_persistence_gate(weather_data)
    except Exception as e:
        logging.warning(f"  ⚠  cl persistence gate stamp failed: {redact_secrets(e)}")

    # wg residual persistence gate — regime × lead_band L2-residual add-on
    # for wind_gusts. Reads hourly.wind_gusts_post_l2 stashed by decay_apply
    # and adds the fitted per-clock-hour L2 residual mean on top, replacing
    # the L3-corrected wg value in SHIP cells (6 long-lead flow-regime cells
    # per Stage 2 preview). ENABLED gated; module still stamps telemetry when
    # False for the 7-day live-layer change gate.
    try:
        from .processors.wg_residual_persistence import stamp_wg_residual_persistence
        stamp_wg_residual_persistence(weather_data)
    except Exception as e:
        logging.warning(f"  ⚠  wg residual persistence stamp failed: {redact_secrets(e)}")

    # dp residual persistence gate — regime × lead_band L2-residual add-on
    # for dew point. Reads hourly.corrected_dew_point_post_l2 stashed by
    # decay_apply and adds the fitted per-clock-hour L2 residual mean on top,
    # replacing the L3-corrected dp value in SHIP cells (8 long-lead cells:
    # frontal/nw_flow/pre_frontal/sw_flow at 6-47h per Stage 2 preview).
    # ENABLED gated; module still stamps telemetry when False for the 7-day
    # live-layer change gate.
    try:
        from .processors.dp_residual_persistence import stamp_dp_residual_persistence
        stamp_dp_residual_persistence(weather_data)
    except Exception as e:
        logging.warning(f"  ⚠  dp residual persistence stamp failed: {redact_secrets(e)}")

    # h residual persistence gate — regime × lead_band L2-residual add-on for
    # relative humidity. Reads hourly.corrected_humidity_post_l2 stashed by
    # decay_apply and adds the fitted per-clock-hour L2 residual mean on top.
    # Pre-staged 2026-08-31 v0.6.530 ahead of the walker gate clearance
    # (earliest ~09-06). ENABLED=False; module stamps telemetry for the 7-day
    # live-layer change gate. Flip ENABLED=True after
    # h_residual_persistence_walker.json reports cleared cells + 7 days of
    # stable Stage 2 verdicts.
    try:
        from .processors.h_residual_persistence import stamp_h_residual_persistence
        stamp_h_residual_persistence(weather_data)
    except Exception as e:
        logging.warning(f"  ⚠  h residual persistence stamp failed: {redact_secrets(e)}")

    # dp bias-persistence gate — antecedent-based dp correction for
    # {pre_frontal, nw_flow, sw_flow} at leads >= 6. Rolling 48h GCS
    # state (`dp_bias_antecedent_state.json`) tracks per-tick fc_l1-vs-obs
    # bias; gate fires when prev-24h regime-mean dp_bias < -1.5°F, adds
    # +2.0°F. Shadow-write unconditional. ENABLED=False; 7-day flip
    # gate. Runs AFTER dp_residual_persistence to compose on top.
    try:
        from .processors.dp_bias_persistence import stamp_dp_bias_persistence
        stamp_dp_bias_persistence(weather_data, get_client(), BUCKET)
    except Exception as e:
        logging.warning(f"  ⚠  dp bias persistence stamp failed: {redact_secrets(e)}")

    # ws bias-persistence gate — antecedent-based ws correction. Sibling
    # of dpbp. Fires when prev-24h regime-mean ws bias > +1.0 mph
    # (over-forecast direction only), subtracting -min(bias, ±3) from
    # hourly.wind_speed at leads >= 6 (wind_blend covers 0-3).
    # Stage 1 SHIP only for calm regime (ne_flow was Stage 1 SHIP by
    # numbers but recent-half had 0 fires; dropped). Shadow-write
    # unconditional. ENABLED=False; 7-day flip gate.
    try:
        from .processors.ws_bias_persistence import stamp_ws_bias_persistence
        stamp_ws_bias_persistence(weather_data, get_client(), BUCKET)
    except Exception as e:
        logging.warning(f"  ⚠  ws bias persistence stamp failed: {redact_secrets(e)}")

    # wd persistence gate — predicted-transition bypass of L1/L2 for wd.
    # Runs AFTER wind_blend (which produces L2 wind_direction) so wdp
    # overwrites the L2 blend where the gate fires; module preserves the
    # pre-gate array as hourly.wind_direction_pre_wd_gate.
    # v0.7.43 — per-lead runtime regime (derived.regime_runtime_by_lead), the
    # one label wdp, wdp_nbm, the selector and the blender all look up by.
    # Must run here: after decay_apply's *_post_l2 arrays, before wdp
    # overwrites wind_direction.
    try:
        from .processors.state_stamp import runtime_regime_by_lead
        runtime_regime_by_lead(weather_data)
    except Exception as e:
        logging.warning(f"  ⚠  runtime regime by lead failed: {redact_secrets(e)}")
    try:
        from .processors.wd_persistence_gate import stamp_wd_persistence_gate
        stamp_wd_persistence_gate(weather_data)
    except Exception as e:
        logging.warning(f"  ⚠  wd persistence gate stamp failed: {redact_secrets(e)}")

    # Applicability map — each correction module exposes describe_applicability()
    # returning a list of layer descriptors (schema in weather_collector/data/
    # applicability_map_schema.json). Collected here once per tick, after every
    # gate above has resolved its current state. The debug page reads this block
    # to render Section D (global) and per-layer filtered slices.
    try:
        from .processors.decay_apply import describe_applicability as _da_decay
        from .processors.solar_correction import describe_applicability as _da_solar
        from .processors.cove_correction import describe_applicability as _da_cove
        from .processors.cloud_saturation_correction import describe_applicability as _da_lc
        from .processors.confidence_layer import describe_applicability as _da_c1
        from .processors.ch_persistence_gate import describe_applicability as _da_chpg
        from .processors.cl_persistence_gate import describe_applicability as _da_clpg
        from .processors.wg_residual_persistence import describe_applicability as _da_wgrp
        from .processors.dp_residual_persistence import describe_applicability as _da_dprp
        from .processors.h_residual_persistence import describe_applicability as _da_hrp
        from .processors.dp_bias_persistence import describe_applicability as _da_dpbp
        from .processors.ws_bias_persistence import describe_applicability as _da_wsbp
        from .processors.wd_persistence_gate import describe_applicability as _da_wdpg
        from .processors.sr_sea_breeze_lsr_override import describe_applicability as _da_lsb
        # F7 (2026-08-21) — NBM cascade applicability descriptors.
        from .processors.l3_nbm import describe_applicability as _da_l3nbm
        from .processors.l4_nbm import describe_applicability as _da_l4nbm
        from .processors.l5_nbm import describe_applicability as _da_l5nbm
        from .processors.l6_nbm import describe_applicability as _da_l6nbm
        from .processors.skip_table_nbm import describe_applicability as _da_sknbm
        from .processors.l1_static_blend import describe_applicability as _da_l1b
        from .processors.terminal_static_blend import describe_applicability as _da_tb
        layers = []
        for fn in (_da_l1b, _da_tb, _da_decay, _da_solar, _da_lsb, _da_cove, _da_lc, _da_chpg, _da_clpg, _da_wgrp, _da_dprp, _da_hrp, _da_dpbp, _da_wsbp, _da_wdpg, _da_c1,
                   _da_l3nbm, _da_l4nbm, _da_l5nbm, _da_l6nbm, _da_sknbm):
            try:
                layers.extend(fn())
            except Exception as e:
                logging.warning(f"  ⚠  Applicability descriptor failed for {fn.__module__}: {redact_secrets(e)}")
        weather_data["applicability_map"] = {
            "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "layers": layers,
        }
    except Exception as e:
        logging.warning(f"  ⚠  Applicability map assembly failed: {redact_secrets(e)}")

    # FOUNDATIONAL: sync weather_data["current"] from corrected hourly[0].
    # Every "current conditions" card across the app reads current.*; the
    # contract is that those values are the L1→L4-corrected hourly[0]
    # values, not raw model or parallel GFS. Runs last so it sees the
    # output of every layer above. See processors/current_from_hourly.py
    # for the full design note.
    try:
        from .processors.current_from_hourly import sync_current_from_hourly_corrected
        sync_current_from_hourly_corrected(weather_data)
    except Exception as e:
        logging.warning(f"  ⚠  current sync from hourly[0] skipped: {redact_secrets(e)}")

    # Backtest snapshot: write raw L1 forecast arrays (now populated via
    # decay_apply's raw_* stamping) + per-station obs. Backtest framework
    # replays these to test alternative correction configs without waiting
    # for live data. Phase 1: write only; replay runner comes in phase 3.
    try:
        from .processors.backtest_snapshot import write_snapshot
        write_snapshot(weather_data)
    except Exception as e:
        logging.warning(f"  ⚠  Backtest snapshot failed: {redact_secrets(e)}")

    # v0.6.432 L1 router retired 2026-08-19 v0.6.437 — superseded by the
    # Phase 4 selector (l1_selector.py), which picks HRRR vs NBM per
    # (field, lead-band) argmin(MAE) on the same evidence, with wider
    # scope (5 fields including wg + h vs router's 3 t/ws/wd) and post-
    # cascade application (all corrections apply first, selector picks last).

    # Forecast snapshot — must run AFTER decay_apply so the snapshot has access
    # to per-layer intermediate arrays (corrected_*_post_l2, corrected_*_post_l3)
    # that decay_apply stamps as side effects. Legacy top-level keys in the
    # snapshot still equal the L2 (pre-decay) value so the Fitter's decay
    # calibration is unaffected by the timing change.
    from .processors.forecast_snapshot import append_forecast_snapshot
    # Phase 1 (2026-08-18) — load NBM point extract written hourly by the
    # nbm-ingester CF. Best-effort: if missing or stale, snapshot proceeds
    # without _raw_nbm stamps (selector will pick HRRR for those cells).
    try:
        nbm_extract = load_json("nbm_point_extract.json", default=None)
    except Exception:
        nbm_extract = None
    # v0.7.75 — ECMWF IFS hourly t/h (local time) for the 3-way field blend.
    # Only from a real ECMWF response; the GFS fallback carries no hourly.
    ecmwf_hourly = None
    try:
        if (fetched.sources.get("ecmwf_daily") or {}).get("model") == "ECMWF daily":
            _eh = (fetched.daily_data or {}).get("hourly") or {}
            _et, _eh_h, _ews = (_eh.get("temperature_2m") or []), (_eh.get("relative_humidity_2m") or []), (_eh.get("wind_speed_10m") or [])
            _esr = _eh.get("shortwave_radiation") or []
            _edp = _eh.get("dew_point_2m") or []
            ecmwf_hourly = {
                ts[:13]: {"t": _et[i] if i < len(_et) else None,
                          "h": _eh_h[i] if i < len(_eh_h) else None,
                          "ws": _ews[i] if i < len(_ews) else None,
                          "sr": _esr[i] if i < len(_esr) else None,
                          "dp": _edp[i] if i < len(_edp) else None}
                for i, ts in enumerate(_eh.get("time") or [])
            } or None
    except Exception as e:
        logging.warning(f"  ⚠  ECMWF hourly unavailable: {redact_secrets(e)}")
    gem_t = None
    try:
        from .fetchers.open_meteo import fetch_gem_t
        gem_t = fetch_gem_t()   # v0.7.189 shadow GEM temperature (never served)
    except Exception as e:  # noqa: BLE001
        logging.warning(f"  ⚠  GEM t unavailable: {redact_secrets(e)}")
    ens_pp = None
    try:
        from .fetchers.open_meteo import fetch_ensemble_pp
        ens_pp = fetch_ensemble_pp()   # v0.7.188 shadow rain probability (never served)
    except Exception as e:  # noqa: BLE001
        logging.warning(f"  ⚠  ensemble pp unavailable: {redact_secrets(e)}")
    try:
        append_forecast_snapshot(
            weather_data.get("hourly", {}),
            ecmwf_hourly=ecmwf_hourly,
            ens_pp=ens_pp,
            gem_t=gem_t,
            derived=weather_data.get("derived", {}),
            nws_gridpoints=weather_data.get("nws_gridpoints"),
            nbm_extract=nbm_extract,
            current=weather_data.get("current"),
            hyperlocal=weather_data.get("hyperlocal"),
            cross_run_spread=weather_data.get("cross_run_spread"),
        )
    except Exception as e:
        logging.warning(f"  ⚠  Forecast snapshot failed: {redact_secrets(e)}")

    # Per-station uptime tracking (v0.6.30). Records success/fail for every
    # station we attempt this tick into a rolling 7d log; stamps the per-station
    # uptime % summary into hyperlocal so the debug page can render it without
    # a second GCS fetch.
    try:
        from .processors.station_uptime import update_station_uptime
        from .fetchers.wu_scraper_realtime import STATIONS as WU_STATIONS
        from .fetchers.tempest import TEMPEST_STATIONS as TP_STATIONS
        attempted_wu = list(WU_STATIONS)
        attempted_tp = [s["id"] for s in TP_STATIONS]
        uptime_summary = update_station_uptime(weather_data, attempted_wu, attempted_tp)
        if uptime_summary:
            weather_data.setdefault("hyperlocal", {})["station_uptime"] = uptime_summary
    except Exception as e:
        logging.warning(f"  ⚠  Station uptime update failed: {redact_secrets(e)}")

    # Match past forecast snapshots against observed hours and log the errors
    # (feeds the per-field decay-curve fitter). Non-essential to the main
    # payload — log and continue on failure.
    t0 = time.time()
    try:
        update_forecast_error_log()
        logging.info(f"  ⏱  Forecast error log: {time.time() - t0:.1f}s")
    except Exception as e:
        logging.warning(f"  ⚠  Forecast error log update failed: {redact_secrets(e)}")
    forecast_log_store.reset()   # last reader done; free the ~1.5 GB parse before the rest of the tick
    _release_freed_heap()

    # Apply stale fallbacks for any source that failed this run
    stale_sources = apply_stale_fallbacks(weather_data, prev_weather_data, fetched.failed_fetches)
    if stale_sources:
        weather_data["stale_sources"] = stale_sources
        logging.warning(f"  ⚠  Stale sources in this payload: {stale_sources}")
    else:
        weather_data.pop("stale_sources", None)

    # Re-derive the moisture quadruple from whatever T + T_d are in hourly now.
    # If hourly came from this run, decay_apply already did this; if it came
    # from the stale cache, this run's call is what keeps (T, T_d, RH, AH)
    # internally consistent. Idempotent — safe to always call.
    recompute_derived_moisture_arrays(weather_data)

    # Final sync of current.* from the FINAL hourly[0]. The earlier sync (above) runs before later
    # steps rewrite hourly arrays (11-25: current.cloud_cover 10 "Clear" while the served
    # hourly.cloud_cover[0] was 41). Idempotent; the contract is current == final corrected hourly[0].
    try:
        from .processors.current_from_hourly import sync_current_from_hourly_corrected
        sync_current_from_hourly_corrected(weather_data)
    except Exception as e:
        logging.warning(f"  ⚠  final current sync skipped: {redact_secrets(e)}")

    # v0.7.205: card today/tomorrow numbers + overnight lows from the FINAL hourly (after the snapshot write-back), then log.
    try:
        from .processors import multiday as _multiday
        _multiday.finalize(weather_data, fetched.hourly_7day_data, weather_data.get("nws_gridpoints"))
    except Exception as e:  # noqa: BLE001
        logging.warning(f"  ⚠  multiday finalize failed: {redact_secrets(e)}")

    # AI briefing: last, so its headline is written from, and validated against, the final payload.
    apply_briefing_to_weather_data(weather_data)

    # Upload weather data to GCS
    _release_freed_heap()
    upload_json(weather_data, WEATHER_DATA_GCS_PATH, "weather_data.json")

    # Flush gate-firing records buffered by decay_apply / etc. this tick.
    # Fail-safe: any exception logs + drops the buffer, does not affect the
    # already-published weather_data.
    try:
        from .processors.gate_firing_log import flush_to_gcs as flush_gate_firings
        flush_gate_firings()
    except Exception as e:
        logging.warning(f"  ⚠  Gate-firing log flush failed: {redact_secrets(e)}")

    # Fit per-field per-lead_h decay corrections twice daily at the X:07 tick
    # (03:07 EDT post-overnight + 15:07 EDT mid-afternoon). Dropped from 4×/day
    # in v0.6.47 — the active build phase is over (L2 lead-decay shipped, L3/L4
    # whitelist settled) and per-tick GCS cost was visible in the bill.
    # Also prunes forecast_error_log.jsonl to RETENTION_DAYS and resets the GCS
    # compose component count back to 1.
    now_local = datetime.now(pytz.timezone("America/New_York"))
    if now_local.hour in (3, 15) and now_local.minute < 10:
        t0 = time.time()
        try:
            fit_decay_corrections()
            logging.info(f"  ⏱  Decay fit: {time.time() - t0:.1f}s")
        except Exception as e:
            logging.warning(f"  ⚠  Decay fit failed: {redact_secrets(e)}")

    _rss_end = _rss_mib()
    print(f"MEMPROBE end_rss_mib={_rss_end:.1f} delta_mib={_rss_end - _rss_start:+.1f} elapsed_s={time.time() - total_t0:.1f}", flush=True)

    logging.info("\n" + "=" * 60)
    logging.info(f"✓ Update complete - {datetime.now().strftime('%Y-%m-%d %H:%M:%S')} ({time.time() - total_t0:.1f}s total)")
    logging.info("=" * 60 + "\n")


# Cloud Function entry point
def run(request):
    """HTTP entry point for Cloud Functions.

    `?fit=1` short-circuits the normal collector run and triggers the
    Decay-Fitter once. Used to force a Fitter rebuild outside the normal
    03:07 / 15:07 EDT windows when we need fresh per_layer_mae numbers
    (e.g. after an L6 implementation fix).
    """
    if request is not None and hasattr(request, "args"):
        if request.args.get("fit") == "1":
            t0 = time.time()
            try:
                fit_decay_corrections()
                return (f"Fitter ran in {time.time() - t0:.1f}s", 200)
            except Exception as e:
                logging.warning(f"  ⚠  Manual fit failed: {redact_secrets(e)}")
                return (f"Fitter failed: {e}", 500)
    try:
        main()
        return ("OK", 200)
    except Exception as e:
        logging.info(f"ERROR: {redact_secrets(e)}")
        traceback.print_exc()
        return (f"ERROR: {redact_secrets(e)}", 500)


if __name__ == "__main__":
    main()
