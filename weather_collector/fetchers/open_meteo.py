"""
Fetch weather data from Open-Meteo API (GFS, HRRR, ECMWF models)
"""
import requests

from ..config import (
    LAT, LON, OM_BASE_URL, OM_UNITS, HEADERS_DEFAULT,
    HRRR_HOURLY_VARS, GFS_ADDITIONAL_HOURLY_VARS, CURRENT_VARS, DAILY_VARS
)
from ..utils import iso_utc_now, redact_secrets
import logging




def _om_get(params, label):
    """GET from Open-Meteo with standard error handling."""
    meta = {"status": "error", "updated_at": iso_utc_now(), "error": None, "model": label}
    try:
        r = requests.get(OM_BASE_URL, params=params, headers=HEADERS_DEFAULT, timeout=30)
        if r.status_code >= 400:   # keep the provider's stated reason (which limit a 429 hit)
            raise ValueError(f"HTTP {r.status_code}: {r.text[:200]}")
        data = r.json()
        if data.get("error"):
            raise ValueError(data.get("reason", str(data["error"])))
        meta["status"] = "ok"
        logging.info(f"  ✓ {label}")
        return data, meta
    except Exception as e:
        meta["error"] = redact_secrets(e)
        logging.error(f"  ✗ {label}: {redact_secrets(e)}")
        return None, meta


def fetch_current_gfs():
    """Fetch current conditions from GFS."""
    logging.info("📡 Fetching current conditions (GFS)...")
    params = {
        "latitude": LAT,
        "longitude": LON,
        "current": ",".join(CURRENT_VARS),
        **OM_UNITS,
    }
    return _om_get(params, "GFS current")


def fetch_hourly_hrrr():
    """Fetch 48h hourly forecast from HRRR, fallback to GFS."""
    logging.info("📡 Fetching 48h hourly (HRRR)...")
    hrrr_hourly = ",".join(HRRR_HOURLY_VARS)
    params = {
        "latitude": LAT,
        "longitude": LON,
        "hourly": hrrr_hourly,
        "forecast_hours": 48,
        "past_hours": 0,
        **OM_UNITS,
    }
    data, meta = _om_get(params, "HRRR hourly")
    if data is None:
        logging.warning("  ⚠️  HRRR unavailable — falling back to GFS seamless")
        gfs_hourly = ",".join(HRRR_HOURLY_VARS + GFS_ADDITIONAL_HOURLY_VARS)
        fb = {k: v for k, v in params.items() if k != "models"}
        fb["hourly"] = gfs_hourly
        data, meta = _om_get(fb, "GFS seamless (HRRR fallback)")
    return data, meta


def fetch_daily_ecmwf():
    """Fetch 10-day daily forecast from ECMWF, fallback to GFS."""
    logging.info("📡 Fetching 10-day daily (ECMWF)...")
    params = {
        "latitude": LAT,
        "longitude": LON,
        "daily": ",".join(DAILY_VARS),
        # v0.7.75 — hourly t/h ride the same call as the third input of the
        # field-level terminal blend (terminal_static_blend.field_weight3).
        "hourly": "temperature_2m,relative_humidity_2m,wind_speed_10m,wind_direction_10m,shortwave_radiation,dew_point_2m,precipitation,wind_gusts_10m",
        "models": "ecmwf_ifs025",
        "forecast_days": 10,
        **OM_UNITS,
    }
    data, meta = _om_get(params, "ECMWF daily")
    if data is None:
        logging.warning("  ⚠️  ECMWF unavailable — falling back to GFS seamless")
        # No hourly on the fallback: GFS hourly must never be stamped as ECMWF.
        fb = {k: v for k, v in params.items() if k not in ("models", "hourly")}
        logging.warning("  ⏳ Attempting GFS fallback...")
        data, meta = _om_get(fb, "GFS seamless (ECMWF fallback)")
        if data is None:
            logging.error("  ✗ GFS fallback also failed - no daily forecast available")
    return data, meta

