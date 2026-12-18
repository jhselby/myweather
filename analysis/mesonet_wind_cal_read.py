"""Since-change read of the Mesonet wind calibration (v0.7.195): logged calibrated wind vs the legacy octant-max wind, both scored
against URMA 10 m wind / gust / direction. Reads the station archive 'wind' block (station_readings/<day>.json ticks), which logs
served, legacy and cal values on every tick; the cal values come from the table as it stood that day (fitted on prior days), so this
is a forward test. Ticks within 15 min of the hour are matched to that URMA hour. Speed truth: URMA wind >= 5 mph; gust: URMA gust
>= 8 mph; direction: URMA wind >= 8 mph. Gain > 0 = calibrated is closer to URMA. Revert switch serve_wind_cal if lo < 0 on >= 7 d.
    PYTHONPATH=. .venv/bin/python -m analysis.mesonet_wind_cal_read [--record] [FIRST_DAY]
"""
import sys
from datetime import datetime, timedelta, timezone

from analysis import urma_blend_table_fit as u
from analysis.mesonet_wind_cal_fit import DIR_URMA_MIN, GUST_URMA_MIN, HOUR_TOL_MIN, SPEED_URMA_MIN, _cd
from analysis.ship_rule import day_block_gain, record
from weather_collector.gcs_io import load_json

FIRST_DAY = "2026-12-12"   # first full day after the 12-11 13:54Z deploy


def collect(first_day=FIRST_DAY):
    uw, ug, ud = u.load_wind("WIND"), u.load_wind("GUST"), u.load_wdir()
    acc = {"speed": {}, "gust": {}, "dir": {}}
    day = datetime.strptime(first_day, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    today = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    while day < today:
        ds = day.strftime("%Y-%m-%d")
        doc = load_json(f"station_readings/{ds}.json", default=None) or {}
        for t in doc.get("ticks", []):
            w = t.get("wind") or {}
            ts = datetime.strptime(t["ts"], "%Y-%m-%dT%H:%MZ").replace(tzinfo=timezone.utc)
            h = ts.replace(minute=0) + timedelta(hours=1 if ts.minute >= 60 - HOUR_TOL_MIN else 0)
            if abs((ts - h).total_seconds()) > HOUR_TOL_MIN * 60:
                continue
            k = h.strftime("%Y-%m-%dT%H")
            for kind, truth, lo, a, b, err in (
                    ("speed", uw.get(k), SPEED_URMA_MIN, w.get("wind_speed_legacy"), w.get("wind_speed_cal"), lambda p, y: abs(p - y)),
                    ("gust", ug.get(k), GUST_URMA_MIN, w.get("wind_gusts_legacy"), w.get("wind_gusts_cal"), lambda p, y: abs(p - y)),
                    ("dir", ud.get(k), None, w.get("wind_direction_legacy"), w.get("wind_direction_cal"), lambda p, y: abs(_cd(p, y)))):
                if None in (truth, a, b):
                    continue
                if kind == "dir" and (uw.get(k) is None or uw[k] < DIR_URMA_MIN):
                    continue
                if lo is not None and truth < lo:
                    continue
                r = acc[kind].setdefault(ds, [0.0, 0.0, 0])
                r[0] += err(a, truth); r[1] += err(b, truth); r[2] += 1
        day += timedelta(days=1)
    return acc


def main(argv):
    rec = "--record" in argv
    first = next((a for a in argv if a[:2] == "20"), FIRST_DAY)
    acc = collect(first)
    for kind, per in acc.items():
        if not per:
            print(f"{kind}: no rows")
            continue
        g = day_block_gain({d: (v[0], v[1], v[2]) for d, v in per.items()}, holdout_only=False)
        n = sum(v[2] for v in per.values())
        leg = sum(v[0] for v in per.values()) / n
        cal = sum(v[1] for v in per.values()) / n
        print(f"{kind:6} legacy MAE {leg:6.2f}  cal MAE {cal:6.2f}  gain {g['gain']:+.1f}% [{g['lo']:+.1f},{g['hi']:+.1f}]  {g['wins']}/{g['days']} d  n={n}")
        if rec:
            record("mesonet_wind_cal_read", f"station wind {kind}: cal vs legacy, URMA truth", g, False,
                   f"since {first}; legacy MAE {leg:.2f} cal MAE {cal:.2f}; revert serve_wind_cal if lo<0 on >=7 d")


if __name__ == "__main__":
    main(sys.argv[1:])
