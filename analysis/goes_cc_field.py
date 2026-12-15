"""GOES-19 ACM cloud-fraction FIELD around the Cove, one coarse grid per UTC hour (for advection tests).

goes_cc_truth.py keeps only the Cove pixel ring. An advection nowcast needs the upwind cloud, so this
stores, per hour, the fraction of pixels classed cloudy (ACM 2-3) in 10x10-pixel blocks (~20-25 km) over
a +-150 pixel window (~+-300-370 km) around the Cove, plus each block's lat/lon. Append-only jsonl keyed
by hour; reruns skip stored hours. Analysis only: nothing here is served or deployed.

    PYTHONPATH=. .venv/bin/python analysis/goes_cc_field.py [days_back=30]
"""
import io
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np

from analysis.goes_cc_truth import BUCKET, LAT, LON, _get, hour_key, list_hour, scan_angles

OUT = Path(__file__).resolve().parent / "output" / "goes_cc_field.jsonl"
HALF, BLK = 150, 10   # window half-width (pixels), block size (pixels)


def xy_to_latlon(x, y, lon0=-75.0, H=42164160.0, req=6378137.0, rpol=6356752.31414):
    """GOES fixed-grid scan angles (rad) -> geodetic lat/lon (deg) (GOES-R PUG 5.1.2.8.2)."""
    a = np.sin(x) ** 2 + np.cos(x) ** 2 * (np.cos(y) ** 2 + (req ** 2 / rpol ** 2) * np.sin(y) ** 2)
    b = -2 * H * np.cos(x) * np.cos(y)
    c = H ** 2 - req ** 2
    rs = (-b - np.sqrt(b ** 2 - 4 * a * c)) / (2 * a)
    sx, sy, sz = rs * np.cos(x) * np.cos(y), -rs * np.sin(x), rs * np.cos(x) * np.sin(y)
    lat = np.degrees(np.arctan((req ** 2 / rpol ** 2) * sz / np.sqrt((H - sx) ** 2 + sy ** 2)))
    lon = np.degrees(np.radians(lon0) - np.arctan(sy / (H - sx)))
    return lat, lon


def read_field(raw):
    import h5py
    f = h5py.File(io.BytesIO(raw), "r")
    x, y = scan_angles(LAT, LON)
    xs, ys = f["x"], f["y"]
    xv = xs[:].astype("float64") * float(xs.attrs["scale_factor"][0]) + float(xs.attrs["add_offset"][0])
    yv = ys[:].astype("float64") * float(ys.attrs["scale_factor"][0]) + float(ys.attrs["add_offset"][0])
    i, j = int(np.argmin(np.abs(yv - y))), int(np.argmin(np.abs(xv - x)))
    acm = f["ACM"]
    scale = acm.attrs.get("scale_factor", [1])[0]
    off = acm.attrs.get("add_offset", [0])[0]
    fill = acm.attrs.get("_FillValue", [255])[0]
    i0, j0 = i - HALF, j - HALF
    a = acm[i0:i0 + 2 * HALF, j0:j0 + 2 * HALF].astype("float64")
    ok = a != fill
    cl = (np.round(a * scale + off) >= 2) & ok
    n = 2 * HALF // BLK
    cf = cl.reshape(n, BLK, n, BLK).sum(axis=(1, 3)) / np.maximum(ok.reshape(n, BLK, n, BLK).sum(axis=(1, 3)), 1)
    cf = np.where(ok.reshape(n, BLK, n, BLK).sum(axis=(1, 3)) >= BLK * BLK // 2, cf, np.nan)
    geo = None
    if not hasattr(read_field, "_geo"):
        yc = yv[i0:i0 + 2 * HALF].reshape(n, BLK).mean(axis=1)
        xc = xv[j0:j0 + 2 * HALF].reshape(n, BLK).mean(axis=1)
        X, Y = np.meshgrid(xc, yc)
        lat, lon = xy_to_latlon(X, Y)
        read_field._geo = {"lat": np.round(lat, 3).tolist(), "lon": np.round(lon, 3).tolist()}
    return {"pix_ij": [i, j], "n": n, "cf": [[None if np.isnan(v) else round(float(v), 2) for v in r] for r in cf]}


def main(days_back=30):
    OUT.parent.mkdir(exist_ok=True)
    have = set()
    if OUT.exists():
        have = {json.loads(l)["hour"] for l in OUT.open() if l.strip()}
    now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    n_new = n_miss = 0
    with OUT.open("a") as fh:
        for dt in sorted(now - timedelta(hours=h) for h in range(1, days_back * 24 + 1)):
            k = hour_key(dt)
            if k in have:
                continue
            try:
                keys = list_hour(dt)
                if not keys:
                    n_miss += 1
                    continue
                rec = read_field(_get(BUCKET + keys[0]))
                rec["hour"] = k
                if not have and n_new == 0:
                    rec["geo"] = read_field._geo
                fh.write(json.dumps(rec) + "\n")
                fh.flush()
                n_new += 1
            except Exception as e:  # noqa: BLE001
                n_miss += 1
                print(f"  {k}: {e}")
    print(f"goes_cc_field: {n_new} new hours, {n_miss} missed, {len(have)} already stored -> {OUT}")


if __name__ == "__main__":
    main(int(sys.argv[1]) if len(sys.argv) > 1 else 30)
