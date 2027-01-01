"""t and h, forecast wind < 5 mph: served vs weather.gov vs their mean, same rows. t: URMA and stations, leads 2-47h. h: stations, leads 6-47h."""
import json, re
from collections import defaultdict
from analysis._cache import cached_path
from analysis import truth_compare as tc
from analysis.ship_rule import day_block_gain, verdict, issued_after_change

U = tc._urma_t()
rx = re.compile(r'"field": ?"(t|h)"')
D = defaultdict(lambda: defaultdict(list))
with open(cached_path(tc.PAIR_LOG_URL)) as fh:
    for line in fh:
        if not rx.search(line):
            continue
        r = json.loads(line)
        f, lead, vt = r["field"], r.get("lead_h"), r.get("valid_time") or ""
        s, o, n, ws = tc._prod_error(r), r.get("observed"), r.get("forecast_nws"), (r.get("state_fc") or {}).get("wind_speed")
        if lead is None or not (2 if f == "t" else 6) <= lead < 48 or None in (s, o, n, ws) or ws >= 5 or vt < "2026-12-02":
            continue
        truths = {"stations": r.get("observed_stations")}
        if f == "t":
            truths["URMA"] = U.get(tc._utc_hour(vt))
        new = issued_after_change(f, lead, r.get("run_time"))
        for name, tr in truths.items():
            if tr is None:
                continue
            a, b = s + o - tr, n - tr
            row = (abs(a), abs((a + b) / 2), abs(b))
            D[(f, name, "all since 12-02")][vt[:10]].append(row)
            if new:
                D[(f, name, "since last change")][vt[:10]].append(row)
for key in sorted(D):
    by = D[key]
    n = sum(len(v) for v in by.values())
    m = [sum(x[i] for v in by.values() for x in v) / n for i in range(3)]
    per = {d: (sum(x[0] for x in v), sum(x[1] for x in v), len(v)) for d, v in by.items()}
    print(f"{key[0]} {key[1]:8} {key[2]:18} {len(by):2} d {n:5} rows  served {m[0]:.2f}  mix {m[1]:.2f}  wx.gov {m[2]:.2f}")
    print("     mix vs served:", verdict(day_block_gain(per, holdout_only=False)))
