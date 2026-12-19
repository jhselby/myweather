"""Calibrated Mesonet wind (v0.7.195, LIVE): per-station scale and turn learned against URMA.

Backyard Tempest anemometers read 0.1-0.8x of open-air wind and several units are mounted rotated by 35-150 degrees, so the old
octant-max aggregation read ~4.7 mph low and its direction sat ~34 degrees from URMA in open air. The table
(analysis/mesonet_wind_cal_fit.py, refit daily by myweather-refitter) gives each station a speed gain, a gust gain and a direction
turn. Calibrated speed/gust = median over stations of reading / gain; direction = speed-weighted vector mean of (direction - turn).
Leave-one-day-out on 11-08..12-11: speed MAE 4.67 -> 1.9 mph, direction 34 -> 12 degrees.

wind_blend.select_observed_wind keeps the old values as current.wind_speed_legacy / wind_gusts_legacy / wind_direction_legacy and
serves the calibrated ones when serve_wind_cal is true (urma_blend_serve.json; absent = old behaviour). Fails closed: no fresh
table or fewer than MIN_STATIONS stations -> nothing changes.
"""
import logging
import math
import statistics
from datetime import datetime, timezone
from pathlib import Path

TABLE_NAME = "mesonet_wind_cal_curated.json"
TABLE_PATH = Path(__file__).resolve().parent.parent / "data" / TABLE_NAME
STALE_DAYS = 4
MIN_STATIONS = 5
MIN_DIR_STATIONS = 3
DIR_WS_MIN = 2.0


def validate_table(doc):
    try:
        stations = doc["stations"]
    except (KeyError, TypeError):
        return "missing stations"
    if not isinstance(stations, dict) or len(stations) < MIN_STATIONS:
        return f"fewer than {MIN_STATIONS} stations"
    for sid, e in stations.items():
        g = (e or {}).get("speed_gain")
        if not isinstance(g, (int, float)) or not 0.1 <= g <= 3.0:
            return f"{sid}: speed_gain out of range"
        gg = e.get("gust_gain")
        if gg is not None and not (isinstance(gg, (int, float)) and 0.1 <= gg <= 3.0):
            return f"{sid}: gust_gain out of range"
        do = e.get("dir_offset")
        if do is not None and not (isinstance(do, (int, float)) and -180 <= do <= 180):
            return f"{sid}: dir_offset out of range"
    return None


def _fresh(doc, now):
    try:
        t = datetime.strptime(doc["fitted_at"][:16], "%Y-%m-%dT%H:%M").replace(tzinfo=timezone.utc)
    except (KeyError, ValueError, TypeError):
        return False
    return (now - t).days <= STALE_DAYS


def serving():
    """True when the calibrated wind replaces the observed wind. Fails closed (False)."""
    try:
        from .. import runtime_tables
        from . import urma_blend_shadow as u
        doc = runtime_tables.get(u.SERVE_TABLE, u.SERVE_PATH, u._valid_serve)
    except Exception as e:  # noqa: BLE001
        logging.warning(f"  ⚠  wind_cal: serve switch unreadable ({e}); not serving calibrated wind")
        return False
    return bool(doc and doc.get("serve_wind_cal") is True)


def serving_speed():
    """True when the calibrated speed (not just gust and direction) is served. serve_wind_cal_speed absent = follows serve_wind_cal.
    12-19 read: speed -16.5% [-40.4,+3.8] 2/7 d vs URMA while gust and direction win, so speed can be switched back to legacy alone."""
    try:
        from .. import runtime_tables
        from . import urma_blend_shadow as u
        doc = runtime_tables.get(u.SERVE_TABLE, u.SERVE_PATH, u._valid_serve)
    except Exception:  # noqa: BLE001
        return False
    return bool(doc and doc.get("serve_wind_cal") is True and doc.get("serve_wind_cal_speed") is not False)


def calibrate(tempest_data, doc):
    """{speed, gust, direction, n, n_dir} from fresh valid Tempest stations in `doc`, or None."""
    spd, gst, dirs = [], [], []
    for tb in (tempest_data or {}).get("stations", []):
        e = (doc.get("stations") or {}).get(str(tb.get("station_id")))
        if not e or not tb.get("valid") or (tb.get("age_minutes") or 0) > 15:
            continue
        ws, wg, wd = tb.get("wind_avg_mph"), tb.get("wind_gust_mph"), tb.get("wind_direction")
        if ws is None:
            continue
        spd.append(ws / e["speed_gain"])
        if wg is not None and e.get("gust_gain"):
            gst.append(wg / e["gust_gain"])
        if wd is not None and e.get("dir_ok") and ws >= DIR_WS_MIN and e.get("dir_offset") is not None:
            dirs.append((ws, (float(wd) - e["dir_offset"]) % 360))
    if len(spd) < MIN_STATIONS:
        return None
    out = {"speed": round(statistics.median(spd), 1), "gust": round(statistics.median(gst), 1) if len(gst) >= MIN_STATIONS else None,
           "direction": None, "n": len(spd), "n_dir": len(dirs)}
    if len(dirs) >= MIN_DIR_STATIONS:
        x = sum(w * math.sin(math.radians(a)) for w, a in dirs)
        y = sum(w * math.cos(math.radians(a)) for w, a in dirs)
        if abs(x) > 1e-9 or abs(y) > 1e-9:
            out["direction"] = round(math.degrees(math.atan2(x, y)) % 360, 1)
    return out


def get_calibration(tempest_data, now_utc=None):
    """Calibrated wind from the live table, or None (never raises)."""
    try:
        from .. import runtime_tables
        doc = runtime_tables.get(TABLE_NAME, TABLE_PATH, validate_table)
        if not doc or not _fresh(doc, now_utc or datetime.now(timezone.utc)):
            return None
        return calibrate(tempest_data, doc)
    except Exception as e:  # noqa: BLE001
        logging.warning(f"  ⚠  wind_cal: unavailable ({e})")
        return None
