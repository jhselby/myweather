"""dp on forecast calm/stagnant hours with wind >= 5 mph, i.e. what the v0.7.255 light-wind mean does not reach: mix w of another source into served; w picked walk-forward from days before D-2. URMA, leads 2-47h."""
import json, re
from collections import defaultdict
from datetime import date, timedelta
import numpy as np
from analysis._cache import cached_path
from analysis import truth_compare as tc
from analysis.ship_rule import issued_after_change, day_block_gain, verdict

U = tc._urma("DPT", "urma_truth_dpt.json")
SRC = {"weather.gov": "forecast_nws", "ECMWF": "forecast_ecmwf", "raw NBM": "forecast_raw_nbm", "HRRR L4": "forecast_l4"}
W = np.array([0, .1, .2, .3, .4, .5])
rx = re.compile(r'"field": ?"dp"')
STILL = ("calm", "stagnant_high")
windy = lambda st: st.get("wind_speed") is not None and st["wind_speed"] >= 5
CONDS = {"forecast synoptic calm/stagnant, wind >= 5": lambda st: st.get("regime_synoptic") in STILL and windy(st),
         "forecast runtime calm/stagnant, wind >= 5": lambda st: st.get("regime_runtime") in STILL and windy(st)}
for label, COND in CONDS.items():
    print(f"\n===== {label}")
    rows = []
    with open(cached_path(tc.PAIR_LOG_URL)) as fh:
        for line in fh:
            if not rx.search(line):
                continue
            r = json.loads(line)
            lead, vt = r.get("lead_h"), r.get("valid_time") or ""
            s, o, u = tc._prod_error(r), r.get("observed"), U.get(tc._utc_hour(vt))
            st = r.get("state_fc") or {}
            if lead is None or not 2 <= lead < 48 or None in (s, o, u) or not COND(st) or vt < "2026-12-02":
                continue
            rows.append((vt[:10], s + o, u, {k: r.get(v) for k, v in SRC.items()}, issued_after_change("dp", lead, r.get("run_time"))))
    if not rows:
        print("no rows"); continue
    print(f"{len(rows)} rows, {len({x[0] for x in rows})} days {min(x[0] for x in rows)}..{max(x[0] for x in rows)}")

    for name in SRC:
        by = defaultdict(list)
        for d, s, u, a, new in rows:
            if a[name] is not None:
                by[d].append((s - u, a[name] - u, new))
        days = sorted(by)
        # per day: summed |error| for each weight
        tab = {d: np.array([sum(abs((1 - w) * s + w * a) for s, a, _ in by[d]) for w in W]) for d in days}
        n = {d: len(by[d]) for d in days}
        per, picks, big = {}, [], [0, 0, 0]
        for d in days:
            cut = (date.fromisoformat(d) - timedelta(2)).isoformat()
            past = [k for k in days if k < cut]
            if len(past) < 7:
                continue
            i = int(np.argmin(sum(tab[k] / n[k] for k in past)))
            w = W[i]; picks.append(w)
            per[d] = (tab[d][0], tab[d][i], n[d])
            big[0] += sum(abs(s) >= 4 for s, a, _ in by[d]); big[1] += sum(abs((1 - w) * s + w * a) >= 4 for s, a, _ in by[d]); big[2] += n[d]
        base, new = sum(v[0] for v in per.values()), sum(v[1] for v in per.values())
        g = day_block_gain(per)
        print(f"\n{name}: {len(per)} scored days, MAE {base/big[2]:.2f} -> {new/big[2]:.2f}; >=4F {big[0]/big[2]*100:.1f}% -> {big[1]/big[2]*100:.1f}%; median w {np.median(picks):.1f}")
        print(f"  {verdict(g)}")
        after = {d: (sum(abs(s) for s, a, x in by[d] if x), sum(abs((1 - W[2]) * s + W[2] * a) for s, a, x in by[d] if x)) for d in per}
        b, c = sum(v[0] for v in after.values()), sum(v[1] for v in after.values())
        if b:
            print(f"  current serve only, fixed w=0.2 (not walk-forward): {(1 - c / b) * 100:+.1f}%")
