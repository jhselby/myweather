"""pp on forecast-northwest-flow hours (state_fc nw_flow): mix w of another source (or of 0) into served; w picked walk-forward from days before D-2. Brier on MRMS, leads 2-47h, since each band's last pp change."""
import json, re
from collections import defaultdict
from datetime import date, timedelta
import numpy as np
from analysis._cache import cached_path
from analysis import truth_compare as tc
from analysis.ship_rule import issued_after_change, day_block_gain, verdict

M = tc._mrms()
SRC = {"weather.gov": "forecast_nws", "raw NBM": "forecast_raw_nbm", "ECMWF": "forecast_ecmwf", "zero (shrink)": None}
W = np.array([0, .1, .2, .3, .4, .5])
rx = re.compile(r'"field": ?"pp"')
rows, obs_rows = [], 0
with open(cached_path(tc.PAIR_LOG_URL)) as fh:
    for line in fh:
        if not rx.search(line):
            continue
        r = json.loads(line)
        lead, vt = r.get("lead_h"), r.get("valid_time") or ""
        s, o, u = tc._prod_error(r), r.get("observed"), M.get(tc._utc_hour(vt))
        if lead is None or not 2 <= lead < 48 or None in (s, o, u) or not issued_after_change("pp", lead, r.get("run_time")):
            continue
        if (r.get("state_fc") or {}).get("regime_synoptic") != "nw_flow":
            continue
        rows.append((vt[:10], s + o, u, {k: (0.0 if v is None else r.get(v)) for k, v in SRC.items()}))
wet = {d for d, s, u, a in rows if u}
print(f"{len(rows)} rows, {len({x[0] for x in rows})} days, {len(wet)} wet; wet share {np.mean([x[2] > 0 for x in rows])*100:.1f}%, mean served pp {np.mean([x[1] for x in rows]):.1f}%")

b = lambda p, u: ((p - u) / 100) ** 2
for name in SRC:
    by = defaultdict(list)
    for d, s, u, a in rows:
        if a[name] is not None:
            by[d].append((s, a[name], u))
    days = sorted(by)
    tab = {d: np.array([sum(b((1 - w) * s + w * a, u) for s, a, u in by[d]) for w in W]) for d in days}
    n = {d: len(by[d]) for d in days}
    per, picks = {}, []
    for d in days:
        cut = (date.fromisoformat(d) - timedelta(2)).isoformat()
        past = [k for k in days if k < cut]
        if len(past) < 7:
            continue
        i = int(np.argmin(sum(tab[k] / n[k] for k in past)))
        picks.append(W[i])
        per[d] = (tab[d][0], tab[d][i], n[d])
    if not per:
        print(f"\n{name}: no scored days"); continue
    tot = sum(v[2] for v in per.values())
    print(f"\n{name}: {len(per)} scored days, Brier {sum(v[0] for v in per.values())/tot:.4f} -> {sum(v[1] for v in per.values())/tot:.4f}; median w {np.median(picks):.1f}")
    print(f"  {verdict(day_block_gain(per))}")
