"""dp big misses on event hours: served vs weather.gov, URMA, leads 2-47h, same rows. Events label the valid hour (comparison only, not for fitting)."""
import json, re
from collections import Counter
import numpy as np
from analysis._cache import cached_path
from analysis import truth_compare as tc
from analysis.ship_rule import issued_after_change

U = tc._urma("DPT", "urma_truth_dpt.json")
ev = json.load(open(cached_path("https://data.wymancove.com/frontal_events_log.json")))["entries"]
sea = {e["ts"][:10] for e in ev if e["type"] == "sea_breeze"}
rx = re.compile(r'"field": ?"dp"')
rows = []
with open(cached_path(tc.PAIR_LOG_URL)) as fh:
    for line in fh:
        if not rx.search(line):
            continue
        r = json.loads(line)
        lead, vt = r.get("lead_h"), r.get("valid_time") or ""
        s, o, n, u = tc._prod_error(r), r.get("observed"), r.get("forecast_nws"), U.get(tc._utc_hour(vt))
        if lead is None or not 2 <= lead < 48 or None in (s, o, n, u) or vt < "2026-12-02":
            continue
        st = r.get("state_obs") or {}
        rows.append((vt[:10], st.get("regime_synoptic"), s + o - u, n - u, issued_after_change("dp", lead, r.get("run_time"))))

def show(title, rr):
    print(f"\n{title}")
    print(f"  {'':18}{'days':>5}{'rows':>7}  {'mean err served/wx':>20}  {'>=4F % served/wx':>18}  {'>=6F % served/wx':>18}")
    groups = [("all hours", rr)] + [(g, [x for x in rr if x[1] == g]) for g, _ in Counter(x[1] for x in rr).most_common()]
    groups.append(("sea-breeze days", [x for x in rr if x[0] in sea]))
    for name, g in groups:
        if not g:
            print(f"  {name:18}    0"); continue
        S = np.abs([x[2] for x in g]); N = np.abs([x[3] for x in g])
        print(f"  {str(name):18}{len({x[0] for x in g}):5}{len(g):7}  {S.mean():9.2f} / {N.mean():5.2f}     {(S>=4).mean()*100:7.1f} / {(N>=4).mean()*100:5.1f}     {(S>=6).mean()*100:7.1f} / {(N>=6).mean()*100:5.1f}")

show("since last dp serve change", [x for x in rows if x[4]])
show("all since 12-02 (mixes older serves)", rows)
