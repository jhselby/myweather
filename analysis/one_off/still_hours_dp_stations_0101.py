"""dp, forecast wind < 5 mph, leads 2-47h: fixed mean(served, weather.gov) vs served on station truth and URMA, same rows."""
import json, re
from collections import defaultdict
from analysis._cache import cached_path
from analysis import truth_compare as tc
from analysis.ship_rule import day_block_gain, verdict

U = tc._urma("DPT", "urma_truth_dpt.json")
rx = re.compile(r'"field": ?"dp"')
T = {"URMA": defaultdict(list), "stations": defaultdict(list)}
with open(cached_path(tc.PAIR_LOG_URL)) as fh:
    for line in fh:
        if not rx.search(line):
            continue
        r = json.loads(line)
        lead, vt = r.get("lead_h"), r.get("valid_time") or ""
        s, o, n, st = tc._prod_error(r), r.get("observed"), r.get("forecast_nws"), r.get("state_fc") or {}
        if lead is None or not 2 <= lead < 48 or None in (s, o, n, st.get("wind_speed")) or st["wind_speed"] >= 5 or vt < "2026-12-02":
            continue
        u, sta = U.get(tc._utc_hour(vt)), r.get("observed_stations")
        if u is None or sta is None:
            continue
        for name, truth in (("URMA", u), ("stations", sta)):
            a, b = s + o - truth, n - truth
            T[name][vt[:10]].append((abs(a), abs((a + b) / 2), abs(b)))
for name, by in T.items():
    per = {d: (sum(x[0] for x in v), sum(x[1] for x in v), len(v)) for d, v in by.items()}
    n = sum(len(v) for v in by.values())
    m = [sum(x[i] for v in by.values() for x in v) / n for i in range(3)]
    print(f"{name}: {len(by)} days {n} rows  MAE served {m[0]:.2f}  mix {m[1]:.2f}  weather.gov {m[2]:.2f}")
    print("  all days:", day_block_gain(per, holdout_only=False))
    print("  holdout :", verdict(day_block_gain(per)))
