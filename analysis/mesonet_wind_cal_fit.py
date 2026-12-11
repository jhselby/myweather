"""Daily fit of the Mesonet wind calibration (v0.7.195): per-station speed gain, gust gain and direction turn against URMA.

Backyard anemometers read 0.1-0.8x of open-air wind, and several Tempest units are mounted rotated by 35-150 degrees
(analysis/mesonet_validation.py wind_gain / wind_direction, 11-08..12-11: published ws 4.7 mph low, direction 34 deg off URMA;
per-station scale and turn fitted on other days cut that to 1.9 mph and 12 deg). Per station, over the last WIN_DAYS days:
    speed_gain = median(station ws / URMA 10 m wind)      over hours with URMA wind >= 5 mph
    gust_gain  = median(station gust / URMA 10 m gust)    over hours with URMA gust >= 8 mph
    dir_offset = median(station dir - URMA dir), signed    over hours with URMA wind >= 8 mph and station ws >= 2
Stations with speed_gain < MIN_GAIN carry no wind signal and are dropped; direction is used only where the offset is steady
(residual IQR <= DIR_IQR_MAX). Writes weather_collector/data/mesonet_wind_cal_curated.json (the refitter publishes it to runtime_tables/).
    PYTHONPATH=. .venv/bin/python -m analysis.mesonet_wind_cal_fit
"""
import json
import statistics as st
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

OUT_PATH = ROOT / "weather_collector" / "data" / "mesonet_wind_cal_curated.json"
WIN_DAYS = 21
MIN_N = 30
MIN_GAIN = 0.15
SPEED_URMA_MIN = 5.0
GUST_URMA_MIN = 8.0
DIR_URMA_MIN = 8.0
DIR_WS_MIN = 2.0
DIR_IQR_MAX = 90.0
HOUR_TOL_MIN = 15


def _cd(a, b):
    return (a - b + 180) % 360 - 180


def build(days_docs, urma_ws, urma_gust, urma_dir):
    """days_docs {day: archive doc}; urma_* {'YYYY-MM-DDTHH': value}. Returns the table dict (without fitted_at)."""
    sp, gu, dr = {}, {}, {}
    names, rows = {}, 0
    for doc in days_docs.values():
        for sid, m in (doc.get("stations") or {}).items():
            names[sid] = m.get("station_name")
        for t in doc.get("ticks", []):
            ts = datetime.strptime(t["ts"], "%Y-%m-%dT%H:%MZ").replace(tzinfo=timezone.utc)
            h = ts.replace(minute=0) + timedelta(hours=1 if ts.minute >= 60 - HOUR_TOL_MIN else 0)
            if abs((ts - h).total_seconds()) > HOUR_TOL_MIN * 60:
                continue
            k = h.strftime("%Y-%m-%dT%H")
            uw, ug, ud = urma_ws.get(k), urma_gust.get(k), urma_dir.get(k)
            for sid, r in (t.get("readings") or {}).items():
                if not r.get("valid") or (r.get("age_min") or 0) > 15:
                    continue
                ws, wg, wd = r.get("ws"), r.get("wg"), r.get("wd")
                if ws is not None and uw is not None and uw >= SPEED_URMA_MIN:
                    sp.setdefault(sid, []).append(ws / uw); rows += 1
                if wg is not None and ug is not None and ug >= GUST_URMA_MIN:
                    gu.setdefault(sid, []).append(wg / ug)
                if wd is not None and ws is not None and ws >= DIR_WS_MIN and uw is not None and uw >= DIR_URMA_MIN and ud is not None:
                    dr.setdefault(sid, []).append(_cd(wd, ud))
    stations = {}
    for sid, v in sp.items():
        if len(v) < MIN_N:
            continue
        g = st.median(v)
        if g < MIN_GAIN:
            continue
        e = {"name": names.get(sid), "speed_gain": round(g, 3), "n_speed": len(v)}
        if len(gu.get(sid, ())) >= MIN_N and st.median(gu[sid]) >= MIN_GAIN:
            e["gust_gain"] = round(st.median(gu[sid]), 3)
        d = dr.get(sid, [])
        if len(d) >= MIN_N:
            off = st.median(d)
            q = st.quantiles([_cd(x, off) for x in d], n=4)
            e.update({"dir_offset": round(off, 1), "dir_iqr": round(q[2] - q[0], 1), "n_dir": len(d), "dir_ok": (q[2] - q[0]) <= DIR_IQR_MAX})
        stations[sid] = e
    return {"window_days": WIN_DAYS, "n_rows_kept": rows, "stations": stations}


def fit():
    from analysis import urma_blend_table_fit as u
    from weather_collector.gcs_io import load_json
    now = datetime.now(timezone.utc)
    docs = {}
    for i in range(WIN_DAYS + 1):
        day = (now - timedelta(days=i)).strftime("%Y-%m-%d")
        d = load_json(f"station_readings/{day}.json", default=None) or {}
        if d.get("ticks"):
            docs[day] = d
    out = build(docs, u.load_wind("WIND"), u.load_wind("GUST"), u.load_wdir())
    out["fitted_at"] = now.strftime("%Y-%m-%dT%H:%M")
    out["days"] = [min(docs), max(docs)] if docs else None
    out["notes"] = ("Per-station speed gain, gust gain and direction turn vs URMA 10 m wind (LIVE since v0.7.195; the old octant-max "
                    "aggregation is kept as current.wind_*_legacy). Kill switch serve_wind_cal in urma_blend_serve.json.")
    with open(OUT_PATH, "w") as f:
        json.dump(out, f, indent=2)
    for sid, e in sorted(out["stations"].items(), key=lambda kv: kv[1]["speed_gain"]):
        print(f"  {e.get('name') or sid:28} gain {e['speed_gain']:.2f} gust {e.get('gust_gain', '-')} dir {e.get('dir_offset', '-')} "
              f"{'ok' if e.get('dir_ok') else 'dir-dropped' if 'dir_ok' in e else ''}")
    print(f"  {len(out['stations'])} stations, {out['n_rows_kept']} rows, wrote {OUT_PATH}")
    return out


if __name__ == "__main__":
    fit()
