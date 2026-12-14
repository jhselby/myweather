"""Grade the Right Now "rain chance today" (v0.7.204 card log `rightnow`) on radar (MRMS, >= 0.25 in/h), Brier.

Candidates, one forecast per day (first logged run of the day): pop_daily_max (what Right Now shows: Open-Meteo daily max, whole calendar
day), pop_served_rest_of_day (max of our served hourly pp from the run hour on), weather.gov (max of that date's day and night
PoP). Truth: any radar hour >= 0.25 in/h from the run hour to 23 ET on the run date (1 or 0).

    PYTHONPATH=. .venv/bin/python -m analysis.rightnow_pop_score
"""
import json
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from analysis._cache import cached_path
from analysis.ship_rule import day_block_gain, verdict

ET = ZoneInfo("America/New_York")
URL = "https://data.wymancove.com/multiday_log.json"


def per_day():
    raw = json.load(open(Path(__file__).resolve().parent / "output" / "mrms_cove_hourly.json"))
    hrs = {}
    for k, v in raw.items():
        if v and v[0] is not None:
            u = datetime.strptime(k[:10], "%Y%m%d%H").replace(tzinfo=timezone.utc).astimezone(ET)
            hrs[(u.date().isoformat(), u.hour)] = v[0] >= 0.25
    doc = json.load(open(cached_path(URL, max_age_hours=1)))
    out = {"shown": {}, "served": {}}
    seen = set()
    for e in doc.get("entries", []):
        run, rn = e.get("run", ""), e.get("rightnow") or {}
        if not rn or run[:10] in seen:   # first logged run of each day (the log began 12-13 11:07 ET; rightnow from 14:07)
            continue
        seen.add(run[:10])
        d, h0 = run[:10], int(run[11:13])
        hs = [hrs.get((d, h)) for h in range(h0, 24)]
        if sum(x is not None for x in hs) < len(hs) - 1:
            continue
        y = 100.0 if any(hs) else 0.0
        w = e.get("nws", {}).get(d) or {}
        wp = [w[k] for k in ("day", "night") if w.get(k) is not None]
        if not wp or rn.get("pop_daily_max") is None or rn.get("pop_served_rest_of_day") is None:
            continue
        b = ((max(wp) - y) / 100) ** 2
        out["shown"][d] = (b, ((rn["pop_daily_max"] - y) / 100) ** 2, 1)
        out["served"][d] = (b, ((rn["pop_served_rest_of_day"] - y) / 100) ** 2, 1)
    return out


def main():
    for name, pd in per_day().items():
        n = len(pd)
        print(f"{name}: {n} days, Brier weather.gov {sum(v[0] for v in pd.values())/max(n,1):.3f} vs candidate {sum(v[1] for v in pd.values())/max(n,1):.3f}  "
              f"{verdict(day_block_gain(pd, holdout_only=False))}")


if __name__ == "__main__":
    main()
