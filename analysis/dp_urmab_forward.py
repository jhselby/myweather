"""Forward read of the dp_urmab shadow (live, logged as forecast_urmab on dp pair-log rows) on URMA 2 m dew point.

Only runs issued after the shadow went live (v0.7.135, 2026-11-22 16:44 ET; 0-5h from v0.7.174, 2026-11-29
15:07 ET) and after dp's last serve change (ship_rule.SERVE_CHANGES), so served is one config throughout.
Per lead band, day-block gain through analysis/ship_rule.py of dp_urmab vs served, raw NBM and weather.gov
(forecast_nws). Same rows for every comparison. Forward rows are the serve test; the walk-forward
(urma_blend_wf_dp.py) is the screen.

    PYTHONPATH=. .venv/bin/python -m analysis.dp_urmab_forward
"""
import collections
import json
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from analysis.ship_rule import SERVE_CHANGES, day_block_gain, verdict  # noqa: E402
from analysis.urma_blend_table_fit import load_dpt  # noqa: E402
from analysis.urma_blend_wf import LOG  # noqa: E402

ET = ZoneInfo("America/New_York")
BANDS = (("0-5", 0, 6), ("6-11", 6, 12), ("12-23", 12, 24), ("24-47", 24, 48))
LIVE = {"0-5": "2026-11-29T15:07"}   # run time (ET) the shadow first stamped each band
LIVE_DEFAULT = "2026-11-22T16:44"


def run_floor(band):
    ts = LIVE.get(band, LIVE_DEFAULT)
    for f, bands, t, _ in SERVE_CHANGES:
        if f == "dp" and band in bands:
            ts = max(ts, t)
    return ts


def load():
    truth = load_dpt()
    rx = re.compile(r'"field": ?"dp"')
    rows = collections.defaultdict(list)   # band -> [(valid day, served, urmab, nbm, nws, truth)]
    with open(LOG) as fh:
        for line in fh:
            if not rx.search(line):
                continue
            r = json.loads(line)
            fu, vt, rt = r.get("forecast_urmab"), r.get("valid_time") or "", str(r.get("run_time") or "")
            if fu is None or len(vt) < 13 or r.get("lead_h") is None:
                continue
            lead = int(r["lead_h"])
            band = next((b for b, lo, hi in BANDS if lo <= lead < hi), None)
            if band is None or rt[:16] < run_floor(band):
                continue
            ap = r.get("applied_layer")
            sv = r.get("forecast_" + ap) if ap else r.get("forecast")
            k = datetime.strptime(vt[:16], "%Y-%m-%dT%H:%M").replace(tzinfo=ET).astimezone(timezone.utc).strftime("%Y-%m-%dT%H")
            if sv is None or k not in truth:
                continue
            rows[band].append((vt[:10], float(sv), float(fu), r.get("forecast_raw_nbm"), r.get("forecast_nws"), truth[k]))
    return rows


def main():
    rows = load()
    for band, _, _ in BANDS:
        R = rows.get(band) or []
        print(f"\n== dp {band}h forward (runs >= {run_floor(band)} ET), URMA dew point, n={len(R):,} ==")
        if not R:
            continue
        for label, col in (("vs served", 1), ("vs raw NBM", 3), ("vs weather.gov", 4)):
            pd = collections.defaultdict(lambda: [0.0, 0.0, 0])
            for r in R:
                if r[col] is None:
                    continue
                pd[r[0]][0] += abs(float(r[col]) - r[5]); pd[r[0]][1] += abs(r[2] - r[5]); pd[r[0]][2] += 1
            g = day_block_gain({d: tuple(v) for d, v in pd.items()})
            mae = lambda c: sum(abs(float(r[c]) - r[5]) for r in R if r[c] is not None) / max(1, sum(r[c] is not None for r in R))  # noqa: E731
            print(f"  dp_urmab {label:<15} {verdict(g)}  | MAE base {mae(col):.2f} urmab {mae(2):.2f}")


if __name__ == "__main__":
    main()
