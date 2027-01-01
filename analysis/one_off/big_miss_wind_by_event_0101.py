"""Wind speed (URMA, open directions) and direction (URMA, wind >= 8 mph) big misses vs weather.gov by event, leads 2-47h, since each band's last serve change."""
import json, re
from collections import Counter
import numpy as np
from analysis._cache import cached_path
from analysis import truth_compare as tc
from analysis.ship_rule import issued_after_change

W = tc._urma("WIND", "urma_truth_wind.json")
DIR = tc._urma_dir()
ev = json.load(open(cached_path("https://data.wymancove.com/frontal_events_log.json")))["entries"]
sea = {e["ts"][:10] for e in ev if e["type"] == "sea_breeze"}
rx = re.compile(r'"field": ?"(ws|wd)"')
rows = {"ws": [], "wd": []}
with open(cached_path(tc.PAIR_LOG_URL)) as fh:
    for line in fh:
        if not rx.search(line):
            continue
        r = json.loads(line)
        f, lead, vt = r["field"], r.get("lead_h"), r.get("valid_time") or ""
        n = r.get("forecast_nws")
        if lead is None or not 2 <= lead < 48 or n is None or vt < "2026-12-02" or not issued_after_change(f, lead, r.get("run_time")):
            continue
        h = tc._utc_hour(vt)
        reg = (r.get("state_obs") or {}).get("regime_synoptic")
        if f == "ws":
            s, o, u = tc._prod_error(r), r.get("observed"), W.get(h)
            if None not in (s, o, u) and tc.wind_open(r):
                rows[f].append((vt[:10], reg, abs(s + o - u), abs(n - u)))
        else:
            s, u = r.get(f"forecast_{r.get('applied_layer')}"), DIR.get(h)
            if None not in (s, u) and (W.get(h) or 0) >= tc.WD_OPEN_MPH:
                rows[f].append((vt[:10], reg, tc._cdiff(s, u), tc._cdiff(n, u)))

for f, unit, ks in (("ws", "mph", (4, 8)), ("wd", "deg", (30, 60))):
    rr = rows[f]
    print(f"\n{f}: {len(rr)} rows, {len({x[0] for x in rr})} days")
    print(f"  {'':18}{'days':>5}{'rows':>7}  mean served/wx   >={ks[0]}{unit} % served/wx   >={ks[1]}{unit} % served/wx")
    groups = [("all hours", rr)] + [(g, [x for x in rr if x[1] == g]) for g, _ in Counter(x[1] for x in rr).most_common()]
    groups.append(("sea-breeze days", [x for x in rr if x[0] in sea]))
    for name, g in groups:
        if not g:
            continue
        S = np.array([x[2] for x in g]); N = np.array([x[3] for x in g])
        print(f"  {str(name):18}{len({x[0] for x in g}):5}{len(g):7}  {S.mean():6.2f} / {N.mean():6.2f}" + "".join(f"   {(S>=k).mean()*100:6.1f} / {(N>=k).mean()*100:5.1f}" for k in ks))
