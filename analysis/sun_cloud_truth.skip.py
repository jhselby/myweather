"""Cloud truth from sunlight (12-13): the Mesonet's Tempest solar sensors vs clear-sky sun, at the Cove, daylight hours.

Per 10-min tick: k = station GHI / clear-sky GHI (Haurwitz), taken as the upper quartile over valid stations (a shaded
sensor reads low, never high). Hourly k = mean of the hour's ticks, normalised so the 95th percentile of hourly k is 1.0
(sensor calibration). Cloud proxy = 100 * clip((1 - k) / 0.75, 0, 1) ** (1 / 3.4) (Kasten-Czeplak inverted).
Only hours with mean solar elevation >= MIN_ELEV_DEG. A ground view: what a person at the Cove sees (sun out or not).

Uses: referee between GOES (satellite, ~13 pts cloudier than URMA) and URMA TCDC, then score cc forecasts on it.

    PYTHONPATH=. .venv/bin/python -m analysis.sun_cloud_truth <dir of station_readings/*.json>
Writes analysis/output/sun_cloud_truth.json {UTC 'YYYY-MM-DDTHH': {"k": .., "cc": .., "n": ticks}}.
"""
import collections
import glob
import json
import math
import sys
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

LAT, LON = 42.5014, -70.8750
MIN_ELEV_DEG = 12.0
OUT = Path(__file__).resolve().parent / "output" / "sun_cloud_truth.json"


def elev_deg(dt):
    """Solar elevation (NOAA low-precision formula), dt timezone-aware UTC."""
    doy = dt.timetuple().tm_yday
    g = 2 * math.pi / 365 * (doy - 1 + (dt.hour - 12) / 24)
    decl = (0.006918 - 0.399912 * math.cos(g) + 0.070257 * math.sin(g) - 0.006758 * math.cos(2 * g)
            + 0.000907 * math.sin(2 * g) - 0.002697 * math.cos(3 * g) + 0.00148 * math.sin(3 * g))
    eqt = 229.18 * (0.000075 + 0.001868 * math.cos(g) - 0.032077 * math.sin(g) - 0.014615 * math.cos(2 * g)
                    - 0.040849 * math.sin(2 * g))
    tst = dt.hour * 60 + dt.minute + dt.second / 60 + eqt + 4 * LON
    ha = math.radians(tst / 4 - 180)
    la = math.radians(LAT)
    cz = math.sin(la) * math.sin(decl) + math.cos(la) * math.cos(decl) * math.cos(ha)
    return math.degrees(math.asin(max(-1.0, min(1.0, cz))))


def clear_ghi(el):
    cz = math.sin(math.radians(el))
    return 1098.0 * cz * math.exp(-0.057 / cz) if cz > 0.05 else 0.0


def build(d):
    per = collections.defaultdict(list)
    for f in sorted(glob.glob(str(Path(d) / "*.json"))):
        for t in json.load(open(f))["ticks"]:
            dt = datetime.strptime(t["ts"], "%Y-%m-%dT%H:%MZ").replace(tzinfo=timezone.utc)
            el = elev_deg(dt)
            if el < MIN_ELEV_DEG:
                continue
            cs = clear_ghi(el)
            ks = [r["sr"] / cs for r in t["readings"].values()
                  if r.get("valid") and r.get("sr") is not None and (r.get("age_min") or 0) < 15]
            if len(ks) >= 5:
                per[dt.strftime("%Y-%m-%dT%H")].append(float(np.percentile(ks, 75)))
    hk = {h: sum(v) / len(v) for h, v in per.items() if len(v) >= 3}
    ref = float(np.percentile(list(hk.values()), 95))
    out = {}
    for h, k in sorted(hk.items()):
        kn = min(k / ref, 1.2)
        out[h] = {"k": round(kn, 3), "cc": round(100 * min(max((1 - kn) / 0.75, 0.0), 1.0) ** (1 / 3.4), 1), "n": len(per[h])}
    OUT.write_text(json.dumps(out))
    print(f"{len(out)} daylight hours, k95 ref {ref:.3f}; clear (cc<20) {sum(v['cc'] < 20 for v in out.values())}, "
          f"overcast (cc>80) {sum(v['cc'] > 80 for v in out.values())}")
    return out


if __name__ == "__main__":
    build(sys.argv[1])