def fetch_gem_t():
    """v0.7.189 SHADOW: Environment Canada GEM (gem_seamless) hourly 2 m temperature, {'YYYY-MM-DDTHH' local: F}.
    Candidate fourth input of the t blend (analysis/urma_blend_models: GEM adds +1.2..1.9 pts to B3, intervals span 0).
    Best-effort, one call, no retry, None on any failure. Never served."""
    params = {"latitude": LAT, "longitude": LON, "hourly": "temperature_2m", "models": "gem_seamless",
              "forecast_hours": 48, "past_hours": 0, **OM_UNITS}
    data, _meta = _om_get(params, "GEM hourly")
    try:
        h = (data or {}).get("hourly") or {}
        out = {ts[:13]: float(v) for ts, v in zip(h.get("time") or [], h.get("temperature_2m") or []) if v is not None}
        return out or None
    except Exception as e:  # noqa: BLE001
        logging.warning(f"  ⚠  GEM t unavailable: {redact_secrets(e)}")
        return None


ENS_WET_IN = 0.01   # a member is "wet" in an hour at >= 0.01 in (0.254 mm), the radar truth threshold


def fetch_ensemble_pp():
    """v0.7.188 SHADOW: ensemble rain probability per local hour, {'YYYY-MM-DDTHH': {'ens_e': %, 'ens_g': %, 'ens': %}}.
    Share of ECMWF IFS (51) and GEFS (31) members with >= 0.01 in that hour; 'ens' pools every member. Best-effort: one call,
    no retry, returns None on any failure (the snapshot just carries no pp_ens). Never served."""
    params = {
        "latitude": LAT, "longitude": LON, "hourly": "precipitation",
        "models": "ecmwf_ifs025,gfs025", "forecast_days": 3, **OM_UNITS,
    }
    try:
        r = requests.get("https://ensemble-api.open-meteo.com/v1/ensemble", params=params, headers=HEADERS_DEFAULT, timeout=20)
        r.raise_for_status()
        h = r.json()["hourly"]
        times = h["time"]
        groups = {"ens_e": [], "ens_g": []}
        for k, v in h.items():
            if "_member" in k or k.startswith("precipitation_member"):
                if "ecmwf" in k:
                    groups["ens_e"].append(v)
                elif "gefs" in k or "gfs" in k:
                    groups["ens_g"].append(v)
        if not groups["ens_e"] and not groups["ens_g"]:
            return None
        out = {}
        for i, ts in enumerate(times):
            row, wet, n = {}, 0, 0
            for g, members in groups.items():
                vals = [m[i] for m in members if i < len(m) and m[i] is not None]
                if vals:
                    w = sum(1 for x in vals if x >= ENS_WET_IN)
                    row[g] = round(100.0 * w / len(vals), 1)
                    wet += w; n += len(vals)
            if n:
                row["ens"] = round(100.0 * wet / n, 1)
                out[ts[:13]] = row
        return out or None
    except Exception as e:  # noqa: BLE001
        logging.warning(f"  ⚠  ensemble pp unavailable: {redact_secrets(e)}")
        return None


