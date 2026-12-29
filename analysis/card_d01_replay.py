"""10-day card days 0-1 highs/lows rebuilt with the 12-28 hourly temperature recipe (12-29), walk-forward.

For each issue day D (the 08 ET run) every hourly temperature is rebuilt with models fit only on valid days before D:
  old = 1 h tblend, 2-5 h l2amp, 6-47 h urmab + 0.5 x residual model
  new = 1 h tblend + near model, 2-5 h l2amp + residual model + GEM/ECMWF nudge, 6-47 h as old (v0.7.242/244/246)
Card cells as processors/multiday.py builds them: high = max 06-17 ET, low = min 18-05 ET, d1 low averaged with the five-model low
(multiday_log candidate). Blends of the new value with weather.gov / five-model are scored as ship candidates.
Truth: URMA, and the station network (logged observed_stations) as the second truth.

    PYTHONPATH=. .venv/bin/python -m analysis.card_d01_replay run [pair-log] [--record]
"""
import collections
import json
import re
import sys
from datetime import date, datetime, timedelta

import numpy as np
from sklearn.ensemble import HistGradientBoostingRegressor

from analysis import resid_gbm_short as short
from analysis import resid_gbm_wf as w
from analysis._cache import cached_path
from analysis.multiday_score import URL
from analysis.ship_rule import day_block_gain, record
from analysis.truth_compare import _urma_t, _utc_hour

FIRST = date(2026, 12, 7)   # forecast_l2amp (the 2-5 h base) is logged from 12-06
RUN_HOUR = 8
CELLS = [("hi", 0), ("lo", 0), ("hi", 1), ("lo", 1)]


def fit(rows, before):
    R = [r for r in rows if r[0] < before]
    X = np.array([r[4] for r in R], float)
    X[:, np.isnan(X).all(axis=0)] = 0.0
    y = np.array([r[2] - r[3] for r in R], float)
    return HistGradientBoostingRegressor(max_depth=3, max_iter=150, learning_rate=0.05, min_samples_leaf=300,
                                         l2_regularization=5.0, random_state=0).fit(X, y)


def read(log):
    """runs {D: {valid_time: row}} for the 08 ET run; station temps by valid hour; 2-5 h GEM/ECMWF errors by day."""
    runs, stations = collections.defaultdict(dict), {}
    err = {"gem": collections.defaultdict(list), "ecmwf": collections.defaultdict(list)}
    truth, rx = _urma_t(), re.compile(r'"field": ?"t"')
    with open(log) as fh:
        for line in fh:
            if not rx.search(line):
                continue
            r = json.loads(line)
            vt, lead, rt = r.get("valid_time") or "", r.get("lead_h"), r.get("run_time") or ""
            if lead is None or vt[:10] < "2026-11-01":
                continue
            if r.get("observed_stations") is not None:
                stations[vt[:13]] = r["observed_stations"]
            if int(rt[11:13] or -1) == RUN_HOUR:
                runs[rt[:10]].setdefault(vt[:13], r)
            y = truth.get(_utc_hour(vt))
            if 2 <= lead < 6 and y is not None:
                for k in err:
                    if r.get(f"forecast_{k}") is not None:
                        err[k][vt[:10]].append(r[f"forecast_{k}"] - y)
    return runs, stations, err


def nudge(v, r, err, day):
    vals = []
    for k, per in err.items():
        ds = sorted(d for d in per if d < day)[-14:]
        if len(ds) >= 7 and r.get(f"forecast_{k}") is not None:
            vals.append(r[f"forecast_{k}"] - np.mean([x for d in ds for x in per[d]]))
    if not vals:
        return v
    return v + max(-4.0, min(4.0, 0.3 * (np.mean(vals) - v)))


def hourly(r, lead, main, near, err, day):
    """(old, new) served temperature for one pair-log row, or None when the base layer is missing."""
    vt = r["valid_time"]
    if lead == 0:
        return r.get("forecast"), r.get("forecast")
    base = r.get("forecast_tblend" if lead == 1 else "forecast_l2amp" if lead < 6 else "forecast_urmab")
    if base is None:
        return None
    x = np.array([w.feats(r, base, r.get("forecast_raw_nbm"), r.get("forecast_l1"), r.get("forecast_nws"), lead, vt)], float)
    if lead == 1:
        return base, base + max(-6.0, min(6.0, 0.5 * near.predict(x)[0]))
    model_v = base + max(-6.0, min(6.0, 0.5 * main.predict(x)[0]))
    if lead < 6:
        return base, nudge(model_v, r, err, day)
    return model_v, model_v


def extreme(kind, day, series):
    """max 06-17 (hi) or min 18-05 (lo) from {'YYYY-MM-DDTHH': v}; None under 11 of 12 hours."""
    start = datetime.fromisoformat(f"{day}T{'06' if kind == 'hi' else '18'}:00")
    vals = [series.get((start + timedelta(hours=i)).strftime("%Y-%m-%dT%H")) for i in range(12)]
    vals = [v for v in vals if v is not None]
    return (max if kind == "hi" else min)(vals) if len(vals) >= 11 else None


