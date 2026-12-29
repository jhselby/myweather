"""
Daily temperature extremes + current observation logging.

Today's high/low merge observed corrected temps (so far) with the remaining
hourly forecast. Yesterday is observation-only (high temp, total precip,
peak gust). Tomorrow is forecast-only. Also logs the current 10-minute
snapshot to the rolling 24h obs log and writes the 48h forecast snapshot
to the 14-day history log.
"""
from datetime import datetime, timedelta

import pytz

# forecast_snapshot moved out of compute_daily_extremes (v0.6.25b) — it now
# runs AFTER decay_apply in collector.py so the snapshot can capture all four
# per-layer forecast values (raw, +L2, +L3, +L4). Legacy top-level keys (t, h,
# etc.) in the snapshot still equal the pre-decay L2 value so the Fitter's
# decay-correction calibration is unchanged.
from .obs_log import update_obs_temp_log


TZ = pytz.timezone("America/New_York")


def _tempest_precip_rates_in_hr(weather_data):
    """Fresh valid Tempest stations' precip rate in in/hr (the Tempest field is a
    1-minute accumulation, so x60). Empty list when none report."""
    rates = []
    for st in ((weather_data.get("tempest") or {}).get("stations") or []):
        if (st.get("valid") is not False and st.get("precip_rate_in") is not None
                and not ((st.get("age_minutes") or 0) > 10)):
            rates.append(st["precip_rate_in"] * 60)
    return rates


def _tempest_accum_1h_in(weather_data):
    """Fresh valid Tempest stations' rain over the past hour, inches (precip_accum_last_1hr).
    Read at the :07 tick it covers ~the hour ending at the valid hour, the same window the
    hourly forecast (precipitation, precipitation_probability) describes."""
    out = []
    for st in ((weather_data.get("tempest") or {}).get("stations") or []):
        if (st.get("valid") is not False and st.get("precip_accum_1hr_in") is not None
                and not ((st.get("age_minutes") or 0) > 10)):
            out.append(st["precip_accum_1hr_in"])
    return out


