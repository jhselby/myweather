"""MRMS MultiSensor QPE (1h, Pass2) at the Cove: independent hourly precipitation truth (radar + gauge).

Public AWS bucket noaa-mrms-pds, no key. Each file is the accumulation over the hour ENDING at the file's UTC
stamp, 0.01 deg grid. Writes analysis/output/mrms_cove_hourly.json {YYYYMMDDHH (UTC end of hour): [center_mm, mean3x3_mm, max5x5_mm]};
-3 (missing) is stored as null. Resumable (skips hours already present).

    PYTHONPATH=. .venv/bin/python -m analysis.mrms_truth_backfill 2026-08-31 2026-12-07
    PYTHONPATH=. .venv/bin/python -m analysis.mrms_truth_backfill          # last 14 days (what the digest runs)
"""
import gzip
import json
import sys
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path

import eccodes
import numpy as np

from weather_collector.config import LAT, LON

OUT = Path(__file__).resolve().parent / "output" / "mrms_cove_hourly.json"
URL = ("https://noaa-mrms-pds.s3.amazonaws.com/CONUS/MultiSensor_QPE_01H_Pass2_00.00/"
       "{d}/MRMS_MultiSensor_QPE_01H_Pass2_00.00_{d}-{h}0000.grib2.gz")
I0, J0, STEP = 230.005, 54.995, 0.01


def fetch(stamp):
    d, h = stamp[:8], stamp[8:]
    try:
        raw = urllib.request.urlopen(URL.format(d=d, h=h), timeout=60).read()
    except Exception:
        return stamp, None
    path = Path(f"/tmp/mrms_{stamp}.grib2")
    path.write_bytes(gzip.decompress(raw))
    try:
        with open(path, "rb") as f:
            g = eccodes.codes_grib_new_from_file(f)
            ni, nj = eccodes.codes_get(g, "Ni"), eccodes.codes_get(g, "Nj")
            v = eccodes.codes_get_values(g).reshape(nj, ni)
            eccodes.codes_release(g)
    finally:
        path.unlink(missing_ok=True)
    i = int(round(((LON % 360) - I0) / STEP)); j = int(round((J0 - LAT) / STEP))
    blk = v[j - 2:j + 3, i - 2:i + 3]
    ok = blk >= 0
    if not ok.any():
        return stamp, [None, None, None]
    c = float(v[j, i]); c = c if c >= 0 else None
    b3 = v[j - 1:j + 2, i - 1:i + 2]; b3 = b3[b3 >= 0]
    return stamp, [c, round(float(b3.mean()), 3) if b3.size else None, round(float(blk[ok].max()), 3)]


def main():
    if len(sys.argv) >= 3:
        a, b = (datetime.strptime(x, "%Y-%m-%d") for x in sys.argv[1:3])
    else:   # no args (the daily digest runs every analysis/*.py): refresh the last 14 days, resumable
        b = datetime.utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
        a = b - timedelta(days=14)
    data = json.loads(OUT.read_text()) if OUT.exists() else {}
    todo = []
    t = a
    while t <= min(b + timedelta(hours=23), datetime.utcnow() - timedelta(hours=3)):   # Pass2 lands ~1-2 h late
        s = t.strftime("%Y%m%d%H")
        if s not in data:
            todo.append(s)
        t += timedelta(hours=1)
    print(f"{len(todo)} hours to fetch")
    with ThreadPoolExecutor(6) as ex:
        for n, (s, r) in enumerate(ex.map(fetch, todo), 1):
            if r is not None:
                data[s] = r
            if n % 200 == 0:
                OUT.write_text(json.dumps(data)); print(n, flush=True)
    OUT.write_text(json.dumps(data))
    print(f"done {len(data)} hours, missing {sum(1 for s in todo if s not in data)}")


if __name__ == "__main__":
    main()
