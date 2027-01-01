#!/usr/bin/env python3
"""Where do we lose to the normal source, by kind of weather? (2027-01-01, first v0.9 "big misses" check.)

Served vs the bar a person reads (weather.gov for t/dp/h/ws/wd/pp, raw NBM for wg), same rows, independent truth, only
forecasts issued since that field x band last changed, leads 2-47h (h 6-47h: L2 reads the stations below that).
Groups: all hours, each observed synoptic regime, sea-breeze days, and hours the forecast had wind under 5 mph.
Regime groups use what actually happened, so they locate a weakness; they are not a rule that could be served.
A cell is BEHIND when the served average error is >= 5% worse than the bar over >= 7 days and >= 200 rows.
Rain chance is scored as Brier on MRMS radar. Writes big_miss_watch.json; build_executive_summary prints it.

    python3 -m analysis.big_miss_watch
"""
import json
import re
from collections import defaultdict
from datetime import datetime

from analysis import truth_compare as tc
from analysis._cache import cached_path
from analysis._output import out
from analysis.ship_rule import issued_after_change

MIN_DAYS, MIN_ROWS, MARGIN, BIG_SHARE = 7, 200, 0.05, {"t": 4, "dp": 4, "h": 10, "ws": 4, "wd": 30, "wg": 8}
OUT = "big_miss_watch.json"


def is_behind(cell):
    return cell["days"] >= MIN_DAYS and cell["rows"] >= MIN_ROWS and cell["served"] > cell["bar"] * (1 + MARGIN)


def main():
    truth = {"t": tc._urma_t(), "dp": tc._urma("DPT", "urma_truth_dpt.json"), "ws": tc._urma("WIND", "urma_truth_wind.json"),
             "wg": tc._urma("GUST", "urma_truth_gust.json"), "wd": tc._urma_dir(), "pp": tc._mrms()}
    wind = truth["ws"]
    events = json.load(open(cached_path("https://data.wymancove.com/frontal_events_log.json")))["entries"]
    sea = {e["ts"][:10] for e in events if e["type"] == "sea_breeze"}
    rx = re.compile(r'"field": ?"(t|dp|h|ws|wd|wg|pp)"')
    acc = defaultdict(lambda: {"rows": 0, "served": 0.0, "bar": 0.0, "big_served": 0, "big_bar": 0, "days": set()})
    with open(cached_path(tc.PAIR_LOG_URL)) as fh:
        for line in fh:
            if not rx.search(line):
                continue
            r = json.loads(line)
            f, lead, vt = r.get("field"), r.get("lead_h"), r.get("valid_time") or ""
            if f not in BIG_SHARE and f != "pp":
                continue
            if lead is None or not (6 if f == "h" else 2) <= lead < 48 or not issued_after_change(f, lead, r.get("run_time")):
                continue
            hour, s, o = tc._utc_hour(vt), tc._prod_error(r), r.get("observed")
            bar = r.get("forecast_raw_nbm" if f == "wg" else "forecast_nws")
            if f == "wd":
                served, tr = r.get(f"forecast_{r.get('applied_layer')}"), truth["wd"].get(hour)
                if None in (served, tr, bar) or (wind.get(hour) or 0) < tc.WD_OPEN_MPH:
                    continue
                a, b = tc._cdiff(served, tr), tc._cdiff(bar, tr)
            else:
                tr = r.get("observed_stations") if f == "h" else truth[f].get(hour)
                if None in (s, o, tr, bar) or (f in ("ws", "wg") and not tc.wind_open(r)):
                    continue
                a, b = s + o - tr, bar - tr
                a, b = ((a / 100) ** 2, (b / 100) ** 2) if f == "pp" else (abs(a), abs(b))
            groups = ["all hours"]
            regime = (r.get("state_obs") or {}).get("regime_synoptic")
            if regime:
                groups.append(regime)
            if vt[:10] in sea:
                groups.append("sea-breeze days")
            ws_fc = (r.get("state_fc") or {}).get("wind_speed")
            if ws_fc is not None and ws_fc < 5:
                groups.append("forecast wind < 5 mph")
            for g in groups:
                c = acc[(f, g)]
                c["rows"] += 1; c["served"] += a; c["bar"] += b; c["days"].add(vt[:10])
                if f in BIG_SHARE:
                    c["big_served"] += a >= BIG_SHARE[f]; c["big_bar"] += b >= BIG_SHARE[f]
    cells = []
    for (f, g), c in sorted(acc.items()):
        n = c["rows"]
        cell = {"field": f, "group": g, "rows": n, "days": len(c["days"]), "served": round(c["served"] / n, 4), "bar": round(c["bar"] / n, 4),
                "big_served_pct": round(100 * c["big_served"] / n, 1) if f in BIG_SHARE else None,
                "big_bar_pct": round(100 * c["big_bar"] / n, 1) if f in BIG_SHARE else None}
        cell["behind"] = is_behind(cell)
        cells.append(cell)
    with open(out(OUT), "w") as fh:
        json.dump({"built": datetime.now().strftime("%Y-%m-%dT%H:%M"), "cells": cells}, fh, indent=1)
    behind = [c for c in cells if c["behind"]]
    for c in cells:
        print(f"  {c['field']:3} {c['group']:24} {c['days']:3} d {c['rows']:6} rows  served {c['served']:8.3f}  bar {c['bar']:8.3f}{'  BEHIND' if c['behind'] else ''}")
    print(f"VERDICT: {len(behind)} field x weather cell(s) behind the normal source" + (": " + ", ".join(f"{c['field']} {c['group']}" for c in behind) if behind else ""))


if __name__ == "__main__":
    main()