def hour_rain_in(weather_data):
    """v0.7.124 rain truth for pp (occurrence) and pa (amount): past-hour accumulation, wet when
    >= 3 stations and >= 25% of reporters are wet, value = median wet accumulation; 0.0 dry;
    None with < 3 reporting. The old truth was the instantaneous rate at the tick (pp) and the
    max instantaneous rate over stations (pa): it missed rain outside minute :07, so served pp
    looked ~2x overconfident (60-80% forecasts verified 26% vs 70% on hour totals, 11-08..11-20)."""
    acc = _tempest_accum_1h_in(weather_data)
    if len(acc) < 3:
        return None
    pos = sorted(a for a in acc if a > 0)
    if len(pos) >= 3 and len(pos) >= 0.25 * len(acc):
        return pos[len(pos) // 2]
    return 0.0


def _current_hour_precip_in(weather_data, current_hour_iso):
    """Observed precip rate from WU rain gauges (real), falling back to
    the forecast hourly precipitation array (already in inches — OM_UNITS
    requests precipitation_unit="inch"; a stale /25.4 here used to
    under-report the fallback 25×)."""
    hr = hour_rain_in(weather_data)
    if hr is not None:
        return hr
    wu_rate = weather_data.get("wu_stations", {}).get("precip_rate_in")
    if wu_rate is not None:
        return wu_rate
    # WU dead since 2026-10-21: use the Tempest network before the forecast
    # fallback, otherwise the observed precip is the model's own forecast.
    # Same wet rule as the app/briefing: >=3 wet stations and >=25% of those
    # reporting, then the median wet rate; otherwise dry (0.0).
    tp = _tempest_precip_rates_in_hr(weather_data)
    if len(tp) >= 3:
        pos = sorted(r for r in tp if r > 0)
        if len(pos) >= 3 and len(pos) >= 0.25 * len(tp):
            return pos[len(pos) // 2]
        return 0.0
    times = weather_data["hourly"].get("times", [])
    precip_in = weather_data["hourly"].get("precipitation", [])
    if current_hour_iso in times:
        i = times.index(current_hour_iso)
        if i < len(precip_in) and precip_in[i] is not None:
            return precip_in[i]
    return None


def _nearby_precip_today_in(weather_data):
    """Observed rain since local midnight: median of the daily totals reported
    by stations within 1.5 mi (WU rows no more than 10 min older than the
    newest WU report; Tempest valid and <=10 min old). None with <3 stations.
    Same station set as the app's observedPrecipDesc()."""
    near_mi = 1.5
    wu = []
    for st in ((weather_data.get("wu_stations") or {}).get("stations") or []):
        if st.get("precip_today_in") is None or st.get("distance_mi") is None or st["distance_mi"] > near_mi:
            continue
        try:
            ts = datetime.strptime(st.get("timestamp") or "", "%Y-%m-%d %H:%M:%S")
        except ValueError:
            continue
        wu.append((ts, st["precip_today_in"]))
    vals = []
    if wu:
        newest = max(ts for ts, _ in wu)
        vals = [v for ts, v in wu if (newest - ts).total_seconds() <= 600]
    for st in ((weather_data.get("tempest") or {}).get("stations") or []):
        if (st.get("valid") is not False and st.get("precip_accum_today_in") is not None
                and st.get("distance_mi") is not None and st["distance_mi"] <= near_mi
                and not ((st.get("age_minutes") or 0) > 10)):
            vals.append(st["precip_accum_today_in"])
    if len(vals) < 3:
        return None
    vals.sort()
    n = len(vals)
    return vals[n // 2] if n % 2 else (vals[n // 2 - 1] + vals[n // 2]) / 2


def _gather_current_observation(weather_data, current_hour_iso):
    """Collect the 9 fields update_obs_temp_log records each run."""
    hyp = weather_data.get("hyperlocal", {})
    cur = weather_data.get("current", {})
    der = weather_data.get("derived", {})
    kbos = weather_data.get("kbos") or {}
    kbvy = weather_data.get("kbvy") or {}
    tempest = weather_data.get("tempest") or {}
    # Cloud cover: blend KBVY (~2.5mi NW) and KBOS (~12mi S coastal) METAR sky
    # condition. KBVY is the closer source; KBOS adds a coastal cross-check.
    # Mean of the two when both present, single source when one is missing,
    # None when both are missing. No fallback to model value — that would feed
    # the Joiner forecast-vs-forecast pairs with zero error and pollute the
    # Fitter.
    def _blend(a, b):
        if a is None and b is None:
            return None
        if a is None:
            return b
        if b is None:
            return a
        return round((a + b) / 2)
    cloud_cover = _blend(kbvy.get("cloud_cover_pct"), kbos.get("cloud_cover_pct"))
    cloud_low   = _blend(kbvy.get("cloud_low_pct"),   kbos.get("cloud_low_pct"))
    cloud_mid   = _blend(kbvy.get("cloud_mid_pct"),   kbos.get("cloud_mid_pct"))
    cloud_high  = _blend(kbvy.get("cloud_high_pct"),  kbos.get("cloud_high_pct"))
    # Solar radiation: median across all valid Tempest stations (single shaded
    # station shouldn't drag the network observation down). None when no
    # daytime Tempest readings — Joiner will skip those hours rather than
    # feed it model values.
    sr_values = [s.get("solar_radiation_wm2") for s in (tempest.get("stations") or [])
                 if s.get("valid") and s.get("solar_radiation_wm2") is not None]
    if sr_values:
        sr_sorted = sorted(sr_values)
        n = len(sr_sorted)
        solar_wm2 = sr_sorted[n // 2] if n % 2 else (sr_sorted[n // 2 - 1] + sr_sorted[n // 2]) / 2
    else:
        solar_wm2 = None
    # Precip amount: prefer WU network precip_rate_in (instantaneous, in/hr).
    # Take the max across stations since rain is patchy and a single station
    # in the rain cell catches the event the model is trying to forecast.
    wu = weather_data.get("wu_stations") or {}
    pr_rates = [s.get("precip_rate_in") for s in (wu.get("stations") or [])
                if s.get("precip_rate_in") is not None]
    pr_rates = pr_rates + _tempest_precip_rates_in_hr(weather_data)
    precip_amount_in = hour_rain_in(weather_data)
    if precip_amount_in is None:   # < 3 Tempest reporting: old instantaneous-rate fallback
        precip_amount_in = max(pr_rates) if pr_rates else None
    return {
        "corrected_temp": hyp.get("corrected_temp"),
        "temp_stations": hyp.get("station_temp"),
        "humidity_stations": hyp.get("station_humidity"),
        "wind_stations": cur.get("wind_speed_stations"),
        "gust_stations": cur.get("wind_gusts_stations"),
        "model_t": hyp.get("model_temp"),
        "kalman_gain": hyp.get("kalman_gain"),
        "bias_std": hyp.get("bias_std"),
        "n_stations": hyp.get("stations_used"),
        "precip_in": _current_hour_precip_in(weather_data, current_hour_iso),
        "peak_gust_mph": hyp.get("corrected_wind_gusts") or cur.get("wind_gusts"),
        "wind_mph": hyp.get("corrected_wind_speed") or cur.get("wind_speed"),
        "wind_dir": cur.get("wind_direction"),
        "dew_point_f": hyp.get("corrected_dew_point") or der.get("corrected_dew_point"),
        "pressure_in": hyp.get("corrected_pressure_in"),
        "cloud_cover": cloud_cover,
        "solar_wm2": solar_wm2,
        "precip_amount_in": precip_amount_in,
        "cloud_low": cloud_low,
        "cloud_mid": cloud_mid,
        "cloud_high": cloud_high,
        "precip_today_in": _nearby_precip_today_in(weather_data),
        # Use the station-network–corrected humidity (matches how `corrected_temp`
        # is sourced two lines above). Storing raw model humidity here causes the
        # Joiner / Fitter to see the Kalman bias itself as "error," which makes
        # the Layer-3 decay correction effectively undo Layer 1 — see comment in
        # decay_apply.py and the May 31 evening session notes.
        "humidity": hyp.get("corrected_humidity") if hyp.get("corrected_humidity") is not None else cur.get("humidity"),
    }


def _extract_atmospheric_now(weather_data, current_hour_iso):
    """Pull freezing level, precip water, low cloud cover for the current hour."""
    hourly = weather_data["hourly"]
    times = hourly.get("times", [])
    if current_hour_iso not in times:
        return {}
    i = times.index(current_hour_iso)
    out = {}
    fl = hourly.get("freezing_level_ft", [])
    pw = hourly.get("precip_water_mm", [])
    ccl = hourly.get("cloud_cover_low", [])
    if i < len(fl) and fl[i] is not None:
        out["freezing_level_ft"] = round(fl[i])
    if i < len(pw) and pw[i] is not None:
        out["precip_water_mm"] = round(pw[i], 1)
    if i < len(ccl) and ccl[i] is not None:
        out["cloud_cover_low_pct"] = round(ccl[i])
    return out


def day_high(day, entries, times, temps, from_hour):
    """High for `day` ('YYYY-MM-DD'): max over 06-17 ET of the observed temps (log entries) and the forecast from `from_hour`
    ('YYYY-MM-DDTHH:00') on. v0.7.248: was the calendar-day max, so a mild midnight became the day's "high" (5 of 21 days,
    12-07..12-28; analysis/card_d01_replay: 06-17 MAE on URMA d0 0.95 vs 1.49, d1 1.54 vs 1.79). weather.gov and card days 2-9
    already use 06-17. No daytime value, or switch serve_card_day_high off: the calendar day."""
    pts = [(e.get("time") or "", e.get("temp")) for e in entries]
    pts += [(t, v) for t, v in zip(times, temps) if t[:16] >= from_hour]
    pts = [(t, v) for t, v in pts if v is not None and t.startswith(day)]
    daytime = [v for t, v in pts if "06" <= t[11:13] <= "17"]
    vals = daytime if daytime and _day_high_on() else [v for _, v in pts]
    return round(max(vals), 1) if vals else None


def _day_high_on():
    try:
        from .. import runtime_tables
        from .urma_blend_shadow import SERVE_PATH, SERVE_TABLE, _valid_serve
        doc = runtime_tables.get(SERVE_TABLE, SERVE_PATH, _valid_serve)
    except Exception:  # noqa: BLE001
        return False
    return bool(doc and doc.get("serve_card_day_high") is True)


def compute_daily_extremes(weather_data):
    """Log current snapshot + 48h forecast, then compute daily extremes.

    Mutates weather_data["derived"] with today_high/today_low,
    yesterday_high/yesterday_precip_in/yesterday_peak_gust,
    tomorrow_high/tomorrow_low, and the current-hour atmospheric fields.
    Attaches the rolling obs_temp_log to weather_data["obs_temp_log"].

    No-op if hourly is missing (obs log set to empty so the payload
    still has the key).
    """
    if "hourly" not in weather_data:
        weather_data["obs_temp_log"] = {"entries": []}
        return

    hourly = weather_data["hourly"]
    ct_times = hourly.get("times", [])
    ct_temps = hourly.get("corrected_temperature", [])

    now_local = datetime.now(TZ)
    today_str = now_local.strftime("%Y-%m-%d")
    yesterday_str = (now_local - timedelta(days=1)).strftime("%Y-%m-%d")
    tomorrow_str = (now_local + timedelta(days=1)).strftime("%Y-%m-%d")
    current_hour_iso = now_local.replace(minute=0, second=0, microsecond=0).strftime("%Y-%m-%dT%H:%M")

    # 1. Write current snapshot to GCS. Forecast snapshot moved to collector.py
    # (post-decay_apply) so it can capture all per-layer values.
    obs_values = _gather_current_observation(weather_data, current_hour_iso)
    obs_log = update_obs_temp_log(**obs_values)
    weather_data["obs_temp_log"] = obs_log
    entries = obs_log.get("entries", [])

    derived = weather_data.setdefault("derived", {})

    # 2. Today high/low: observed so far + remaining forecast hours
    obs_today = [e["temp"] for e in entries
                 if e.get("time", "").startswith(today_str) and e.get("temp") is not None]
    fc_today = [ct_temps[i] for i, t in enumerate(ct_times)
                if i < len(ct_temps) and ct_temps[i] is not None
                and t.startswith(today_str) and t >= current_hour_iso]
    today_series = obs_today + fc_today
    if today_series:
        derived["today_high"] = day_high(today_str, entries, ct_times, ct_temps, current_hour_iso)
        derived["today_low"] = round(min(today_series), 1)

    # 3. Yesterday: observation-only (the obs log is the only authoritative source)
    ye_entries = [e for e in entries if e.get("time", "").startswith(yesterday_str)]
    ye_temps = [e["temp"] for e in ye_entries if e.get("temp") is not None]
    if ye_temps:
        derived["yesterday_high"] = round(max(ye_temps), 1)
    # Station daily totals reset at local midnight; the max over the day is the
    # day's total. Skip entries before 00:30 (stations may not have reset yet).
    # Was sum(precip_in) over every 10-min entry: precip_in is a max-station
    # RATE in in/hr, so that summed ~6 hourly rates per hour (10-13: 7.05" vs
    # ~0.4" observed). No precip_today_in entries yet -> no value, not a guess.
    ye_precip = [e["precip_today_in"] for e in ye_entries
                 if e.get("precip_today_in") is not None and e.get("time", "")[11:16] >= "00:30"]
    if ye_precip:
        derived["yesterday_precip_in"] = round(max(ye_precip), 2)
    else:
        derived.pop("yesterday_precip_in", None)
    ye_gusts = [e["gust_mph"] for e in ye_entries if e.get("gust_mph") is not None]
    if ye_gusts:
        derived["yesterday_peak_gust"] = round(max(ye_gusts), 1)

    # 4. Atmospheric fields for current hour (freezing level, precip water, low cloud)
    derived.update(_extract_atmospheric_now(weather_data, current_hour_iso))

    # 5. Tomorrow: forecast-only
    fc_tomorrow = [ct_temps[i] for i, t in enumerate(ct_times)
                   if i < len(ct_temps) and ct_temps[i] is not None
                   and t.startswith(tomorrow_str)]
    if fc_tomorrow:
        derived["tomorrow_high"] = day_high(tomorrow_str, [], ct_times, ct_temps, current_hour_iso)
        derived["tomorrow_low"] = round(min(fc_tomorrow), 1)
