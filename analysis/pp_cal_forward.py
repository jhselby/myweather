"""Since-change read for v0.7.187 (pp Platt recalibration at 0-23h, serve_pp_cal): pair-log forecast_ppcal vs the value it replaced
(forecast_l1), Brier against RADAR truth (MRMS 1h QPE >= 0.25 mm at the Cove, analysis/mrms_truth_backfill.py).
Rows from runs after the collector deploy (ship_rule.SERVE_CHANGES pp row) only. Refresh radar first:

    PYTHONPATH=. .venv/bin/python -m analysis.mrms_truth_backfill 2026-12-08 <today>
    PYTHONPATH=. .venv/bin/python -m analysis.pp_cal_forward
"""
import collections
import json
import re
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from analysis import terminal_blend_field_fit as tb
from analysis.ship_rule import SERVE_CHANGES, day_block_gain, verdict
from analysis.urma_blend_wf import LOG

ET = ZoneInfo("America/New_York")
R = json.load(open("analysis/output/mrms_cove_hourly.json"))
START = next(t for f, b, t, _ in SERVE_CHANGES if f == "pp" and "0-5" in b)


def radar_yes(vt):
    t = datetime.strptime(vt, "%Y-%m-%dT%H:%M").replace(tzinfo=ET).astimezone(timezone.utc)
    v = R.get(t.strftime("%Y%m%d%H"))
    return None if v is None or v[0] is None else float(v[0] >= 0.25)


def main():
    rx = re.compile(r'"field": ?"pp"')
    per = {b: collections.defaultdict(lambda: [0.0, 0.0, 0]) for b in ("0-5", "6-11", "12-23")}
    with open(LOG) as fh:
        for line in fh:
            if not rx.search(line):
                continue
            r = json.loads(line)
            c, l1, lead, vt, rt = r.get("forecast_ppcal"), r.get("forecast_l1"), r.get("lead_h"), r.get("valid_time"), r.get("run_time")
            if None in (c, l1, lead, vt, rt) or rt < START:
                continue
            y = radar_yes(vt)
            band = next((b for b, lo, hi in tb.BANDS if lo <= int(lead) < hi), None)
            if y is None or band not in per:
                continue
            x = per[band][vt[:10]]
            x[0] += ((l1 / 100 - y) ** 2); x[1] += ((c / 100 - y) ** 2); x[2] += 1
    for b, pd in per.items():
        print(f"pp {b}h since {START}: forecast_ppcal vs pre-cal L1, Brier on radar: "
              f"{verdict(day_block_gain({d: tuple(v) for d, v in pd.items()}, holdout_only=False))[:160]}")


if __name__ == "__main__":
    main()