def fetch_directional_clouds(lat, lon, bearing_deg, distances_miles, skip_retry=False):
    """
    Fetch cloud cover at multiple points along a bearing.
    distances_miles: list of distances (e.g., [10, 25, 50])
    skip_retry: if True, don't retry on timeout (used for warmup calls)
    Returns: dict with cloud data at each distance
    """
    from ..config import OM_BASE_URL, OM_UNITS, HEADERS_DEFAULT
    from ..processors.sunset_directional import calculate_offset_lat_lon
    from ..utils import iso_utc_now
    import requests
    import time
    from concurrent.futures import ThreadPoolExecutor, as_completed
    
    logging.info(f"  📡 Fetching clouds at {bearing_deg}° bearing: {distances_miles} miles...")
    
    def fetch_one(dist):
        new_lat, new_lon = calculate_offset_lat_lon(lat, lon, bearing_deg, dist)
        params = {
            "latitude": new_lat,
            "longitude": new_lon,
            "hourly": "cloud_cover_low,cloud_cover_mid,cloud_cover_high,relative_humidity_2m,total_column_integrated_water_vapour",
            "forecast_days": 5,
            **OM_UNITS,
        }
        max_attempts = 1 if skip_retry else 2
        for attempt in range(max_attempts):
            try:
                r = requests.get(OM_BASE_URL, params=params, headers=HEADERS_DEFAULT, timeout=10)
                r.raise_for_status()
                data = r.json()
                if data.get("hourly"):
                    logging.info(f"    ✓ {dist}mi ({new_lat}, {new_lon})")
                    return f"{dist}mi", {
                        "latitude": new_lat,
                        "longitude": new_lon,
                        "times": data["hourly"].get("time", []),
                        "cloud_low": data["hourly"].get("cloud_cover_low", []),
                        "cloud_mid": data["hourly"].get("cloud_cover_mid", []),
                        "cloud_high": data["hourly"].get("cloud_cover_high", []),
                        "humidity": data["hourly"].get("relative_humidity_2m", []),
                        "precip_water_mm": data["hourly"].get("total_column_integrated_water_vapour", []),
                    }
                else:
                    logging.error(f"    ✗ {dist}mi - no data")
                    return f"{dist}mi", None
            except requests.exceptions.HTTPError as e:
                # v0.7.101: the 3 ring points fire in parallel and Open-Meteo answers 429
                # (per-minute burst limit) a few dozen times a day; one paced retry clears it.
                if getattr(e.response, "status_code", None) == 429 and attempt == 0 and not skip_retry:
                    logging.warning(f"    ⚠️ {dist}mi - 429, retrying in {2 + dist / 25:.0f}s...")
                    time.sleep(2 + dist / 25)
                    continue
                logging.error(f"    ✗ {dist}mi - {redact_secrets(e)}")
                return f"{dist}mi", None
            except requests.exceptions.Timeout:
                if attempt == 0 and not skip_retry:
                    logging.warning(f"    ⚠️ {dist}mi - timeout, retrying in 1s...")
                    time.sleep(1)
                else:
                    label = "(warmup)" if skip_retry else "after retry"
                    logging.error(f"    ✗ {dist}mi - timeout {label}")
                    return f"{dist}mi", None
            except Exception as e:
                logging.error(f"    ✗ {dist}mi - {redact_secrets(e)}")
                return f"{dist}mi", None
        return f"{dist}mi", None
    
    results = {}
    with ThreadPoolExecutor(max_workers=len(distances_miles)) as executor:
        futures = {executor.submit(fetch_one, d): d for d in distances_miles}
        for future in as_completed(futures):
            key, val = future.result()
            results[key] = val
    
    return results


def fetch_hourly_gfs_7day():
    """Fetch 7-day hourly forecast from GFS for detailed forecast text.

    Must specify models=gfs_seamless explicitly. Without it, Open-Meteo's
    default is "best available," which is HRRR for the first 48 hours.
    For the forecast text that's fine (HRRR + GFS day 3-7 is what we want
    visually), but for R4 (HRRR vs GFS spread) we need actual GFS in the
    0-48h window so the comparison is meaningful.
    """
    logging.info("📡 Fetching 7-day hourly (GFS)...")
    gfs_hourly = ",".join(HRRR_HOURLY_VARS + GFS_ADDITIONAL_HOURLY_VARS)
    params = {
        "latitude": LAT,
        "longitude": LON,
        "hourly": gfs_hourly,
        "forecast_days": 7,
        "models": "gfs_seamless",
        **OM_UNITS,
    }
    return _om_get(params, "GFS 7-day hourly")


def fetch_hrrr_daily_temps():
    """Fetch today's full hourly temps (past+forward) for daily high/low computation."""
    logging.info("📡 Fetching HRRR daily temps (past+forward)...")
    params = {
        "latitude": LAT,
        "longitude": LON,
        "hourly": "temperature_2m",
        "forecast_hours": 48,
        "past_hours": 24,
        **OM_UNITS,
    }
    data, meta = _om_get(params, "HRRR daily temps")
    return data, meta