def calendar_max(day, series):
    """What the card showed for d0/d1 highs: max over the whole calendar day (multiday.finalize today_high / tomorrow_high)."""
    vals = [v for h, v in series.items() if h[:10] == day]
    return max(vals) if len(vals) >= 20 else None


def main(argv):
    if argv[:1] != ["run"]:
        print("usage: python -m analysis.card_d01_replay run [pair-log] [--record]  (manual test; no-arg digest run is a no-op)")
        return
    args = [a for a in argv[1:] if a != "--record"]
    log = args[0] if args else w.LOG
    rec = "--record" in argv
    main_rows, near_rows = w.load("t", log=log), short.load("t", log=log)
    runs, stations, err = read(log)
    U = _urma_t()
    urma = {}
    for h in {vt for run in runs.values() for vt in run}:
        v = U.get(_utc_hour(f"{h}:00"))
        if v is not None:
            urma[h] = v
    cards = {}
    for e in json.load(open(cached_path(URL, max_age_hours=6))).get("entries", []):
        if e.get("run", "")[11:13] == f"{RUN_HOUR:02d}":
            cards.setdefault(e["run"][:10], e)

    res = collections.defaultdict(dict)   # (cell, truth) -> {valid day: {name: value, 'y': truth}}
    for D in sorted(runs):
        if date.fromisoformat(D) < FIRST:
            continue
        mm, nm = fit(main_rows, D), fit(near_rows, D)
        old, new, nws = {}, {}, {}
        for vt, r in runs[D].items():
            h = hourly(r, r["lead_h"], mm, nm, err, D)
            if h and h[0] is not None:
                old[vt], new[vt] = h
            if r.get("forecast_nws") is not None:
                nws[vt] = r["forecast_nws"]
        for hr in range(0, RUN_HOUR):   # today's hours already past: the card uses the observation; same for every candidate
            k = f"{D}T{hr:02d}"
            if k in stations:
                old[k] = new[k] = nws[k] = stations[k]
        for kind, n in CELLS:
            day = (date.fromisoformat(D) + timedelta(days=n)).isoformat()
            o, c, g = (extreme(kind, day, s) for s in (old, new, nws))
            if None in (o, c, g):
                continue
            five = (((cards.get(D) or {}).get("candidate") or {}).get(day) or {}).get(kind) if n == 1 else None
            if (kind, n) == ("lo", 1):   # served card: mean(own overnight low, five-model low)
                if five is None:
                    continue
                o, c = (o + five) / 2, (c + five) / 2
            vals = {"weather.gov": g, "old": o, "new": c, "new+nws 1/4": .75 * c + .25 * g, "new+nws 1/2": .5 * c + .5 * g}
            if kind == "hi":
                cal = calendar_max(day, new)
                if cal is None:
                    continue
                vals["calendar day"] = cal
            if (kind, n) == ("hi", 1) and five is not None:
                vals["new+five 1/2"] = .5 * c + .5 * five
            for tname, tser in (("URMA", urma), ("stations", stations)):
                y = extreme(kind, day, tser)
                if y is not None:
                    res[((kind, n), tname)][day] = {**vals, "y": y}

    def score(per, base, cand):
        pd = {d: (abs(v[base] - v["y"]), abs(v[cand] - v["y"]), 1) for d, v in per.items() if cand in v}
        g = day_block_gain(pd, holdout_only=False)
        mae = [np.mean([pd[d][i] for d in pd]) for i in (0, 1)] if pd else [np.nan, np.nan]
        return g, mae

    for cell, tname in [(c, t) for c in CELLS for t in ("URMA", "stations")]:
        per = res.get((cell, tname))
        if not per:
            continue
        kind, n = cell
        print(f"\n{kind} d{n} vs {tname} ({len(per)} d, {min(per)}..{max(per)})")
        names = ["new", "new+nws 1/4", "new+nws 1/2", "new+five 1/2"]
        pairs = [("weather.gov", "old"), ("weather.gov", "new"), ("old", "new")] + [("new", c) for c in names[1:]]
        if kind == "hi":   # the card served the calendar-day max; "new" is the 06-17 max
            pairs += [("weather.gov", "calendar day"), ("calendar day", "new")]
            diff = [v["calendar day"] - v["new"] for v in per.values() if v["calendar day"] - v["new"] >= 1]
            print(f"  calendar-day max above 06-17 max by >= 1 F on {len(diff)}/{len(per)} d, mean {np.mean(diff) if diff else 0:.1f} F, max {max(diff, default=0):.1f} F")
        for base, cand in pairs:
            g, mae = score(per, base, cand)
            if not g["days"]:
                continue
            print(f"  {cand:13} vs {base:11} {mae[1]:.2f} vs {mae[0]:.2f}  {g['gain']:+6.1f}% [{g['lo']:+.1f},{g['hi']:+.1f}] {g['wins']}/{g['days']} d")
            if rec and (base, cand) != ("weather.gov", "old"):
                record("card_d01_replay_12_29", f"10-day card {kind} d{n}: {cand} vs {base}, {tname}", {**g, "holdout_only": False}, False,
                       "walk-forward 08 ET run, hourly recipe of 12-28")


if __name__ == "__main__":
    main(sys.argv[1:])
